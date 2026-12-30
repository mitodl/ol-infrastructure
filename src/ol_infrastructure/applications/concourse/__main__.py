"""Create the resources needed to run a Concourse CI/CD system.

- Launch a PostgreSQL instance in RDS
- Create the IAM policies needed to grant the needed access for various build pipelines
- Create an autoscaling group for Concourse web nodes
- Create an autoscaling group for Concourse worker instances
"""

import base64
import importlib
import json
import textwrap
from functools import partial
from pathlib import Path
from string import Template
from typing import Any

import pulumi_tls as tls
import pulumi_vault as vault
import yaml
from pulumi import Config, Output, export
from pulumi_aws import ec2, get_caller_identity, iam, route53
from pulumi_aws.autoscaling import LifecycleHook
from pulumi_consul import Node, Service, ServiceCheckArgs

from bridge.lib.magic_numbers import (
    CONCOURSE_WEB_HOST_COMMUNICATION_PORT,
    CONCOURSE_WORKER_HEALTHCHECK_PORT,
    DEFAULT_HTTPS_PORT,
    DEFAULT_POSTGRES_PORT,
    MAXIMUM_PORT_NUMBER,
)
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.components.aws.auto_scale_group import (
    BlockDeviceMapping,
    OLAutoScaleGroupConfig,
    OLAutoScaling,
    OLLaunchTemplateConfig,
    OLLoadBalancerConfig,
    OLTargetGroupConfig,
    SpotInstanceOptions,
    TagSpecification,
)
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultPostgresDatabaseConfig,
)
from ol_infrastructure.infrastructure.monitoring.s3_data_events import (
    ARCHIVE_BUCKET_NAME,
    TRAIL_NAME,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib import telemetry_archive
from ol_infrastructure.lib.aws.ec2_helper import (
    DiskTypes,
    InstanceTypes,
    default_egress_args,
)
from ol_infrastructure.lib.aws.iam_helper import (
    IAM_POLICY_VERSION,
    lint_iam_policy,
    split_iam_policy_by_size,
)
from ol_infrastructure.lib.consul import get_consul_provider
from ol_infrastructure.lib.ol_types import AWSBase
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.stack_defaults import defaults
from ol_infrastructure.lib.vault import postgres_role_statements, setup_vault_provider

##################################
#     Setup + Config Retrival    #
##################################

if Config("vault_server").get("env_namespace"):
    setup_vault_provider()
concourse_config = Config("concourse")
stack_info = parse_stack()
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
dns_stack = make_stack_reference(projects.DNS, "default")
consul_stack = make_stack_reference(
    projects.CONSUL_INFRA, f"operations.{stack_info.name}"
)
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
mitodl_zone_id = dns_stack.require_output("odl_zone_id")

target_vpc_name = concourse_config.get("target_vpc") or "operations_vpc"
target_vpc = network_stack.require_output(target_vpc_name)

consul_security_groups = consul_stack.require_output("security_groups")
aws_config = AWSBase(
    tags={"OU": "operations", "Environment": f"operations-{stack_info.env_suffix}"}
)
aws_account = get_caller_identity()
ops_vpc_id = target_vpc["id"]
concourse_web_ami = ec2.get_ami(
    filters=[
        ec2.GetAmiFilterArgs(name="name", values=["concourse-web-*"]),
        ec2.GetAmiFilterArgs(name="virtualization-type", values=["hvm"]),
        ec2.GetAmiFilterArgs(name="root-device-type", values=["ebs"]),
    ],
    most_recent=True,
    owners=[aws_account.account_id],
)

concourse_worker_ami = ec2.get_ami(
    filters=[
        ec2.GetAmiFilterArgs(name="name", values=["concourse-worker-*"]),
        ec2.GetAmiFilterArgs(name="virtualization-type", values=["hvm"]),
        ec2.GetAmiFilterArgs(name="root-device-type", values=["ebs"]),
    ],
    most_recent=True,
    owners=[aws_account.account_id],
)
concourse_web_tag = f"concourse-web-{stack_info.env_suffix}"
consul_provider = get_consul_provider(stack_info)

grafana_credentials = read_yaml_secrets(
    Path(f"vector/grafana.{stack_info.env_suffix}.yaml")
)
# The telemetry archive (ADR-0014) gets a copy of the host logs and metrics.
# Vector loads sink files cloud-init adds beside the image's templates; Alloy
# on the web nodes imports a module cloud-init writes over the image's
# discarding one. None in CI, where the image's defaults ship to Grafana Cloud
# alone. The metric sink is per role: only web nodes run the Concourse
# exporter scrape that the sink names as an input.
archive = telemetry_archive.push_target(stack_info.env_suffix)
archive_vector_env = telemetry_archive.ec2_vector_env_lines(archive) if archive else ""
archive_alloy_env = telemetry_archive.ec2_alloy_env_lines(archive) if archive else ""
archive_worker_vector_files = (
    [
        telemetry_archive.ec2_vector_sink_file("concourse", archive),
        telemetry_archive.ec2_vector_metric_sink_file("concourse-worker", archive),
    ]
    if archive
    else []
)
archive_web_vector_files = (
    [
        telemetry_archive.ec2_vector_sink_file("concourse", archive),
        telemetry_archive.ec2_vector_metric_sink_file("concourse-web", archive),
    ]
    if archive
    else []
)
# Only the web image installs Alloy (bilder/images/concourse/deploy.py).
archive_alloy_files = [telemetry_archive.ec2_alloy_module_file()] if archive else []


def build_worker_user_data(
    concourse_team: str,
    concourse_tags: list[str],
    vault_identity: dict[str, str],
    consul_dc: str,
) -> str:
    yaml_contents: dict[str, Any] = {
        "write_files": [
            {
                "path": "/etc/consul.d/02-autojoin.json",
                "content": json.dumps(
                    {
                        "retry_join": [
                            f"provider=aws tag_key=consul_env tag_value={consul_dc}"  # noqa: ISC001, RUF100
                        ],
                        "datacenter": consul_dc,
                    }
                ),
                "owner": "consul:consul",
            },
            {
                "path": "/etc/default/vector",
                "content": textwrap.dedent(
                    f"""\
                    ENVIRONMENT={consul_dc}
                    APPLICATION=concourse-worker
                    SERVICE=concourse
                    VECTOR_CONFIG_DIR=/etc/vector/
                    VECTOR_STRICT_ENV_VARS=false
                    VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true
                    AWS_REGION={aws_config.region}
                    GRAFANA_CLOUD_API_KEY={grafana_credentials["api_key"]}
                    GRAFANA_CLOUD_PROMETHEUS_API_USER={grafana_credentials["prometheus_user_id"]}
                    GRAFANA_CLOUD_LOKI_API_USER={grafana_credentials["loki_user_id"]}
                    """
                )
                + archive_vector_env,
                "owner": "root:root",
            },
            *archive_worker_vector_files,
        ]
    }
    if concourse_team:
        yaml_contents["write_files"].append(
            {
                "path": "/etc/default/concourse-team",
                "content": textwrap.dedent(
                    f"""\
                     CONCOURSE_TEAM={concourse_team}
                     """
                ),
                "owner": "root:root",
            }
        )
    if vault_identity:
        # Read by concourse-worker-vault-identity in the concourse image.
        yaml_contents["write_files"].append(
            {
                "path": "/etc/default/concourse-vault",
                "content": "".join(
                    f"{name}={value}\n" for name, value in vault_identity.items()
                ),
                "owner": "root:root",
            }
        )
    if concourse_tags:
        yaml_contents["write_files"].append(
            {
                "path": "/etc/default/concourse-tags",
                "content": f"CONCOURSE_TAG={','.join(concourse_tags)}",
                "owner": "root:root",
            }
        )
    # Worker identity is pinned by concourse-worker-preflight writing
    # /etc/default/concourse-name before concourse.service's first start --
    # not here via cloud-init runcmd, which has no systemd ordering relative
    # to concourse.service and can race it. Preflight prefers the instance ID
    # (never reused, unlike the EC2-hostname-derived default) but falls back
    # to hostname if IMDS is unreachable.
    return base64.b64encode(
        "#cloud-config\n{}".format(
            yaml.dump(
                yaml_contents,
                sort_keys=True,
            )
        ).encode("utf8")
    ).decode("utf8")


###############################
#      General Resources      #
###############################

# IAM and instance profile
concourse_web_instance_role = iam.Role(
    f"concourse-instance-role-{stack_info.env_suffix}",
    assume_role_policy=json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": {
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Principal": {"Service": "ec2.amazonaws.com"},
            },
        }
    ),
    path="/ol-applications/concourse/role/",
    tags=aws_config.tags,
)

# Dynamically load IAM policies from the IAM policies module and set them aside
# First deduplicate all policy names into 'iam_policy_names' list.
all_iam_policy_names: list[str] = []
for worker_def in concourse_config.get_object("workers") or {}:
    all_iam_policy_names = all_iam_policy_names + (worker_def["iam_policies"] or [])
iam_policy_names = set(
    all_iam_policy_names + (concourse_config.get_object("web_iam_polcies") or [])
)

iam_policy_objects = {}
iam_policy_modules = {}
for iam_policy in iam_policy_names or []:
    policy_module = importlib.import_module(f"iam_policies.{iam_policy}")
    iam_policy_modules[iam_policy] = policy_module
    parliament_config = {
        "CREDENTIALS_EXPOSURE": {
            "ignore_locations": [{"actions": ["ecr:getauthorizationtoken"]}]
        },
        "PERMISSIONS_MANAGEMENT_ACTIONS": {
            "ignore_locations": [{"actions": ["ec2:modifysnapshotattribute"]}]
        },
        "RESOURCE_STAR": {},
    }
    if iam_policy == "pulumi_infra":
        # These actions are real, observed Pulumi usage (CloudTrail-derived) and
        # are already scoped to Resource ARNs under /ol-applications/* and
        # /ol-infrastructure/* in the policy itself -- Parliament's
        # PRIVILEGE_ESCALATION check flags them purely on action co-occurrence
        # and can't see that resource-level scoping, so it fires regardless.
        parliament_config["PRIVILEGE_ESCALATION"] = {
            "ignore_locations": [
                {"actions": ["iam:createaccesskey"]},
                {"actions": ["iam:createpolicyversion"]},
                {"actions": ["iam:attachuserpolicy"]},
                {"actions": ["iam:attachrolepolicy"]},
                {"actions": ["iam:addusertogroup"]},
                {"actions": ["iam:updateassumerolepolicy"]},
            ]
        }
        # This worker needs s3:PutBucketPolicy (to author bucket policies for
        # CloudFront OAI/public-read buckets via OLBucket's
        # bucket_policy_document) and s3:PutLifecycleConfiguration (created by
        # every OLBucket by default) at Resource: "*", since bucket names
        # don't share a common prefix across services. It deliberately does
        # NOT hold s3:GetObject/PutObject/DeleteObject -- object-level data
        # access is granted per-service via narrowly scoped IRSA/instance
        # roles instead (see e.g. the starrocks shared-data-bucket policy).
        # Parliament's bucket-privesc auditor flags PutBucketPolicy /
        # PutLifecycleConfiguration without matching object-level actions
        # unconditionally -- confirmed in its source
        # (parliament/policy.py:check_bucket_privesc) that this fires per
        # resource regardless of scoping unless the same resource also has
        # matching PutObject/GetObject/DeleteObject grants, which we
        # intentionally don't add here. Blanket-suppressed like RESOURCE_STAR
        # above rather than via ignore_locations, since this finding type
        # carries no "actions" location to match against.
        parliament_config["RESOURCE_POLICY_PRIVILEGE_ESCALATION"] = {}
    # IAM enforces a hard, non-adjustable 6,144 character cap per managed
    # policy document. pulumi_infra's action list is real, CloudTrail-derived
    # usage and doesn't compress -- split across sibling policies (a role can
    # have several attached) rather than trimming it down to fit.
    policy_chunks = split_iam_policy_by_size(
        policy_module.policy_definition, max_bytes=6000
    )
    chunk_objects = []
    for chunk_index, policy_chunk in enumerate(policy_chunks):
        name_suffix = f"-{chunk_index}" if len(policy_chunks) > 1 else ""
        chunk_objects.append(
            iam.Policy(
                f"cicd-iam-permissions-policy-{iam_policy}-{stack_info.env_suffix}{name_suffix}",
                path=f"/ol-infrastructure/iam/cicd-{stack_info.env_suffix}/",
                policy=lint_iam_policy(
                    policy_chunk,
                    parliament_config=parliament_config,
                ),
                name_prefix=f"cicd-policy-{iam_policy}-{stack_info.env_suffix}{name_suffix}",
                tags=aws_config.tags,
            )
        )
    iam_policy_objects[iam_policy] = chunk_objects

# Loop through the policy names hooked to web nodes and attach them
for iam_policy_name in concourse_config.get_object("web_iam_policies") or []:
    policy_chunk_objects = iam_policy_objects[iam_policy_name]
    for chunk_index, iam_policy_object in enumerate(policy_chunk_objects):
        # Only suffix the resource name when a policy was actually split --
        # otherwise every already-attached, unsplit policy gets needlessly
        # replaced (Pulumi diffs by resource name, not by what it points to).
        name_suffix = f"-{chunk_index}" if len(policy_chunk_objects) > 1 else ""
        iam.RolePolicyAttachment(
            f"concourse-instance-policy-web-policy-{iam_policy_name}{name_suffix}-{stack_info.env_suffix}",
            policy_arn=iam_policy_object.arn,
            role=concourse_web_instance_role.name,
        )

# Other, misc IAM policy attachments
iam.RolePolicyAttachment(
    f"concourse-describe-instance-role-policy-{stack_info.env_suffix}",
    policy_arn=policy_stack.require_output("iam_policies")["describe_instances"],
    role=concourse_web_instance_role.name,
)

iam.RolePolicyAttachment(
    f"concourse-route53-role-policy-{stack_info.env_suffix}",
    policy_arn=policy_stack.require_output("iam_policies")["route53_odl_zone_records"],
    role=concourse_web_instance_role.name,
)

concourse_instance_profile = iam.InstanceProfile(
    f"concourse-instance-profile-{stack_info.env_suffix}",
    role=concourse_web_instance_role.name,
    path="/ol-applications/concourse/profile/",
)

# Mount Vault secrets backend and populate secrets
CONCOURSE_KV_MOUNT = "secret-concourse"
concourse_secrets_mount = vault.Mount(
    "concourse-app-secrets",
    description="Generic secrets storage for Concourse application deployment",
    path=CONCOURSE_KV_MOUNT,
    type="kv-v2",
)
concourse_operations_secrets = read_yaml_secrets(
    Path(f"concourse/operations.{stack_info.env_suffix}.yaml")
)

# A pool with a vault_policy_file registers with a TSA key of its own, which the
# TSA accepts only for that pool's concourse_team, so a build that reads the key
# can register a worker for that team and no other. The image's
# concourse-worker-vault-identity points the pool's Vault agent at the key.
isolated_worker_defs = [
    worker_def
    for worker_def in concourse_config.get_object("workers") or []
    if worker_def.get("vault_policy_file")
]
team_worker_keys = {
    worker_def["name"]: (
        worker_def["concourse_team"],
        tls.PrivateKey(
            f"concourse-worker-{worker_def['name']}-tsa-key",
            algorithm="RSA",
            rsa_bits=4096,
        ),
    )
    for worker_def in isolated_worker_defs
}
team_authorized_keys = Output.all(
    *[
        worker_key.public_key_openssh.apply(
            lambda public_key, team=team: {
                "team": team,
                "ssh_keys": [public_key.strip()],
            }
        )
        for team, worker_key in team_worker_keys.values()
    ]
).apply(json.dumps)

vault.generic.Secret(
    "concourse-web-secret-values",
    path=concourse_secrets_mount.path.apply(lambda mount_path: f"{mount_path}/web"),
    # team_authorized_keys is the web image's CONCOURSE_TSA_TEAM_AUTHORIZED_KEYS_FILE.
    data_json=Output.secret(team_authorized_keys).apply(
        lambda team_keys: json.dumps(
            {
                **concourse_operations_secrets["web"],
                "team_authorized_keys": team_keys,
            }
        )
    ),
)
vault.generic.Secret(
    "concourse-worker-secret-values",
    path=concourse_secrets_mount.path.apply(lambda mount_path: f"{mount_path}/worker"),
    data_json=Output.secret(concourse_operations_secrets["worker"]).apply(json.dumps),
)
for pipeline_var_path, secret_data in read_yaml_secrets(
    Path(f"concourse/operations.{stack_info.env_suffix}.yaml")
)["pipelines"].items():
    secret_path = partial("{1}/{0}".format, pipeline_var_path)
    vault.generic.Secret(
        f"concourse-pipeline-credentials-{pipeline_var_path}",
        path=concourse_secrets_mount.path.apply(secret_path),
        data_json=json.dumps(secret_data),
    )

# Vault policy definition
concourse_vault_policy = vault.Policy(
    "concourse-vault-policy",
    name="concourse",
    policy=Path(__file__).parent.joinpath("concourse_policy.hcl").read_text(),
)
# Register Concourse AMI for Vault AWS auth
vault.aws.AuthBackendRole(
    "concourse-web-ami-ec2-vault-auth",
    backend="aws",
    auth_type="iam",
    role="concourse-web",
    inferred_entity_type="ec2_instance",
    inferred_aws_region=aws_config.region,
    bound_iam_instance_profile_arns=[concourse_instance_profile.arn],
    bound_ami_ids=[concourse_web_ami.id],
    bound_account_ids=[aws_account.account_id],
    bound_vpc_ids=[ops_vpc_id],
    token_policies=[concourse_vault_policy.name],
)

##################################
#     Network Access Control     #
##################################
# Link the two groups web    -> worker (all)
#                     worker -> worker (all)
#                     worker -> web    (all)
#         not needed: web    -> web    (all)

# Create worker node security group
concourse_worker_security_group = ec2.SecurityGroup(
    f"concourse-worker-security-group-{stack_info.env_suffix}",
    name=f"concourse-worker-operations-{stack_info.env_suffix}",
    description="Access control for Concourse worker servers",
    egress=default_egress_args,
    vpc_id=ops_vpc_id,
)
export("worker_security_group", concourse_worker_security_group.id)

# A pool with a vault_policy_file runs builds that must not reach the other
# pools, so it gets a security group of its own instead of
# concourse_worker_security_group, whose peer rule opens every worker port
# (Garden and Baggageclaim included) to every other worker. It reaches the web
# nodes on the TSA port only, and needs no worker peers because volumes stream
# through the web nodes (enable_p2p_volume_streaming is off in the image).
isolated_worker_security_groups = {
    worker_def["name"]: ec2.SecurityGroup(
        f"concourse-worker-{worker_def['name']}-security-group-{stack_info.env_suffix}",
        name=f"concourse-worker-{worker_def['name']}-operations-{stack_info.env_suffix}",
        description=(
            f"Access control for the isolated Concourse {worker_def['name']}"
            " worker pool"
        ),
        egress=default_egress_args,
        vpc_id=ops_vpc_id,
    )
    for worker_def in isolated_worker_defs
}
export(
    "isolated_worker_security_groups",
    {
        pool_name: security_group.id
        for pool_name, security_group in isolated_worker_security_groups.items()
    },
)

# Create web node security group
concourse_web_security_group = ec2.SecurityGroup(
    f"concourse-web-security-group-{stack_info.env_suffix}",
    name=f"concourse-web-operations-{stack_info.env_suffix}",
    description="Access control for Concourse web servers",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            self=True,
            security_groups=[concourse_worker_security_group.id],
            from_port=0,
            to_port=MAXIMUM_PORT_NUMBER,
            protocol="tcp",
            description="Allow Concourse workers to connect to Concourse web nodes",
        ),
        *(
            [
                ec2.SecurityGroupIngressArgs(
                    security_groups=[
                        security_group.id
                        for security_group in isolated_worker_security_groups.values()
                    ],
                    from_port=CONCOURSE_WEB_HOST_COMMUNICATION_PORT,
                    to_port=CONCOURSE_WEB_HOST_COMMUNICATION_PORT,
                    protocol="tcp",
                    description=(
                        "Allow isolated Concourse worker pools to register"
                        " through the TSA"
                    ),
                )
            ]
            if isolated_worker_security_groups
            else []
        ),
    ],
    egress=default_egress_args,
    vpc_id=ops_vpc_id,
)

for pool_name, pool_security_group in isolated_worker_security_groups.items():
    ec2.SecurityGroupRule(
        f"concourse-worker-{pool_name}-access-from-concourse-web",
        security_group_id=pool_security_group.id,
        source_security_group_id=concourse_web_security_group.id,
        protocol="tcp",
        from_port=0,
        to_port=MAXIMUM_PORT_NUMBER,
        description="Allow all traffic from Concourse web nodes to workers",
        type="ingress",
    )
    # The pool's health check load balancer shares this security group.
    ec2.SecurityGroupRule(
        f"concourse-worker-{pool_name}-health-check-ingress",
        security_group_id=pool_security_group.id,
        type="ingress",
        protocol="tcp",
        self=True,
        from_port=CONCOURSE_WORKER_HEALTHCHECK_PORT,
        to_port=CONCOURSE_WORKER_HEALTHCHECK_PORT,
        description="Allow the pool load balancer to run worker health checks",
    )

ec2.SecurityGroupRule(
    "concourse-worker-access-from-concourse-web",
    security_group_id=concourse_worker_security_group.id,
    source_security_group_id=concourse_web_security_group.id,
    protocol="tcp",
    from_port=0,
    to_port=MAXIMUM_PORT_NUMBER,
    description="Allow all traffic from Concourse web nodes to workers",
    type="ingress",
)

ec2.SecurityGroupRule(
    "concourse-worker-peer-ingress",
    security_group_id=concourse_worker_security_group.id,
    type="ingress",
    protocol="tcp",
    self=True,
    from_port=0,
    to_port=MAXIMUM_PORT_NUMBER,
    description=(
        "Allow Concourse workers to connect to all other concourse workers for"
        " p2p streaming."
    ),
)

# Create security group for Concourse Postgres database
concourse_db_security_group = ec2.SecurityGroup(
    f"concourse-db-access-{stack_info.env_suffix}",
    name=f"concourse-db-access-{stack_info.env_suffix}",
    description="Access from Concourse instances to the associated Postgres database",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                concourse_web_security_group.id,
                consul_security_groups["consul_server"],
                vault_stack.require_output("vault_server")["security_group"],
            ],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Access to Postgres from Concourse web nodes",
        ),
    ],
    tags=aws_config.tags,
    vpc_id=ops_vpc_id,
)


##########################
#     Database Setup     #
##########################
rds_defaults = defaults(stack_info)["rds"]
rds_defaults["instance_size"] = (
    concourse_config.get("db_instance_size") or rds_defaults["instance_size"]
)
rds_defaults["enhanced_monitoring_interval"] = 0
rds_defaults["performance_insights_enabled"] = False
rds_defaults["use_blue_green"] = False
rds_defaults["read_replica"] = None
concourse_db_config = OLPostgresDBConfig(
    instance_name=f"concourse-db-{stack_info.env_suffix}",
    password=concourse_config.require("db_password"),
    storage=concourse_config.get("db_capacity"),
    subnet_group_name=target_vpc["rds_subnet"],
    security_groups=[concourse_db_security_group],
    tags=aws_config.tags,
    db_name="concourse",
    **rds_defaults,
)
concourse_db = OLAmazonDB(concourse_db_config)

concourse_role_statements = postgres_role_statements.copy()
concourse_role_statements["app"]["create"].append(
    Template(
        """
        DO
        $$do$$
        BEGIN
           IF EXISTS (
              SELECT FROM pg_catalog.pg_extension
              WHERE  extname = 'pgcrypto') THEN
                  RAISE NOTICE 'Extension "pgcrypto" already exists. Skipping.';
           ELSE
              BEGIN   -- nested block
                 CREATE EXTENSION pgcrypto;
              EXCEPTION
                 WHEN duplicate_object THEN
                    RAISE NOTICE 'Extension "pgcrypto" was just created by a concurrent transaction. Skipping.';
              END;
           END IF;
        END
        $$do$$;"""  # noqa: E501
    )
)

concourse_db_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=concourse_db_config.db_name,
    mount_point=f"{concourse_db_config.engine}-concourse",
    db_admin_username=concourse_db_config.username,
    db_admin_password=concourse_config.require("db_password"),
    db_host=concourse_db.db_instance.address,
)
concourse_db_vault_backend = OLVaultDatabaseBackend(concourse_db_vault_backend_config)

concourse_db_consul_node = Node(
    "concourse-instance-db-node",
    name="concourse-postgres-db",
    address=concourse_db.db_instance.address,
    opts=consul_provider,
)

concourse_db_consul_service = Service(
    "concourse-instance-db-service",
    node=concourse_db_consul_node.name,
    name="concourse-postgres",
    port=concourse_db_config.port,
    meta={
        "external-node": True,
        "external-probe": True,
    },
    checks=[
        ServiceCheckArgs(
            check_id="concourse-instance-db",
            interval="10s",
            name="concourse-instance-id",
            timeout="60s",
            status="passing",
            tcp=Output.all(
                address=concourse_db.db_instance.address,
                port=concourse_db.db_instance.port,
            ).apply(lambda db: "{address}:{port}".format(**db)),
        )
    ],
    opts=consul_provider,
)

###################################
#     Web Node EC2 Deployment     #
###################################

# Create load balancer for Concourse web nodes
ol_web_lb_config = OLLoadBalancerConfig(
    subnets=target_vpc["subnet_ids"],
    security_groups=[target_vpc["security_groups"]["web"]],
    tags=aws_config.merged_tags({"Name": concourse_web_tag}),
)

TARGET_GROUP_NAME_MAX_LENGTH = 32
ol_web_target_group_config = OLTargetGroupConfig(
    vpc_id=ops_vpc_id,
    health_check_interval=10,
    health_check_healthy_threshold=2,
    health_check_path="/api/v1/info",
    health_check_port=str(DEFAULT_HTTPS_PORT),
    health_check_protocol="HTTPS",
    tags=aws_config.tags,
)

# Create auto scale group and launch configs for Concourse web and worker
web_instance_type = (
    concourse_config.get("web_instance_type") or InstanceTypes.burstable_medium.name
)
consul_datacenter = consul_stack.require_output("datacenter")

ol_web_launch_config = OLLaunchTemplateConfig(
    block_device_mappings=[
        BlockDeviceMapping(
            volume_size=(concourse_config.get_int("web_disk_size") or 25)
        )
    ],
    image_id=concourse_web_ami.id,
    instance_type=InstanceTypes[web_instance_type].value,
    instance_profile_arn=concourse_instance_profile.arn,
    security_groups=[
        concourse_web_security_group.id,
        target_vpc["security_groups"]["web"],
        consul_security_groups["consul_agent"],
    ],
    tags=aws_config.tags,
    tag_specifications=[
        TagSpecification(
            resource_type="instance",
            tags=aws_config.merged_tags({"Name": concourse_web_tag}),
        ),
        TagSpecification(
            resource_type="volume",
            tags=aws_config.merged_tags({"Name": concourse_web_tag}),
        ),
    ],
    # The cloud-init below carries Grafana Cloud credentials. Applying over a
    # secret makes the result secret, so the launch template's userData is
    # stored encrypted in the stack state.
    user_data=Output.secret(consul_datacenter).apply(
        lambda consul_dc: base64.b64encode(
            "#cloud-config\n{}".format(
                yaml.dump(
                    {
                        "write_files": [
                            {
                                "path": "/etc/consul.d/02-autojoin.json",
                                "content": json.dumps(
                                    {
                                        "retry_join": [
                                            "provider=aws tag_key=consul_env "
                                            f"tag_value={consul_dc}"
                                        ],
                                        "datacenter": consul_dc,
                                    }
                                ),
                                "owner": "consul:consul",
                            },
                            {
                                "path": "/etc/default/traefik",
                                "content": "DOMAIN={}".format(
                                    concourse_config.require("web_host_domain")
                                ),
                            },
                            {
                                "path": "/etc/default/vector",
                                "content": textwrap.dedent(
                                    f"""\
                                    ENVIRONMENT={consul_dc}
                                    APPLICATION=concourse-web
                                    SERVICE=concourse
                                    VECTOR_CONFIG_DIR=/etc/vector/
                                    VECTOR_STRICT_ENV_VARS=false
                                    VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true
                                    AWS_REGION={aws_config.region}
                                    GRAFANA_CLOUD_API_KEY={grafana_credentials["api_key"]}
                                    GRAFANA_CLOUD_PROMETHEUS_API_USER={grafana_credentials["prometheus_user_id"]}
                                    GRAFANA_CLOUD_LOKI_API_USER={grafana_credentials["loki_user_id"]}
                                    """
                                )
                                + archive_vector_env,
                                "owner": "root:root",
                            },
                            {
                                "path": "/etc/default/alloy",
                                "content": textwrap.dedent(
                                    f"""
                                    CONFIG_FILE="/etc/alloy/config.alloy"
                                    CUSTOM_ARGS=""
                                    RESTART_ON_UPGRADE=true
                                    GRAFANA_LOKI_ENDPOINT="{grafana_credentials["loki_endpoint"]}"
                                    GRAFANA_LOKI_PASSWORD="{grafana_credentials["loki_api_key"]}"
                                    GRAFANA_LOKI_USER="{grafana_credentials["loki_user_id"]}"
                                    GRAFANA_MIMIR_ENDPOINT="{grafana_credentials["prometheus_endpoint"]}"
                                    GRAFANA_MIMIR_PASSWORD="{grafana_credentials["prometheus_api_key"]}"
                                    GRAFANA_MIMIR_USERNAME="{grafana_credentials["prometheus_user_id"]}"
                                    GRAFANA_TEMPO_ENDPOINT="{grafana_credentials["tempo_endpoint"]}"
                                    GRAFANA_TEMPO_PASSWORD="{grafana_credentials["tempo_api_key"]}"
                                    GRAFANA_TEMPO_USERNAME="{grafana_credentials["tempo_user_id"]}"
                                    """
                                )
                                + archive_alloy_env,
                                "owner": "root:root",
                            },
                            *archive_web_vector_files,
                            *archive_alloy_files,
                        ]
                    },
                    sort_keys=True,
                )
            ).encode("utf8")
        ).decode("utf8")
    ),
)

web_asg_config = concourse_config.get_object("web_auto_scale")

ol_web_asg_config = OLAutoScaleGroupConfig(
    asg_name=f"concourse-web-{stack_info.env_suffix}",
    aws_config=aws_config,
    desired_size=web_asg_config["desired"] or 1,
    min_size=web_asg_config["min"] or 1,
    max_size=web_asg_config["max"] or 5,
    max_instance_lifetime_seconds=web_asg_config["max_instance_lifetime_seconds"],
    vpc_zone_identifiers=target_vpc["subnet_ids"],
    tags=aws_config.merged_tags({"Name": concourse_web_tag}),
)

ol_web_as_setup = OLAutoScaling(
    lb_config=ol_web_lb_config,
    tg_config=ol_web_target_group_config,
    asg_config=ol_web_asg_config,
    lt_config=ol_web_launch_config,
)


############################################
#     Worker Node IAM + EC2 Deployment     #
############################################
concourse_worker_instance_profiles = []
# Pools whose builds may use concourse-vault-resource; see vault_policy_file.
vault_resource_instance_profiles = []
THREE_HOURS_SECONDS = 3 * 60 * 60

for worker_def in concourse_config.get_object("workers") or []:
    worker_class_name = worker_def["name"]

    worker_role_kwargs: dict[str, Any] = {}
    if worker_class_name == "infra":
        # The infra pool is the only pool that runs pulumi_job() steps, so this
        # role's own Pulumi runs are what attach its policies -- including the
        # pulumi_infra IAM self-management statement, which grants
        # iam:CreatePolicy/CreatePolicyVersion/AttachRolePolicy scoped to
        # /ol-applications/* and /ol-infrastructure/*. This role's own path
        # (/ol-applications/concourse/role/) matches that scoping, so without a
        # ceiling the role could create a new Action:"*" policy under an
        # allowed path and attach it to itself.
        #
        # A permissions boundary closes that off without having to special-case
        # "self" in the underlying policies (which would break normal Pulumi
        # reconciliation of this role's own attachments, since that's a
        # legitimate, routine operation here): effective permissions are
        # capped to the intersection of whatever's attached and this boundary,
        # so self-attaching a broader policy grants nothing beyond what the
        # union of this pool's own policies already allows.
        #
        # The boundary policy lives outside /ol-applications/* and
        # /ol-infrastructure/*, and this role is never granted
        # iam:PutRolePermissionsBoundary/DeleteRolePermissionsBoundary, so the
        # role can't widen, remove, or repoint its own ceiling. That also means
        # this role can't apply the boundary to itself: the initial `pulumi
        # up` that introduces it, and any later change to its action set, must
        # be run with more privileged credentials than this role has.
        infra_worker_boundary_actions: set[str] = set()
        for iam_policy_name in worker_def["iam_policies"] or []:
            for statement in iam_policy_modules[iam_policy_name].policy_definition[
                "Statement"
            ]:
                action = statement.get("Action", [])
                if isinstance(action, str):
                    action = [action]
                infra_worker_boundary_actions.update(action)
        # The IAM self-escalation guard this boundary exists for (see comment
        # above) only depends on the iam:* action list, so those stay
        # enumerated exactly. Every other service is collapsed to a
        # service-level wildcard: a boundary is intersected with, never
        # unioned into, the role's actual policies, so widening it here can't
        # grant anything beyond what those policies already allow -- and
        # unlike the attached policy itself (split across siblings in the
        # loop above), a role can only have one permissions boundary, so it
        # has to fit under IAM's 6,144 character document cap as a single
        # policy without splitting.
        boundary_iam_actions = sorted(
            a for a in infra_worker_boundary_actions if a.startswith("iam:")
        )
        boundary_other_services = sorted(
            {
                a.split(":")[0]
                for a in infra_worker_boundary_actions
                if not a.startswith("iam:")
            }
        )
        concourse_infra_worker_permissions_boundary = iam.Policy(
            f"concourse-instance-role-worker-infra-permissions-boundary-{stack_info.env_suffix}",
            path="/ol-security-boundaries/concourse/",
            policy=lint_iam_policy(
                {
                    "Version": IAM_POLICY_VERSION,
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": boundary_iam_actions,
                            "Resource": "*",
                        },
                        {
                            "Effect": "Allow",
                            "Action": [
                                f"{service}:*" for service in boundary_other_services
                            ],
                            "Resource": "*",
                        },
                        # Without its bucket policy CloudTrail can't write S3
                        # data events to the archive. The deny is here because
                        # this role can edit its own attached policies. It does
                        # not cover a role this one creates and assumes, since
                        # new roles aren't required to carry a boundary.
                        {
                            "Effect": "Deny",
                            "Action": ["s3:DeleteBucketPolicy", "s3:PutBucketPolicy"],
                            "Resource": f"arn:aws:s3:::{ARCHIVE_BUCKET_NAME}",
                        },
                        # UpdateTrail can point the trail at another bucket.
                        {
                            "Effect": "Deny",
                            "Action": "cloudtrail:UpdateTrail",
                            "Resource": f"arn:aws:cloudtrail:*:*:trail/{TRAIL_NAME}",
                        },
                    ],
                },
                parliament_config={
                    "CREDENTIALS_EXPOSURE": {
                        "ignore_locations": [{"actions": ["ecr:getauthorizationtoken"]}]
                    },
                    "PERMISSIONS_MANAGEMENT_ACTIONS": {
                        "ignore_locations": [
                            {"actions": ["ec2:modifysnapshotattribute"]}
                        ]
                    },
                    "RESOURCE_STAR": {},
                    # As with pulumi_infra itself, these actions co-occurring
                    # with Resource: "*" is expected here -- but a permissions
                    # boundary document is intersected with, never unioned
                    # into, the caller's effective permissions, so it cannot
                    # itself grant escalation regardless of which actions it
                    # lists.
                    "PRIVILEGE_ESCALATION": {
                        "ignore_locations": [
                            {"actions": ["iam:createaccesskey"]},
                            {"actions": ["iam:createpolicyversion"]},
                            {"actions": ["iam:attachuserpolicy"]},
                            {"actions": ["iam:attachrolepolicy"]},
                            {"actions": ["iam:addusertogroup"]},
                            {"actions": ["iam:updateassumerolepolicy"]},
                        ]
                    },
                },
            ),
            name_prefix=f"concourse-infra-worker-boundary-{stack_info.env_suffix}",
            tags=aws_config.tags,
        )
        worker_role_kwargs["permissions_boundary"] = (
            concourse_infra_worker_permissions_boundary.arn
        )

    # Create IAM role + attach policies to it
    concourse_worker_instance_role = iam.Role(
        f"concourse-instance-role-worker-{worker_class_name}-{stack_info.env_suffix}",
        assume_role_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": {
                    "Effect": "Allow",
                    "Action": "sts:AssumeRole",
                    "Principal": {"Service": "ec2.amazonaws.com"},
                },
            }
        ),
        path="/ol-applications/concourse/role/",
        tags=aws_config.tags,  # We will leave all the IAM resources with default tags.
        **worker_role_kwargs,
    )

    export(f"{worker_class_name}-instance-role-arn", concourse_worker_instance_role.arn)

    for iam_policy_name in worker_def["iam_policies"] or []:
        policy_chunk_objects = iam_policy_objects[iam_policy_name]
        for chunk_index, iam_policy_object in enumerate(policy_chunk_objects):
            # Only suffix the resource name when a policy was actually split --
            # otherwise every already-attached, unsplit policy gets needlessly
            # replaced (Pulumi diffs by resource name, not by what it points to).
            name_suffix = f"-{chunk_index}" if len(policy_chunk_objects) > 1 else ""
            iam.RolePolicyAttachment(
                f"concourse-instance-policy-worker-{worker_class_name}-policy-{iam_policy_name}{name_suffix}-{stack_info.env_suffix}",
                policy_arn=iam_policy_object.arn,
                role=concourse_worker_instance_role.name,
            )

    # Attach the describe_instances policy to all workers so they can authenticate
    # with ECR and pull images through the ECR pull-through cache.
    iam.RolePolicyAttachment(
        f"concourse-instance-policy-worker-{worker_class_name}-ecr-pull-through-{stack_info.env_suffix}",
        policy_arn=policy_stack.require_output("iam_policies")["describe_instances"],
        role=concourse_worker_instance_role.name,
    )

    if worker_class_name == "infra":
        # pulumi_infra only grants read-only route53 actions (see
        # iam_policies/pulumi_infra.py), so pulumi_job() runs that manage
        # records in any app-managed zone (e.g. the xpro Fastly CNAME) need
        # the write policy too, same as the web nodes already get for the
        # odl zone below. This pool runs deploys across all app stacks, so
        # it gets the combined policy rather than one zone at a time.
        iam.RolePolicyAttachment(
            f"concourse-instance-policy-worker-{worker_class_name}-route53-all-zones-{stack_info.env_suffix}",
            policy_arn=policy_stack.require_output("iam_policies")[
                "route53_all_zones_records"
            ],
            role=concourse_worker_instance_role.name,
        )

    concourse_worker_instance_profile = iam.InstanceProfile(
        f"concourse-instance-profile-worker-{worker_class_name}-{stack_info.env_suffix}",
        role=concourse_worker_instance_role.name,
        path="/ol-applications/concourse/profile/",
    )

    # A pool with a vault_policy_file is isolated from the other pools: its
    # Vault agent and its builds log in as an AWS auth role of its own,
    # concourse-<pool>, which reads that policy and the pool's own TSA key
    # (team_worker_keys) and nothing else. Its profile is bound to neither
    # concourse-worker nor concourse-vault-resource.
    vault_identity: dict[str, str] = {}
    if vault_policy_file := worker_def.get("vault_policy_file"):
        if "isolated_base" not in worker_def["iam_policies"] or (
            "base" in worker_def["iam_policies"]
        ):
            msg = (
                f"Worker pool {worker_class_name} has a vault_policy_file, so its"
                " iam_policies take isolated_base, not base."
            )
            raise ValueError(msg)
        pool_worker_key_path = f"{CONCOURSE_KV_MOUNT}/worker-{worker_class_name}"
        vault.generic.Secret(
            f"concourse-worker-{worker_class_name}-secret-values",
            path=concourse_secrets_mount.path.apply(
                lambda mount_path, pool=worker_class_name: f"{mount_path}/worker-{pool}"
            ),
            data_json=Output.secret(
                team_worker_keys[worker_class_name][1].private_key_pem
            ).apply(
                lambda private_key: json.dumps(
                    {
                        "worker_private_key": private_key,
                        "tsa_public_key": concourse_operations_secrets["worker"][
                            "tsa_public_key"
                        ],
                    }
                )
            ),
        )
        worker_pool_vault_policy = vault.Policy(
            f"concourse-worker-{worker_class_name}-vault-policy",
            name=f"concourse-{worker_class_name}",
            policy=Path(__file__).parent.joinpath(vault_policy_file).read_text(),
        )
        worker_pool_tsa_key_vault_policy = vault.Policy(
            f"concourse-worker-{worker_class_name}-tsa-key-vault-policy",
            name=f"concourse-{worker_class_name}-tsa-key",
            policy=json.dumps(
                {
                    "path": {
                        f"{CONCOURSE_KV_MOUNT}/data/worker-{worker_class_name}": {
                            "capabilities": ["read"]
                        }
                    }
                }
            ),
        )
        vault_identity = {
            "CONCOURSE_VAULT_ROLE": f"concourse-{worker_class_name}",
            "CONCOURSE_WORKER_KEY_SECRET": pool_worker_key_path,
        }
        vault.aws.AuthBackendRole(
            f"concourse-worker-{worker_class_name}-ec2-vault-auth",
            backend="aws",
            auth_type="iam",
            inferred_entity_type="ec2_instance",
            inferred_aws_region=aws_config.region,
            bound_iam_instance_profile_arns=[concourse_worker_instance_profile.arn],
            role=vault_identity["CONCOURSE_VAULT_ROLE"],
            bound_ami_ids=[concourse_worker_ami.id],
            bound_account_ids=[aws_account.account_id],
            bound_vpc_ids=[ops_vpc_id],
            token_policies=[
                worker_pool_vault_policy.name,
                worker_pool_tsa_key_vault_policy.name,
            ],
            # Service tokens, which a build can revoke when it finishes (batch
            # tokens can't revoke themselves). The TTL caps how long anything
            # leased under the token outlives a build that was killed first.
            token_type="service",  # noqa: S106
            token_ttl=THREE_HOURS_SECONDS,
            token_max_ttl=THREE_HOURS_SECONDS,
        )
    else:
        concourse_worker_instance_profiles.append(concourse_worker_instance_profile)
        vault_resource_instance_profiles.append(concourse_worker_instance_profile)

    # Create EC2 resources
    worker_security_group = isolated_worker_security_groups.get(
        worker_class_name, concourse_worker_security_group
    )
    build_worker_user_data_partial = partial(
        build_worker_user_data,
        worker_def.get("concourse_team"),
        worker_def.get("concourse_tags", []),
        vault_identity,
    )

    worker_instance_type_name = worker_def.get(
        "instance_type", InstanceTypes.burstable_large.name
    )
    worker_instance_type = InstanceTypes.dereference(worker_instance_type_name)

    worker_name_tag = f"concourse-worker-{worker_class_name}-{stack_info.env_suffix}"

    # Configure spot instances for Concourse workers (enabled by default)
    use_spot_instances = worker_def.get("use_spot_instances", True)
    spot_options_config = None
    if use_spot_instances and "spot_options" in worker_def:
        spot_config = worker_def["spot_options"]
        spot_options_config = SpotInstanceOptions(
            max_price=spot_config.get("max_price"),
            spot_instance_type=spot_config.get("spot_instance_type", "one-time"),
            instance_interruption_behavior=spot_config.get(
                "instance_interruption_behavior", "terminate"
            ),
            instance_type_overrides=spot_config.get("instance_type_overrides"),
            spot_allocation_strategy=spot_config.get(
                "spot_allocation_strategy", "price-capacity-optimized"
            ),
            on_demand_base_capacity=spot_config.get("on_demand_base_capacity", 0),
        )

    ol_worker_launch_config = OLLaunchTemplateConfig(
        block_device_mappings=[
            BlockDeviceMapping(
                volume_type=DiskTypes.ssd,  # gp3
                volume_size=worker_def.get("disk_size_gb", 3000),
                throughput=worker_def.get("disk_throughput", 125),
                iops=worker_def.get("disk_iops", 3000),
                delete_on_termination=True,
            )
        ],
        image_id=concourse_worker_ami.id,
        instance_type=worker_instance_type,
        instance_profile_arn=concourse_worker_instance_profile.arn,
        security_groups=[
            worker_security_group.id,
            consul_security_groups["consul_agent"],
        ],
        tags=aws_config.merged_tags({"Name": worker_name_tag}, worker_def["aws_tags"]),
        tag_specifications=[
            TagSpecification(
                resource_type="instance",
                tags=aws_config.merged_tags(
                    {"Name": worker_name_tag}, worker_def["aws_tags"]
                ),
            ),
            TagSpecification(
                resource_type="volume",
                tags=aws_config.merged_tags(
                    {"Name": worker_name_tag}, worker_def["aws_tags"]
                ),
            ),
        ],
        # Secret for the same reason as the web launch template's userData.
        user_data=Output.secret(consul_datacenter).apply(
            build_worker_user_data_partial
        ),
        use_spot_instances=use_spot_instances,
        spot_options=spot_options_config,
    )

    # We will create a 'fake' lb, targetgroup and lblistener to make use of
    # aws's ability to do healthchecks and automatically swap out stalled
    # concourse workers.
    # We will never actually interact with workers via these resources.
    ol_worker_lb_config = OLLoadBalancerConfig(
        internal=True,
        subnets=target_vpc["subnet_ids"],
        security_groups=[worker_security_group.id],
        tags=aws_config.merged_tags({"Name": worker_name_tag}, worker_def["aws_tags"]),
    )
    ol_worker_target_group_config = OLTargetGroupConfig(
        vpc_id=ops_vpc_id,
        health_check_interval=30,
        health_check_healthy_threshold=2,
        health_check_matcher="200",
        health_check_path="/",
        health_check_port=str(CONCOURSE_WORKER_HEALTHCHECK_PORT),
        health_check_protocol="HTTP",
        health_check_timeout=20,
        health_check_unhealthy_threshold=3,
        tags=aws_config.merged_tags({"Name": worker_name_tag}, worker_def["aws_tags"]),
    )

    ol_web_asg_config = OLAutoScaleGroupConfig(
        asg_name=f"concourse-web-{stack_info.env_suffix}",
        aws_config=aws_config,
        desired_size=web_asg_config["desired"] or 1,
        min_size=web_asg_config["min"] or 1,
        max_size=web_asg_config["max"] or 5,
        max_instance_lifetime=web_asg_config.get("max_instance_lifetime_seconds"),
        vpc_zone_identifiers=target_vpc["subnet_ids"],
        tags=aws_config.merged_tags({"Name": concourse_web_tag}),
    )

    auto_scale_config = worker_def["auto_scale"]
    ol_worker_asg_config = OLAutoScaleGroupConfig(
        asg_name=f"concourse-worker-{stack_info.env_suffix}-{worker_class_name}-alb",
        aws_config=aws_config,
        desired_size=auto_scale_config["desired"] or 1,
        min_size=auto_scale_config["min"] or 1,
        max_size=auto_scale_config["max"] or 5,
        max_instance_lifetime_seconds=auto_scale_config[
            "max_instance_lifetime_seconds"
        ],
        vpc_zone_identifiers=target_vpc["subnet_ids"],
        tags=aws_config.merged_tags(
            {"Name": worker_name_tag},
            worker_def["aws_tags"],
            {
                "ami_id": concourse_worker_ami.id,
                "concourse_type": f"worker-{worker_class_name}",
            },
        ),
    )
    ol_worker_as_setup = OLAutoScaling(
        lb_config=ol_worker_lb_config,
        tg_config=ol_worker_target_group_config,
        asg_config=ol_worker_asg_config,
        lt_config=ol_worker_launch_config,
    )

    # Lifecycle hook gives workers up to 10 minutes to finish running builds and
    # gracefully retire before the ASG terminates the instance. The on-instance
    # concourse-worker-lifecycle-hook service detects "Terminating:Wait" and calls
    # complete-lifecycle-action when the drain is done (or times out at 540s).
    LifecycleHook(
        f"concourse-worker-{worker_class_name}-{stack_info.env_suffix}-drain-hook",
        autoscaling_group_name=ol_worker_as_setup.auto_scale_group.name,
        default_result="CONTINUE",
        heartbeat_timeout=600,
        lifecycle_transition="autoscaling:EC2_INSTANCE_TERMINATING",
        name=f"concourse-worker-{worker_class_name}-{stack_info.env_suffix}-drain",
    )

    if vault_identity:
        iam.RolePolicy(
            f"concourse-worker-{worker_class_name}-own-asg-lifecycle-{stack_info.env_suffix}",
            role=concourse_worker_instance_role.id,
            policy=ol_worker_as_setup.auto_scale_group.arn.apply(
                lambda asg_arn: json.dumps(
                    {
                        "Version": IAM_POLICY_VERSION,
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Action": iam_policy_modules[
                                    "isolated_base"
                                ].WORKER_LIFECYCLE_ACTIONS,
                                "Resource": asg_arn,
                            }
                        ],
                    }
                )
            ),
        )


# The worker's Vault agent renders only its TSA key pair
# (bilder/images/concourse/deploy.py), so the worker role reads only that, not
# the web nodes' policy.
concourse_worker_vault_policy = vault.Policy(
    "concourse-worker-vault-policy",
    name="concourse-worker",
    policy=Path(__file__).parent.joinpath("concourse_worker_policy.hcl").read_text(),
)
vault.aws.AuthBackendRole(
    "concourse-worker-ami-ec2-vault-auth",
    backend="aws",
    auth_type="iam",
    inferred_entity_type="ec2_instance",
    inferred_aws_region=aws_config.region,
    bound_iam_instance_profile_arns=[
        iam_instance_profile.arn
        for iam_instance_profile in concourse_worker_instance_profiles
    ],
    role="concourse-worker",
    bound_ami_ids=[concourse_worker_ami.id],
    bound_account_ids=[aws_account.account_id],
    bound_vpc_ids=[ops_vpc_id],
    token_policies=[concourse_worker_vault_policy.name],
)

# Vault policy definition
concourse_vault_resource_policy = vault.Policy(
    "concourse-vault-resource-policy",
    name="concourse-vault",
    policy=Path(__file__).parent.joinpath("concourse_vault_policy.hcl").read_text(),
)
vault.aws.AuthBackendRole(
    "concourse-vault-resource-ec2-vault-auth",
    backend="aws",
    auth_type="iam",
    inferred_entity_type="ec2_instance",
    inferred_aws_region=aws_config.region,
    bound_iam_instance_profile_arns=[
        iam_instance_profile.arn
        for iam_instance_profile in vault_resource_instance_profiles
    ],
    role="concourse-vault-resource",
    bound_ami_ids=[concourse_worker_ami.id],
    bound_account_ids=[aws_account.account_id],
    bound_vpc_ids=[ops_vpc_id],
    token_policies=[concourse_vault_resource_policy.name],
)

# Create Route53 DNS records for Concourse web nodes
five_minutes = 60 * 5
route53.Record(
    "concourse-web-dns-record",
    name=concourse_config.require("web_host_domain"),
    type="CNAME",
    ttl=five_minutes,
    records=[ol_web_as_setup.load_balancer.dns_name],
    zone_id=mitodl_zone_id,
)
