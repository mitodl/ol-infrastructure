# ruff: noqa: E501

"""Create the infrastructure and services needed to support the MITx Online application.

- Create a PostgreSQL database in AWS RDS for production environments
- Create an IAM policy to grant access to S3 and other resources
"""

import json
import mimetypes
import textwrap
from pathlib import Path
from typing import Literal

import pulumi_fastly as fastly
import pulumi_vault as vault
from pulumi import (
    ROOT_STACK_RESOURCE,
    Alias,
    Config,
    Output,
    ResourceOptions,
    export,
)
from pulumi_aws import ec2, iam, s3

from bridge.lib.constants import LearnSession
from bridge.lib.magic_numbers import (
    DEFAULT_POSTGRES_PORT,
    DEFAULT_REDIS_PORT,
)
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.applications.mitxonline import definition
from ol_infrastructure.applications.mitxonline.k8s_secrets import (
    create_mitxonline_k8s_secrets,
)
from ol_infrastructure.components.aws.cache import (
    OLAmazonCache,
    OLAmazonRedisConfig,
)
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.components.services.apisix import (
    OLApisixExternalUpstream,
    OLApisixOIDCResources,
    OLApisixRoute,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
    OLApisixUpstream,
    OLApisixUpstreamConfig,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.fastly import (
    OLFastlyDNSRecordConfig,
    OLFastlyTLS,
    OLFastlyTLSConfig,
)
from ol_infrastructure.components.services.k8s import (
    OLApplicationK8s,
    OLApplicationK8sCeleryRedisConfig,
    celery_worker_deployment_name,
)
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultPostgresDatabaseConfig,
    OLVaultRestartTarget,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    default_psg_egress_args,
    get_default_psg_ingress_args,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import lint_iam_policy
from ol_infrastructure.lib.aws.rds_helper import DBInstanceTypes
from ol_infrastructure.lib.aws.route53_helper import (
    require_zone_id_from_domain,
)
from ol_infrastructure.lib.fastly import (
    get_fastly_provider,
    s3_sigv4_signing_vcl,
    security_txt_snippets,
    vcl_snippet,
)
from ol_infrastructure.lib.fastly_logging import fastly_logging_args
from ol_infrastructure.lib.k8s_keda import (
    build_webapp_keda_config,
    create_webapp_prometheus_trigger_auth,
)
from ol_infrastructure.lib.k8s_vpa import make_vpa
from ol_infrastructure.lib.ol_types import (
    Application,
    AWSBase,
    BusinessUnit,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    docker_image_config_kwargs,
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.stack_defaults import defaults
from ol_infrastructure.lib.vault import setup_vault_provider

setup_vault_provider(skip_child_token=True)

mitxonline_config = Config("mitxonline")
vault_config = Config("vault")
slack_channel = mitxonline_config.get("slack_channel")  # Optional Slack channel
apisix_ingress_class = mitxonline_config.get("apisix_ingress_class") or "apisix"
fastly_provider = get_fastly_provider()

stack_info = parse_stack()
cluster_stack = make_stack_reference(projects.EKS, f"applications.{stack_info.name}")
cluster_substructure_stack = make_stack_reference(
    projects.EKS_SUB, f"applications.{stack_info.name}"
)
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
apps_vpc = network_stack.require_output("applications_vpc")
data_vpc = network_stack.require_output("data_vpc")
k8s_pod_subnet_cidrs = apps_vpc["k8s_pod_subnet_cidrs"]
sentry_stack = make_stack_reference(projects.SENTRY, "default")
operations_vpc = network_stack.require_output("operations_vpc")
mitxonline_environment = f"mitxonline-{stack_info.env_suffix}"

aws_config = AWSBase(
    tags={
        "OU": "mitxonline",
        "Environment": mitxonline_environment,
        "Application": "mitxonline",
    }
)

k8s_app_labels = K8sAppLabels(
    application=Application.mitxonline,
    pod_security_group="mitxonline",
    product=Product.mitlearn,
    service=Services.mitxonline,
    ou=BusinessUnit.mitx_online,
    source_repository="https://github.com/mitodl/mitxonline",
    stack=stack_info,
).model_dump()

setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))
mitxonline_namespace = definition.NAMESPACE
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(mitxonline_namespace, ns)
)

# Create S3 bucket

# Bucket used to store files from MITx Online app.
mitxonline_bucket_name = f"ol-mitxonline-app-{stack_info.env_suffix}"

# Piloting SigV4-signed Fastly->S3 requests, so the bucket can be fully private
# instead of public-read (hq#13287 item 1; mit-learn and learn-ai run the same
# pattern). The app only links to media through Fastly's /media/ path.
_mitxonline_bucket_is_sigv4_piloted = stack_info.env_suffix in {"ci", "qa"}

mitxonline_bucket_config = S3BucketConfig(
    bucket_name=mitxonline_bucket_name,
    versioning_enabled=True,
    ownership_controls="BucketOwnerPreferred",
    block_public_acls=_mitxonline_bucket_is_sigv4_piloted,
    block_public_policy=_mitxonline_bucket_is_sigv4_piloted,
    ignore_public_acls=_mitxonline_bucket_is_sigv4_piloted,
    restrict_public_buckets=_mitxonline_bucket_is_sigv4_piloted,
    intelligent_tiering_archive_access_days=None,  # Fastly backend
    intelligent_tiering_deep_archive_access_days=None,
    tags=aws_config.tags,
)

mitxonline_bucket = OLBucket(
    f"mitxonline-{stack_info.env_suffix}",
    config=mitxonline_bucket_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=f"mitxonline-{stack_info.env_suffix}",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"mitxonline-{stack_info.env_suffix}-ownership-controls",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"mitxonline-{stack_info.env_suffix}-versioning",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"mitxonline-{stack_info.env_suffix}-public-access-block",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)

mitxonline_fastly_s3_signer_access_key = None
mitxonline_bucket_policy_document: Output[str] | str
if _mitxonline_bucket_is_sigv4_piloted:
    # Dedicated identity for Fastly to authenticate to S3 with (SigV4), scoped to
    # GetObject on just this bucket. It must live under /ol-applications/ and carry
    # no tags: Concourse's deploy role only manages IAM users under that path, via
    # managed-policy attach, and has no iam:TagUser (see the same note on the
    # mit-learn signer).
    mitxonline_fastly_s3_signer_user = iam.User(
        f"ol-mitxonline-fastly-s3-signer-{stack_info.env_suffix}",
        name=f"ol-mitxonline-{stack_info.env_suffix}-fastly-s3-signer",
        path="/ol-applications/",
    )
    mitxonline_fastly_s3_signer_policy = iam.Policy(
        f"ol-mitxonline-fastly-s3-signer-policy-{stack_info.env_suffix}",
        path="/ol-applications/",
        policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": [f"arn:aws:s3:::{mitxonline_bucket_name}/*"],
                    }
                ],
            }
        ),
    )
    mitxonline_fastly_s3_signer_policy_attachment = iam.UserPolicyAttachment(
        f"ol-mitxonline-fastly-s3-signer-policy-attachment-{stack_info.env_suffix}",
        user=mitxonline_fastly_s3_signer_user.name,
        policy_arn=mitxonline_fastly_s3_signer_policy.arn,
    )
    mitxonline_fastly_s3_signer_access_key = iam.AccessKey(
        f"ol-mitxonline-fastly-s3-signer-access-key-{stack_info.env_suffix}",
        user=mitxonline_fastly_s3_signer_user.name,
        opts=ResourceOptions(
            depends_on=[mitxonline_fastly_s3_signer_policy_attachment]
        ),
    )
    # The durable Vault copy of this key is created further down -- search for
    # "fastly-s3-signer-vault-secret".
    mitxonline_bucket_policy_document = Output.all(
        arn=mitxonline_bucket.bucket_v2.arn,
        signer_arn=mitxonline_fastly_s3_signer_user.arn,
    ).apply(
        lambda args: json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "FastlySigV4Read",
                        "Effect": "Allow",
                        "Principal": {"AWS": args["signer_arn"]},
                        "Action": "s3:GetObject",
                        "Resource": f"{args['arn']}/*",
                    }
                ],
            }
        )
    )
else:
    mitxonline_bucket_policy_document = iam.get_policy_document(
        statements=[
            iam.GetPolicyDocumentStatementArgs(
                effect="Allow",
                principals=[
                    iam.GetPolicyDocumentStatementPrincipalArgs(
                        type="AWS",
                        identifiers=["*"],
                    )
                ],
                actions=["s3:GetObject"],
                resources=[mitxonline_bucket.bucket_v2.arn.apply("{}/*".format)],
            ),
        ]
    ).json

mitxonline_bucket_policy = s3.BucketPolicy(
    f"mitxonline-{stack_info.env_suffix}-bucket-policy",
    bucket=mitxonline_bucket.bucket_v2.id,
    policy=mitxonline_bucket_policy_document,
)

mitxonline_iam_policy = iam.Policy(
    f"mitxonline-{stack_info.env_suffix}-policy",
    description=(
        "AWS access controls for the MITx Online application in the "
        f"{stack_info.name} environment"
    ),
    path=f"/ol-applications/mitxonline/{stack_info.env_suffix}/",
    name_prefix=f"mitxonline-{stack_info.env_suffix}-application-policy-",
    policy=lint_iam_policy(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "s3:ListAllMyBuckets",
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:ListBucket*",
                        "s3:PutObject",
                        "s3:PutObjectAcl",
                        "s3:GetObject*",
                        "s3:DeleteObject*",
                    ],
                    "Resource": [
                        f"arn:aws:s3:::{mitxonline_bucket_name}",
                        f"arn:aws:s3:::{mitxonline_bucket_name}/*",
                    ],
                },
            ],
        },
        stringify=True,
        parliament_config={
            "PERMISSIONS_MANAGEMENT_ACTIONS": {
                "ignore_locations": [{"actions": ["s3:putobjectacl"]}]
            },
            "RESOURCE_MISMATCH": {},
        },
    ),
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=f"yymitxonline-{stack_info.env_suffix}-policy",
            )
        ]
    ),
)

mitxonline_vault_backend_role = vault.aws.SecretBackendRole(
    "mitxonline-app",
    name="mitxonline",
    backend="aws-mitx",
    credential_type="iam_user",
    iam_tags={"OU": "operations", "vault_managed": "True"},
    policy_arns=[mitxonline_iam_policy.arn],
)

mitxonline_app_security_group = ec2.SecurityGroup(
    f"mitxonline-app-access-{stack_info.env_suffix}",
    description=f"Access control for the MITx Online App in {stack_info.name}",
    egress=default_psg_egress_args,
    ingress=get_default_psg_ingress_args(k8s_pod_subnet_cidrs=k8s_pod_subnet_cidrs),
    tags=aws_config.tags,
    vpc_id=apps_vpc["id"],
)

# Create RDS instance
mitxonline_db_security_group = ec2.SecurityGroup(
    f"mitxonline-db-access-{stack_info.env_suffix}",
    description=f"Access control for the MITx Online App DB in {stack_info.name}",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            security_groups=[
                mitxonline_app_security_group.id,
                data_vpc["security_groups"]["orchestrator"],
                data_vpc["security_groups"]["integrator"],
                vault_stack.require_output("vault_server")["security_group"],
            ],
            # Airbyte isn't using pod security groups in Kubernetes. This is a
            # workaround to allow for data integration from the data Kubernetes
            # cluster. (TMM 2025-05-16)
            cidr_blocks=data_vpc["k8s_pod_subnet_cidrs"].apply(
                lambda pod_cidrs: [*pod_cidrs]
            ),
            description="Allow access from the app running in Kubernetes",
        )
    ],
    egress=[
        ec2.SecurityGroupEgressArgs(
            from_port=0,
            to_port=0,
            protocol="-1",
            cidr_blocks=["0.0.0.0/0"],
            ipv6_cidr_blocks=["::/0"],
        )
    ],
    tags=aws_config.merged_tags(
        {"Name": f"mitxonline-db-access-applications-{stack_info.env_suffix}"}
    ),
    vpc_id=apps_vpc["id"],
)

db_defaults = {**defaults(stack_info)["rds"]}
if stack_info.name == "Production":
    db_defaults["instance_size"] = DBInstanceTypes.general_purpose_xlarge

db_instance_name = f"mitxonline-{stack_info.env_suffix}-app-db"
mitxonline_db_config = OLPostgresDBConfig(
    instance_name=db_instance_name,
    password=mitxonline_config.require("db_password"),
    subnet_group_name=apps_vpc["rds_subnet"],
    security_groups=[mitxonline_db_security_group],
    engine_major_version="15",
    tags=aws_config.tags,
    db_name="mitxonline",
    public_access=False,
    use_blue_green=mitxonline_config.get_bool("db_use_blue_green") or False,
    **db_defaults,
)
mitxonline_db_config.parameter_overrides.append(
    {"name": "password_encryption", "value": "md5"}
)
mitxonline_db = OLAmazonDB(mitxonline_db_config)

mitxonline_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=mitxonline_db_config.db_name,
    mount_point=f"{mitxonline_db_config.engine}-mitxonline",
    db_admin_username=mitxonline_db_config.username,
    db_admin_password=mitxonline_db_config.password.get_secret_value(),
    db_host=mitxonline_db.db_instance.address,
)
mitxonline_vault_backend = OLVaultDatabaseBackend(mitxonline_vault_backend_config)

# All of the secrets for this app must be obtained with async incantations

env_name = (
    stack_info.env_suffix.lower() if stack_info.env_suffix.lower() != "qa" else "rc"
)
openedx_environment = f"mitxonline-{stack_info.env_suffix.lower()}"

# Construct the RDS endpoint string used by both Heroku and K8s secret generation
rds_endpoint = f"{db_instance_name}.cbnm7ajau6mi.us-east-1.rds.amazonaws.com:{DEFAULT_POSTGRES_PORT}"

# Begin k8s resources
# TODO (TMM 2025-05-06): The vault mount is also # noqa: FIX002
# created/managed as part of the edxapp project. This needs to be factored out into
# a substructure project or referenced from one stack to the other via stack
# references. There is some ambiguity about the properl directionality of ownership.
mitxonline_vault_mount = vault.Mount(
    f"mitxonline-vault-mount-{stack_info.env_suffix}",
    description="Static secrets storage for Open edX {stack_info.env_prefix} applications and services",
    path="secret-mitxonline",
    type="kv",
)
mitxonline_collected_secrets = read_yaml_secrets(
    Path(f"mitxonline/secrets.{stack_info.env_suffix}.yaml")
)
mitxonline_vault_collected_static_secrets = vault.generic.Secret(
    f"mitxonline-collected-static-secrets-{stack_info.env_suffix}",
    path="secret-mitxonline/collected-static-secrets",
    data_json=json.dumps(mitxonline_collected_secrets),
    opts=ResourceOptions(depends_on=[mitxonline_vault_mount]),
)
# Dedicated single-purpose path also read by the mitxonline edxapp deployment's
# k8s secrets (see applications/mitxonline/k8s_secrets.py); previously a
# hard-coded secret, now sourced from the ol-infrastructure-sentry stack output.
mitxonline_operations_sentry_dsn = vault.generic.Secret(
    f"mitxonline-operations-sentry-dsn-{stack_info.env_suffix}",
    path="secret-operations/global/mitxonline/sentry-dsn",
    data_json=sentry_stack.require_output("mitxonline_sentry_dsn").apply(
        lambda dsn: json.dumps({"value": dsn})
    ),
)
if _mitxonline_bucket_is_sigv4_piloted and mitxonline_fastly_s3_signer_access_key:
    # Durable copy in Vault for visibility/rotation tooling outside of Pulumi state.
    # Pulumi (via the iam.AccessKey resource) is still the source of truth --
    # rotating means replacing that resource, which updates this secret in the
    # same apply.
    # Deliberately NOT under secret-mitxonline: mitxonline_policy.hcl grants read on
    # secret-mitxonline/*, and only lists specific secret-operations paths, so a
    # secret here is unreadable to the app role. Only Fastly needs the key.
    vault.generic.Secret(
        f"mitxonline-fastly-s3-signer-vault-secret-{stack_info.env_suffix}",
        path="secret-operations/mitxonline/fastly-s3-signer",
        data_json=Output.all(
            access_key_id=mitxonline_fastly_s3_signer_access_key.id,
            secret_access_key=mitxonline_fastly_s3_signer_access_key.secret,
        ).apply(json.dumps),
    )

mitxonline_vault_policy = vault.Policy(
    f"mitxonline-vault-policy-{stack_info.env_suffix}",
    name="mitxonline",
    policy=Path(__file__).parent.joinpath("mitxonline_policy.hcl").read_text(),
)

mitxonline_vault_k8s_auth_backend_role = vault.kubernetes.AuthBackendRole(
    f"mitxonline-vault-k8s-auth-backend-role-{stack_info.env_suffix}",
    role_name=Services.mitxonline,
    backend=cluster_stack.require_output("vault_auth_endpoint"),
    bound_service_account_names=["*"],
    bound_service_account_namespaces=[mitxonline_namespace],
    token_policies=[mitxonline_vault_policy.name],
)

vault_k8s_resources = OLVaultK8SResources(
    resource_config=OLVaultK8SResourcesConfig(
        application_name=Services.mitxonline,
        namespace=mitxonline_namespace,
        labels=k8s_app_labels,
        vault_address=vault_config.require("address"),
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        vault_auth_role_name=mitxonline_vault_k8s_auth_backend_role.role_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
    ),
)

# Redis / Elasticache
# only for applications deployed in k8s
redis_config = Config("redis")
redis_cluster_security_group = ec2.SecurityGroup(
    f"mitxonline-redis-cluster-security-group-{stack_info.env_suffix}",
    name_prefix=f"mitxonline-redis-cluster-security-group-{stack_info.env_suffix}",
    description="Access control for the mitxonline redis cluster.",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                mitxonline_app_security_group.id,
                cluster_substructure_stack.require_output(
                    "cluster_keda_security_group_id"
                ),
            ],
            protocol="tcp",
            from_port=DEFAULT_REDIS_PORT,
            to_port=DEFAULT_REDIS_PORT,
            description="Allow application pods to talk to Redis",
        ),
        ec2.SecurityGroupIngressArgs(
            cidr_blocks=operations_vpc["k8s_pod_subnet_cidrs"],
            protocol="tcp",
            from_port=DEFAULT_REDIS_PORT,
            to_port=DEFAULT_REDIS_PORT,
            description="Allow Operations VPC celery monitoring pods to talk to Redis",
        ),
    ],
    vpc_id=apps_vpc["id"],
    tags=aws_config.tags,
)
redis_defaults = defaults(stack_info)["redis"]
redis_defaults["instance_type"] = (
    redis_config.get("instance_type") or redis_defaults["instance_type"]
)
redis_cache_config = OLAmazonRedisConfig(
    encrypt_transit=True,
    auth_token=redis_config.require("password"),
    cluster_mode_enabled=False,
    encrypted=True,
    engine_version="7.2",
    engine="valkey",
    num_instances=3,
    shard_count=1,
    auto_upgrade=True,
    cluster_description="Redis cluster for MITxonline",
    cluster_name=f"mitxonline-app-redis-{stack_info.env_suffix}",
    subnet_group=apps_vpc["elasticache_subnet"],
    security_groups=[redis_cluster_security_group.id],
    tags=aws_config.tags,
    **redis_defaults,
)
redis_cache = OLAmazonCache(
    redis_cache_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=f"mitxonline-app-redis-{stack_info.env_suffix}-redis-elasticache-cluster"
            )
        ]
    ),
)

# Read-only StarRocks credentials for the migrate_edx_data command, minted from
# Vault's database-starrocks mount. Only a stack whose `mitxonline:vars` sets
# STARROCKS_HOST mints them: the edX migration tables exist only in the
# production lake, and minting for a stack with no host would rotate a StarRocks
# user for nothing. Pods read them through envFrom at start, so the secret names
# every Deployment as a VSO restart target: when Vault replaces the user at the
# lease's six-month max TTL and drops the old one, VSO rolls the pods onto the
# new credentials.
starrocks_vault_mount = (
    "database-starrocks"
    if mitxonline_config.require_object("vars").get("STARROCKS_HOST")
    else None
)

# Webapp memory is owned by the VPA (see the VPA block at the end of this file), not
# the HPA. `mitxonline_web_memory_limit` is what the Deployment template declares and,
# because the component defaults the VPA's minAllowed to the memory request, also the
# lowest limit any pod can be admitted with. The VPA may grow a pod from there up to
# `definition.WEB_MEMORY_CEILING`.
#
# Granian's --workers-max-rss is resolved at synth time from this declared value
# (90% of the limit for one worker, less granian_worker_startup_rss). That is only safe
# when the declared value really is the floor, so the floor is set per stack at the
# lowest limit a pod actually needs, rather than pinning the cap to the VPA ceiling.
# See tk-stage-3-blocker-mitxonline-s-vpa-never-runs-at-t-cc6acf.
#
# Sized from the week after mitxonline#4037 (the Course.get_filtered_runs leak fix,
# first in 1.169.0) reached production on 2026-09-28. Before it, pods climbed to
# 1.9-2.8GiB working set within hours, with 221 RSS respawns in 10 days. After it, a
# fresh pod holds ~450MiB and the longest-lived (~4.5 days) drifted to 920MiB, briefly
# 1092MiB. The VPA's uncapped target is 933MiB. One pod's jump from 412MiB to 1957MiB
# within two minutes on 2026-09-29 is treated as an outlier and not sized for.
#
# Production declares 2000Mi and reserves granian_worker_startup_rss (600MiB) for the
# replacement worker a planned respawn runs alongside the old one, giving a 1200MiB cap:
# above the 1092MiB peak, with 1200 + 600 inside 90% of the limit. CI and QA declare
# 1000Mi, which cannot fit the reservation, so their 900MiB cap has none and a respawn
# there would OOMKill. That is acceptable only because the cap does not trip: QA
# peaked at 628MiB over the same week.
mitxonline_web_memory_limit = mitxonline_config.get("web_memory_limit") or "1000Mi"
mitxonline_sizing = definition.MitxonlineSizing(
    web=definition.WorkloadResources(
        requests={"cpu": "250m", "memory": mitxonline_web_memory_limit},
        limits={"memory": mitxonline_web_memory_limit},
    )
)
mitxonline_celery_topology: Literal["per-queue", "merged"] = "per-queue"
# Off in CI and QA, where nothing needs it.
mitxonline_dev_shell = mitxonline_config.get_bool("dev_shell_enabled") or False

# Create Kubernetes secrets using the dedicated function
# The function returns the names of the secrets and the Pulumi resource objects
secret_names, optional_secret_names, secret_resources = create_mitxonline_k8s_secrets(
    stack_info=stack_info,
    mitxonline_namespace=mitxonline_namespace,
    k8s_global_labels=k8s_app_labels,
    vault_k8s_resources=vault_k8s_resources,
    db_config=mitxonline_vault_backend,  # Pass the Vault DB backend config
    rds_endpoint=rds_endpoint,
    openedx_environment=openedx_environment,
    redis_password=redis_config.require("password"),
    redis_cache=redis_cache,
    starrocks_mount=starrocks_vault_mount,
    starrocks_restart_targets=[
        OLVaultRestartTarget(kind="Deployment", name=name)
        for name in definition.deployment_names(
            mitxonline_sizing,
            celery_topology=mitxonline_celery_topology,
            dev_shell=mitxonline_dev_shell,
        )
    ],
)

# Horizontal scaling is KEDA-driven on APISIX request rate and p95 latency, with a
# CPU trigger as a backstop, matching edxapp and mit-learn. CPU alone is a poor
# saturation signal here: a request blocked on Postgres, edX or HubSpot keeps CPU low
# while the queue grows, so a CPU-only scaler stays flat through exactly the overload
# it should react to.
#
# The route matcher aggregates every webapp route (direct + prefixed, passauth /
# reqauth / cart) so total traffic drives scaling rather than a single route. Verified
# against live metrics -- `count by (route) (apisix_http_status)` returns
# mitxonline_mitxonline-apisix-route-{direct,prefixed}-production_{passauth,reqauth,cart}.
webapp_trigger_auth, webapp_trigger_auth_name = create_webapp_prometheus_trigger_auth(
    application_name="mitxonline",
    env_name=env_name,
    namespace=mitxonline_namespace,
    k8s_global_labels=k8s_app_labels,
    stack_info=stack_info,
    vault_k8s_resources=vault_k8s_resources,
)

mitxonline_webapp_keda_config = build_webapp_keda_config(
    trigger_auth_name=webapp_trigger_auth_name,
    route_matcher=(f"mitxonline_mitxonline-apisix-route-.*-{stack_info.env_suffix}_.*"),
    container_name=f"{Services.mitxonline}-app",
    requests_threshold=mitxonline_config.get("autoscaling_requests_threshold") or "20",
    latency_threshold=mitxonline_config.get("autoscaling_latency_threshold") or "2000",
    cpu_threshold=mitxonline_config.get("autoscaling_cpu_threshold") or "60",
)

api_domain = mitxonline_config.require("backend_domain")
frontend_domain = mitxonline_config.require("frontend_domain")
learn_backend_domain = mitxonline_config.require("learn_backend_domain")
learn_frontend_domain = learn_backend_domain.removeprefix("api.")

# Values shared by the CI, QA and Production stacks that a developer's cluster
# does not want; each stack's `vars` config object is applied over them. What
# holds everywhere, local-dev included, is `definition.LOCAL_AND_DEPLOYED_ENV`.
DEPLOYED_ENV_DEFAULTS = {
    "CRON_COURSERUN_SYNC_HOURS": "*",
    "FEATURE_IGNORE_EDX_FAILURES": "True",
    "FEATURE_SYNC_ON_DASHBOARD_LOAD": "False",
    "HUBSPOT_PIPELINE_ID": "19817792",
    "MITX_ONLINE_ADMIN_EMAIL": "cuddle-bunnies@mit.edu",
    "MITX_ONLINE_DB_CONN_MAX_AGE": "0",
    "MITX_ONLINE_USE_S3": "True",
    "NODE_MODULES_CACHE": "False",
    "OPENEDX_SERVICE_WORKER_USERNAME": "login_service_user",
    "OPEN_EXCHANGE_RATES_URL": "https://openexchangerates.org/api/",
    "POSTHOG_API_HOST": "https://ph.ol.mit.edu",
    "POSTHOG_ENABLED": "True",
    "ZENDESK_HELP_WIDGET_ENABLED": "True",
}

openedx_login_gate_config = mitxonline_config.get_object("openedx_login_gate")
bindings = definition.MitxonlineBindings(
    env_suffix=stack_info.env_suffix,
    hostnames=definition.MitxonlineHostnames(
        api=api_domain,
        frontend=frontend_domain,
        learn_api=learn_backend_domain,
    ),
    environment_variables={
        **DEPLOYED_ENV_DEFAULTS,
        **mitxonline_config.require_object("vars"),
        "MIT_LEARN_API_BASE_URL": f"https://{learn_backend_domain}",
        # Partner learners land in MIT Learn, so an IdP's kc_idp_hint login
        # link is a login through Learn's gateway client and /login route.
        "B2B_IDP_LOGIN_CLIENT_ID": LearnSession.client_id,
        "B2B_IDP_LOGIN_REDIRECT_URI": f"https://{learn_backend_domain}/login",
        # The bucket is private here, so media URLs must go through Fastly's /media/ route.
        **(
            {"AWS_S3_CUSTOM_DOMAIN": f"{frontend_domain}/media"}
            if _mitxonline_bucket_is_sigv4_piloted
            else {}
        ),
    },
    k8s_labels=k8s_app_labels,
    # Use the secret names returned by create_mitxonline_k8s_secrets
    secret_names=secret_names,
    optional_secret_names=optional_secret_names,
    **docker_image_config_kwargs("MITXONLINE"),
    cluster=definition.ClusterCapabilities(
        security_group_id=mitxonline_app_security_group.id,
        security_group_name=mitxonline_app_security_group.name,
        vault_auth_name=vault_k8s_resources.auth_name,
    ),
    min_replicas=mitxonline_config.get_int("min_replicas") or 2,
    sizing=mitxonline_sizing,
    granian_worker_startup_rss=mitxonline_config.get_int("granian_worker_startup_rss"),
    dev_shell=mitxonline_dev_shell,
    celery_topology=mitxonline_celery_topology,
    slack_channel=slack_channel,
    celery_redis=OLApplicationK8sCeleryRedisConfig(
        host=redis_cache.address,
        password=redis_config.require("password"),
    ),
    webapp_keda=mitxonline_webapp_keda_config,
    openedx_login_gate=(
        definition.OpenedxLoginGate(**openedx_login_gate_config)
        if openedx_login_gate_config
        else None
    ),
)

mitxonline_k8s_app = OLApplicationK8s(
    ol_app_k8s_config=definition.application_config(bindings),
    opts=ResourceOptions(
        # Ensure secrets and the KEDA trigger authentication are created before the
        # application deployment; the ScaledObject references the auth by name.
        depends_on=[
            mitxonline_app_security_group,
            webapp_trigger_auth,
            *secret_resources,
        ]
    ),
)

frontend_tls_secret_name = "mitxonline-tls-pair"  # noqa: S105  # pragma: allowlist secret
# Note: frontend_domain (rc.mitxonline.mit.edu) uses Fastly for TLS termination,
# so cert-manager should only request a certificate for the backend API domain
cert_manager_certificate = OLCertManagerCert(
    f"mitxonline-cert-manager-certificate-{stack_info.env_suffix}",
    cert_config=OLCertManagerCertConfig(
        application_name="mitxonline",
        k8s_namespace=mitxonline_namespace,
        k8s_labels=k8s_app_labels,
        create_apisixtls_resource=True,
        dest_secret_name=frontend_tls_secret_name,
        dns_names=[api_domain],
    ),
)
mitxonline_direct_oidc = OLApisixOIDCResources(
    f"ol-mitxonline-k8s-olapisixoidcresources-no-prefix-{stack_info.env_suffix}",
    oidc_config=definition.direct_oidc_config(bindings),
)
mitxonline_prefixed_oidc_resources = OLApisixOIDCResources(
    f"ol-mitxonline-k8s-olapisixoidcresources-{stack_info.env_suffix}",
    oidc_config=definition.prefixed_oidc_config(bindings),
)
mitxonline_shared_plugins = OLApisixSharedPlugins(
    name="ol-mitxonline-external-service-apisix-plugins",
    plugin_config=OLApisixSharedPluginsConfig(
        application_name="mitxonline",
        resource_suffix="ol-shared-plugins",
        k8s_namespace=mitxonline_namespace,
        k8s_labels=k8s_app_labels,
        enable_defaults=True,
        # The same origins Django is given as CORS_ALLOWED_ORIGINS; see
        # definition.cors_allow_origins for why the gateway needs them too.
        cors_allow_origins=definition.cors_allow_origins(bindings),
        plugins=definition.shared_plugins(bindings),
    ),
)

# The routes resolve to pod IPs, so a connection refused or reset by a pod that
# just died (OOMKill, crash, spot interruption) is retried on another pod
# instead of becoming a 502. retries=1 caps the extra attempts at one instead
# of APISIX's default of one per remaining pod ("set according to the number
# of available backend nodes by default",
# https://apisix.apache.org/docs/apisix/admin-api/#upstream).
mitxonline_apisix_upstream = OLApisixUpstream(
    f"mitxonline-webapp-apisix-upstream-{stack_info.env_suffix}",
    upstream_config=OLApisixUpstreamConfig(
        service_name=definition.WEBAPP_SERVICE_NAME,
        k8s_namespace=mitxonline_namespace,
        k8s_labels=k8s_app_labels,
        retries=1,
    ),
)

mitxonline_apisix_route_direct = OLApisixRoute(
    name=f"mitxonline-apisix-route-direct-{stack_info.env_suffix}",
    k8s_namespace=mitxonline_namespace,
    k8s_labels=k8s_app_labels,
    route_configs=definition.direct_route_configs(
        bindings,
        oidc=mitxonline_direct_oidc,
        shared_plugin_config_name=mitxonline_shared_plugins.resource_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
    ),
)

mitxonline_apisix_route_prefix = OLApisixRoute(
    name=f"mitxonline-apisix-route-prefixed-{stack_info.env_suffix}",
    k8s_namespace=mitxonline_namespace,
    k8s_labels=k8s_app_labels,
    route_configs=definition.prefixed_route_configs(
        bindings,
        oidc=mitxonline_prefixed_oidc_resources,
        shared_plugin_config_name=mitxonline_shared_plugins.resource_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
    ),
)

if bindings.openedx_login_gate is not None:
    mitxonline_openedx_login_gate_upstream = OLApisixExternalUpstream(
        f"mitxonline-openedx-login-gate-upstream-{stack_info.env_suffix}",
        external_upstream_config=definition.openedx_login_gate_upstream_config(
            bindings.openedx_login_gate, stack_info.env_suffix, k8s_app_labels
        ),
    )
    mitxonline_apisix_route_openedx_login_gate = OLApisixRoute(
        # Not "mitxonline-apisix-route-*", so the webapp KEDA scaler ignores it:
        # this traffic is the LMS's.
        name=f"mitxonline-openedx-login-gate-route-{stack_info.env_suffix}",
        k8s_namespace=mitxonline_namespace,
        k8s_labels=k8s_app_labels,
        route_configs=definition.openedx_login_gate_route_configs(
            bindings,
            oidc=mitxonline_prefixed_oidc_resources,
            shared_plugin_config_name=mitxonline_shared_plugins.resource_name,
            upstream_name=mitxonline_openedx_login_gate_upstream.resource_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[mitxonline_openedx_login_gate_upstream],
        ),
    )

## Fastly Service

# UAI B2C paths that should redirect to MIT Learn.
uai_b2c_redirects: dict[str, str] = {
    "/programs/program-v1:UAI+B2C/": f"https://{learn_frontend_domain}/programs/program-v1:UAI+B2C",
    "/programs/program-v1:UAI+B2C.1/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.1",
    "/programs/program-v1:UAI+B2C.2/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.2",
    "/programs/program-v1:UAI+B2C.3/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.3",
    "/programs/program-v1:UAI+B2C.4/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.4",
    "/programs/program-v1:UAI+B2C.5/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.5",
    "/courses/course-v1:UAI_SOURCE+UAI.SE.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.SE.1",
    "/courses/course-v1:UAI_SOURCE+UAI.MLTL.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.MLTL.1",
    "/courses/course-v1:UAI_SOURCE+UAI.PM.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.PM.1",
    "/courses/course-v1:UAI_SOURCE+UAI.ST.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.ST.1",
    "/courses/course-v1:UAI_SOURCE+UAI.ENT.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.ENT.1",
    "/courses/course-v1:UAI_SOURCE+UAI.HAIM.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.HAIM.1/",
}
uai_b2c_redirect_vcl = "\n".join(
    f'if (req.url.path == "{path}" || req.url.path == "{path_without_slash}") {{\n'
    f'  set req.http.x-redir-location = "{target}";\n'
    f"  error 602;\n"
    f"}}"
    for path, target in uai_b2c_redirects.items()
    for path_without_slash in [path.removesuffix("/")]
)

# Course and program product pages redirect 1:1 to their MIT Learn counterparts.
# Matches only the top-level /courses/{readable_id} and /programs/{readable_id}
# routes. Reachable child pages do exist under some of these (e.g. flexible-
# pricing request forms), but this rule intentionally matches only a single
# path segment after the prefix, leaving those untouched - not because they're
# unreachable, but because redirecting them isn't in scope yet. Uses a distinct
# error code (603) from the UAI B2C redirects (602) above so this is fully
# additive.
course_program_redirect_vcl = "\n".join(
    f'if (req.url.path ~ "^/{prefix}/([^/]+)/?$") {{\n'
    f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/{prefix}/" re.group.1;\n'
    f"  error 603;\n"
    f"}}"
    for prefix in ("courses", "programs")
)

# Catalog pages redirect to MIT Learn's unit catalog view - no per-page mapping,
# every /catalog/* path (and any sub-filter/department) goes to the same fixed
# destination. Bare /courses/ and /programs/ (no ID) are included here too,
# since they're the index/listing views for those sections - the per-ID
# redirect above requires a non-empty path segment, so it never matches these.
# Uses a distinct error code (604) from the course/program redirects (603) and
# UAI B2C redirects (602) so this is fully additive.
catalog_redirect_vcl = (
    f'if (req.url.path ~ "^/catalog(/.*)?$" || req.url.path ~ "^/(courses|programs)/?$") {{\n'
    f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/c/unit/mitx";\n'
    f"  error 604;\n"
    f"}}"
)

# Home page redirects to MIT Learn's unit catalog view too - per hq#12506,
# matches only the exact site root, not any deeper path, so /cms and
# /staff-dashboard (and everything else) are unaffected by construction.
# Applies to all requests regardless of login state - there's no distinct
# logged-in experience at bare "/" today for this to disrupt. Uses a
# distinct error code (605) from the catalog (604), course/program (603),
# and UAI B2C (602) redirects above so this is fully additive.
home_redirect_vcl = (
    f'if (req.url.path == "/") {{\n'
    f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/c/unit/mitx";\n'
    f"  error 605;\n"
    f"}}"
)

# Legacy certificate links (shared on LinkedIn, CVs, emails) redirect to the
# matching MIT Learn certificate page - per hq#14307. Both sites use the same
# UUID, so no lookup is needed. Any single path segment is forwarded, not just
# well-formed UUIDs: Learn 404s on unknown IDs, which beats the 500 MITx Online
# serves for hex-but-not-UUID ones like /certificate/11/ (hq#14605). Uses a
# distinct error code (606) from the redirects above.
certificate_redirect_vcl = "\n".join(
    f'if (req.url.path ~ "^/certificate/{legacy_prefix}([^/]+)/?$") {{\n'
    f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/certificate/{learn_type}/" re.group.1;\n'
    f"  error 606;\n"
    f"}}"
    for legacy_prefix, learn_type in (("", "course"), ("program/", "program"))
)

gzip_settings: dict[str, set[str]] = {"extensions": set(), "content_types": set()}
for k, v in mimetypes.types_map.items():
    if k in (
        ".json",
        ".pdf",
        ".jpeg",
        ".jpg",
        ".html",
        ".css",
        ".js",
        ".svg",
        ".png",
        ".gif",
        ".xml",
        ".vtt",
        ".srt",
    ):
        gzip_settings["extensions"].add(k.strip("."))
        gzip_settings["content_types"].add(v)
bucket_backend_name = f"MITx Online {stack_info.name} S3 bucket"
mitxonline_s3_backend_auth_vcl: Output[str] | str
if _mitxonline_bucket_is_sigv4_piloted and mitxonline_fastly_s3_signer_access_key:
    mitxonline_s3_backend_auth_vcl = Output.all(
        access_key_id=mitxonline_fastly_s3_signer_access_key.id,
        secret_access_key=mitxonline_fastly_s3_signer_access_key.secret,
    ).apply(
        lambda args: s3_sigv4_signing_vcl(
            args["access_key_id"],
            args["secret_access_key"],
            f"{mitxonline_bucket_name}.s3.us-east-1.amazonaws.com",
            bucket_backend_name,
        )
    )
else:
    mitxonline_s3_backend_auth_vcl = textwrap.dedent(f"""\
        if (req.backend == F_{bucket_backend_name.replace(" ", "_")}) {{
          unset bereq.http.Authorization;
        }}""")
mitxonline_service = fastly.ServiceVcl(
    "mitxonline-service",
    backends=[
        fastly.ServiceVclBackendArgs(
            address=api_domain,
            connect_timeout=15000,
            first_byte_timeout=1_200_000,
            name=f"MITx Online {stack_info.name} K8s App",
            port=443,
            ssl_cert_hostname=api_domain,
            ssl_sni_hostname=api_domain,
            use_ssl=True,
        ),
        fastly.ServiceVclBackendArgs(
            address=f"{mitxonline_bucket_name}.s3.us-east-1.amazonaws.com",
            name=bucket_backend_name,
            override_host=f"{mitxonline_bucket_name}.s3.us-east-1.amazonaws.com",
            port=443,
            request_condition="Media asset requests",
            ssl_cert_hostname=f"{mitxonline_bucket_name}.s3.us-east-1.amazonaws.com",
            ssl_sni_hostname=f"{mitxonline_bucket_name}.s3.us-east-1.amazonaws.com",
            use_ssl=True,
        ),
    ],
    comment="Managed by Pulumi",
    conditions=[
        fastly.ServiceVclConditionArgs(
            name="Media asset requests",
            statement="var.is_media_request",
            type="REQUEST",
        )
    ],
    domains=[
        fastly.ServiceVclDomainArgs(
            comment=f"MITx Online dashboard and course catalog application {stack_info.name} environment",
            name=frontend_domain,
        )
    ],
    gzips=[
        fastly.ServiceVclGzipArgs(
            name="enable-gzip-compression",
            extensions=sorted(gzip_settings["extensions"]),
            content_types=sorted(gzip_settings["content_types"]),
        )
    ],
    product_enablement=fastly.ServiceVclProductEnablementArgs(
        brotli_compression=True,
    ),
    headers=[
        fastly.ServiceVclHeaderArgs(
            action="set",
            destination="http.Strict-Transport-Security",
            name="Generated by force TLS and enable HSTS",
            source='"max-age=300"',
            type="response",
        ),
    ],
    name=f"MITx Online Application {stack_info.name}",
    request_settings=[
        fastly.ServiceVclRequestSettingArgs(
            force_ssl=True,
            name="Generated by force TLS and enable HSTS",
            xff="leave",
        ),
    ],
    snippets=[
        *security_txt_snippets(),
        vcl_snippet(
            content=uai_b2c_redirect_vcl,
            name="Redirect UAI B2C paths to MIT Learn",
            priority=100,
            type="recv",
        ),
        vcl_snippet(
            content=course_program_redirect_vcl,
            name="Redirect course and program pages to MIT Learn",
            # Runs after the UAI B2C redirects (priority 100) so that their
            # exact-match overrides (e.g. program-v1:UAI+B2C.1 -> /courses/p/...)
            # take precedence over this generic 1:1 redirect.
            priority=150,
            type="recv",
        ),
        vcl_snippet(
            content=catalog_redirect_vcl,
            name="Redirect catalog pages to MIT Learn",
            # /catalog/* doesn't overlap with /courses/* or /programs/*, so
            # ordering relative to the other recv snippets isn't load-bearing -
            # placed after them for readability only.
            priority=160,
            type="recv",
        ),
        vcl_snippet(
            content=home_redirect_vcl,
            name="Redirect home page to MIT Learn",
            # Exact match on "/" only, so it can't shadow /cms, /staff-dashboard,
            # or any other path - ordering relative to the other recv snippets
            # isn't load-bearing, placed after them for readability only.
            priority=170,
            type="recv",
        ),
        vcl_snippet(
            content=certificate_redirect_vcl,
            name="Redirect certificate pages to MIT Learn",
            # /certificate/* doesn't overlap any other redirect, so ordering
            # isn't load-bearing - placed after them for readability only.
            priority=180,
            type="recv",
        ),
        vcl_snippet(
            content=textwrap.dedent("""\
            if (obj.status == 602) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle UAI B2C external redirects",
            type="error",
        ),
        vcl_snippet(
            content=textwrap.dedent("""\
            if (obj.status == 603) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle course and program redirects to MIT Learn",
            type="error",
        ),
        vcl_snippet(
            content=textwrap.dedent("""\
            if (obj.status == 604) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle catalog redirects to MIT Learn",
            type="error",
        ),
        vcl_snippet(
            content=textwrap.dedent("""\
            if (obj.status == 605) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                # 605's Location is a fixed URL with no query string, so a
                # plain "?" append is always correct here.
                set obj.http.Location = obj.http.Location "?" req.url.qs;
              }
              return(deliver);
            }"""),
            name="Handle home page redirects to MIT Learn",
            type="error",
        ),
        vcl_snippet(
            content=textwrap.dedent("""\
            if (obj.status == 606) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                # 606's Location never carries a query string, so a plain
                # "?" append is always correct here.
                set obj.http.Location = obj.http.Location "?" req.url.qs;
              }
              return(deliver);
            }"""),
            name="Handle certificate redirects to MIT Learn",
            type="error",
        ),
        vcl_snippet(
            content=textwrap.dedent(r"""
            declare local var.is_media_request BOOL;
            set var.is_media_request = false;
            if( req.url ~ "^/media" ) {
              set var.is_media_request = true;
              set req.url = regsub(req.url, "^/media/(.*)$", "/\1");
              unset req.http.Cookie;
            }"""),
            name="Route media requests to S3",
            priority=200,
            type="recv",
        ),
        # Kept under their old names (as on mit-learn) so piloting only changes
        # the content: the signing VCL also unsets the client's Authorization.
        vcl_snippet(
            content=mitxonline_s3_backend_auth_vcl,
            name="Strip auth headers in S3 miss requests",
            type="miss",
        ),
        vcl_snippet(
            content=mitxonline_s3_backend_auth_vcl,
            name="Strip auth headers in S3 pass requests",
            type="pass",
        ),
    ],
    **fastly_logging_args(
        name=f"fastly-mitxonline-{stack_info.env_suffix}",
        application=Application.mitxonline,
        environment=stack_info.env_suffix,
        s3_path=f"/{Application.mitxonline}/{stack_info.env_suffix}/",
    ),
    stale_if_error=True,
    opts=fastly_provider,
)

mitxonline_fastly_tls = OLFastlyTLS(
    f"mitxonline-fastly-tls-{stack_info.env_suffix}",
    tls_config=OLFastlyTLSConfig(
        subscription_resource_name=f"fastly-mitxonline-{stack_info.env_suffix}-tls-subscription",
        validation_resource_name="mitxonline-tls-subscription-validation",
        domains=mitxonline_service.domains.apply(
            lambda domains: [domain.name for domain in domains]
        ),
        dns_records=[
            OLFastlyDNSRecordConfig(
                resource_name="mitxonline-fastly-dns-record",
                domain=frontend_domain,
                zone_id=require_zone_id_from_domain(frontend_domain),
            )
        ],
    ),
    opts=fastly_provider,
)

# VPA objects for mitxonline workloads.
# The webapp's memory VPA is created by OLApplicationK8s (manage_webapp_memory_vpa),
# which pairs with the component's CPU-only HPA default.
# Celery workers and beat are scaled via KEDA (Redis queue depth), so CPU+memory VPA is safe.
_worker_vpa_min_allowed = {"cpu": "25m", "memory": "128Mi"}
_worker_vpa_max_allowed = {"cpu": "1000m", "memory": "3Gi"}
# The worker that consumes the `celery` queue runs
# courses.tasks.upgrade_eligible_program_enrollments daily at 01:00 UTC. It
# materialises every audit ProgramEnrollment with its prefetches in one pool child,
# adding 0.7-1.4GiB of anonymous RSS for 8-70 minutes on most days (production,
# 2026-10-25..11-24). The VPA's percentile recommendation discounts a once-a-day
# spike and, with InPlaceOrRecreate, lowers the limit of the running pod between
# spikes (down to 1181MiB on 2026-10-31). On 2026-10-28 the run climbed for two hours
# to 2168MiB and was OOMKilled at a 2176MiB limit, so the task's real peak is
# unmeasured; the floor is therefore the 3Gi ceiling rather than a margin over 2168MiB.
# It stays until the task stops loading the whole table. Declared request:limit is
# 1:1, so this floor is also the lowest limit.
_upgrade_task_worker_name = celery_worker_deployment_name(
    "mitxonline", "celery" if mitxonline_celery_topology == "per-queue" else "all"
)
_upgrade_task_worker_min_memory = mitxonline_config.get(
    "celery_worker_vpa_min_allowed_memory"
)
for _celery_name in mitxonline_k8s_app.celery_deployment_names:
    make_vpa(
        name=f"{_celery_name}-vpa",
        namespace=mitxonline_namespace,
        target_kind="Deployment",
        target_name=_celery_name,
        controlled_resources=["cpu", "memory"],
        container_name="celery-worker",
        min_allowed=(
            _worker_vpa_min_allowed | {"memory": _upgrade_task_worker_min_memory}
            if _celery_name == _upgrade_task_worker_name
            and _upgrade_task_worker_min_memory
            else _worker_vpa_min_allowed
        ),
        max_allowed=_worker_vpa_max_allowed,
        opts=ResourceOptions(depends_on=[mitxonline_k8s_app]),
    )
if mitxonline_k8s_app.beat_deployment_name:
    make_vpa(
        name=f"{mitxonline_k8s_app.beat_deployment_name}-vpa",
        namespace=mitxonline_namespace,
        target_kind="Deployment",
        target_name=mitxonline_k8s_app.beat_deployment_name,
        controlled_resources=["cpu", "memory"],
        container_name="celery-beat",
        min_allowed=_worker_vpa_min_allowed,
        max_allowed=_worker_vpa_max_allowed,
        opts=ResourceOptions(depends_on=[mitxonline_k8s_app]),
    )

export(
    "mitxonline",
    {
        "rds_host": mitxonline_db.db_instance.address,
        **(
            {"rds_replica_host": mitxonline_db.db_replica.address}
            if mitxonline_db_config.read_replica
            else {}
        ),
        "redis": redis_cache.address,
        "redis_token": redis_cache.cache_cluster.auth_token,
    },
)
