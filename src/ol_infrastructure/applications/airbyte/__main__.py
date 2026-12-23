"""Create the resources needed to run a airbyte server.  # noqa: D200"""

import hashlib
import json
import os
from pathlib import Path
from string import Template

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import (
    ROOT_STACK_RESOURCE,
    Alias,
    Config,
    Output,
    Resource,
    ResourceOptions,
    export,
)
from pulumi_aws import ec2, get_caller_identity, iam

from bridge.lib.magic_numbers import (
    AWS_RDS_DEFAULT_DATABASE_CAPACITY,
    DEFAULT_HTTPS_PORT,
    DEFAULT_POSTGRES_PORT,
)
from bridge.lib.versions import AIRBYTE_CHART_VERSION
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.applications.airbyte.openmetadata_gateway import (
    OPENMETADATA_CONSUMER_NAME,
    OPENMETADATA_PATH_PREFIX,
    openmetadata_admin_client_secret_data,
    openmetadata_route_plugins,
)
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.eks import (
    OLEKSTrustRole,
    OLEKSTrustRoleConfig,
    cluster_network_perimeter_policy_arn,
)
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.components.services.apisix import (
    OLApisixOIDCConfig,
    OLApisixOIDCResources,
    OLApisixOIDCVaultCredentials,
    OLApisixPluginConfig,
    OLApisixRoute,
    OLApisixRouteConfig,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
    gateway_actor_log_plugin,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SDynamicSecretConfig,
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultK8SSecret,
    OLVaultPostgresDatabaseConfig,
)
from ol_infrastructure.lib import k8s_egress
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.ec2_helper import default_egress_args
from ol_infrastructure.lib.aws.eks_helper import (
    irsa_service_account_annotations,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import (
    IAM_POLICY_VERSION,
    cross_environment_glue_denial,
    lint_iam_policy,
)
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Application,
    AWSBase,
    BusinessUnit,
    Component,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.stack_defaults import defaults
from ol_infrastructure.lib.vault import postgres_role_statements, setup_vault_provider

##################################
##    Setup + Config Retrival   ##
##################################

stack_info = parse_stack()
setup_vault_provider(stack_info)
airbyte_config = Config("airbyte")
vault_config = Config("vault")

network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
dns_stack = make_stack_reference(projects.DNS, "default")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
cluster_stack = make_stack_reference(projects.EKS, f"data.{stack_info.name}")

mitodl_zone_id = dns_stack.require_output("odl_zone_id")

env_name = f"airbyte-{stack_info.env_suffix}"

target_vpc_name = airbyte_config.get("target_vpc") or "data_vpc"
target_vpc = network_stack.require_output(target_vpc_name)
k8s_pod_subnet_cidrs = target_vpc["k8s_pod_subnet_cidrs"]

aws_config = AWSBase(
    tags={
        "OU": airbyte_config.get("business_unit") or "operations",
        "Environment": f"{env_name}",
    }
)

k8s_labels = K8sAppLabels(
    application=Application.airbyte,
    product=Product.data,
    service=Services.airbyte,
    ou=BusinessUnit.data,
    source_repository="https://github.com/airbytehq/airbyte",
    stack=stack_info,
)
k8s_global_labels = k8s_labels.model_dump()


def workload_labels(component: Component) -> dict[str, str]:
    """Label one Airbyte Deployment's pods with its role and alert tier.

    Everything here is notify: a sync that stops is late data, picked up in
    working hours. The chart's podLabels reaches the pod template only.

    :param component: The Deployment's functional role.
    :returns: The stack's ol.mit.edu labels plus component and alert_tier.
    """
    return k8s_labels.workload_labels(alert_tier=AlertTier.notify, component=component)


setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))
airbyte_namespace = "airbyte"

aws_account = get_caller_identity()
vpc_id = target_vpc["id"]


VERSIONS = {
    "AIRBYTE_CHART": os.environ.get("AIRBYTE_CHART_VERSION", AIRBYTE_CHART_VERSION),
}

###############################
##     General Resources     ##
###############################

# S3 State Storage for Airbyte logs and system state
airbyte_bucket_name = f"ol-airbyte-{stack_info.env_suffix}"

airbyte_bucket_config = S3BucketConfig(
    bucket_name=airbyte_bucket_name,
    versioning_enabled=True,
    ownership_controls="BucketOwnerEnforced",
    tags=aws_config.tags,
)

airbyte_bucket = OLBucket(
    "airbyte-state-storage-bucket",
    config=airbyte_bucket_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name="airbyte-state-storage-bucket",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)

# IAM and instance profile
airbyte_server_instance_role = iam.Role(
    f"airbyte-server-instance-role-{env_name}",
    assume_role_policy=json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "sts:AssumeRole",
                    "Principal": {"Service": "ec2.amazonaws.com"},
                },
            ],
        }
    ),
    path="/ol-infrastructure/airbyte-server/role/",
    tags=aws_config.tags,
)

parliament_config = {
    "PERMISSIONS_MANAGEMENT_ACTIONS": {
        "ignore_locations": [{"actions": ["s3:putobjectacl"]}]
    },
    "UNKNOWN_ACTION": {"ignore_locations": []},
    "RESOURCE_MISMATCH": {"ignore_locations": []},
    "UNKNOWN_CONDITION_FOR_ACTION": {"ignore_locations": []},
    "RESOURCE_STAR": {"ignore_locations": []},
}

airbyte_job_storage_statements = [
    {
        "Effect": "Allow",
        "Action": [
            "s3:GetObject*",
            "s3:PutObject*",
            "s3:DeleteObject",
        ],
        "Resource": [f"arn:aws:s3:::{airbyte_bucket_name}/*"],
    },
    {
        "Effect": "Allow",
        "Action": "s3:ListBucket",
        "Resource": f"arn:aws:s3:::{airbyte_bucket_name}",
    },
]
airbyte_app_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        *airbyte_job_storage_statements,
        # Airbyte names every secret it persists airbyte_workspace_<id>_secret_<id>.
        # It tags them with awsSecretManager.tags below (OU=data), which other
        # secrets in the account can carry too, so scope by name, not by tag.
        # The launcher's secret store check writes airbyte_diagnostic_<id>_v1.
        {
            "Effect": "Allow",
            "Action": [
                "secretsmanager:CreateSecret",
                "secretsmanager:DeleteSecret",
                "secretsmanager:DescribeSecret",
                "secretsmanager:GetSecretValue",
                "secretsmanager:TagResource",
                "secretsmanager:UpdateSecret",
            ],
            "Resource": [
                f"arn:aws:secretsmanager:{aws_config.region}:{aws_account.account_id}"
                f":secret:{prefix}_*"
                for prefix in ("airbyte_workspace", "airbyte_diagnostic")
            ],
        },
    ],
}
# What a job pod's own containers need: the init container reads the connector's
# secrets, and the orchestrator writes logs, state and output to the bucket. Only
# the server creates, changes and deletes secrets. The connector shares the pod's
# identity, so it can read them too.
airbyte_jobs_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        *airbyte_job_storage_statements,
        {
            "Effect": "Allow",
            "Action": [
                "secretsmanager:DescribeSecret",
                "secretsmanager:GetSecretValue",
            ],
            "Resource": [
                f"arn:aws:secretsmanager:{aws_config.region}:{aws_account.account_id}"
                ":secret:airbyte_workspace_*"
            ],
        },
    ],
}
airbyte_app_policy = iam.Policy(
    "airbyte-app-instance-iam-policy",
    path=f"/ol-applications/airbyte-server/airbyte/{stack_info.env_suffix}/",
    description=(
        "Grant access to AWS resources for the operation of the Airbyte application."
    ),
    policy=lint_iam_policy(
        airbyte_app_policy_document, stringify=True, parliament_config=parliament_config
    ),
    tags=aws_config.tags,
)

airbyte_jobs_policy = iam.Policy(
    "airbyte-jobs-iam-policy",
    path=f"/ol-applications/airbyte-server/airbyte/{stack_info.env_suffix}/",
    description="Grant Airbyte job pods their connector secrets and job storage.",
    policy=lint_iam_policy(
        airbyte_jobs_policy_document,
        stringify=True,
        parliament_config=parliament_config,
    ),
    tags=aws_config.tags,
)

# Airbyte loads the raw layer and nothing else. The later layers are built by
# Dagster.
airbyte_lake_bucket = f"arn:aws:s3:::ol-data-lake-raw-{stack_info.env_suffix}"
airbyte_glue_resources = [
    "arn:aws:glue:*:*:catalog",
    # The destination connectors' connection check creates its test table here.
    "arn:aws:glue:*:*:database/airbyte_test_namespace",
    "arn:aws:glue:*:*:table/airbyte_test_namespace/*",
    f"arn:aws:glue:*:*:database/ol_warehouse_{stack_info.env_suffix}_raw",
    f"arn:aws:glue:*:*:table/ol_warehouse_{stack_info.env_suffix}_raw/*",
]
data_lake_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject*",
                "s3:PutObject",
                "s3:PutObjectAcl",
                "s3:DeleteObject",
                "s3:ListBucket*",
            ],
            "Resource": [airbyte_lake_bucket, f"{airbyte_lake_bucket}/*"],
        },
        {
            "Effect": "Allow",
            "Action": [
                "glue:TagResource",
                "glue:UnTagResource",
            ],
            "Resource": airbyte_glue_resources,
        },
        {
            "Effect": "Allow",
            "Action": [
                "glue:BatchCreatePartition",
                "glue:BatchDeletePartition",
                "glue:BatchDeleteTable",
                "glue:BatchGetPartition",
                "glue:CreateDatabase",
                "glue:CreateTable",
                "glue:CreatePartition",
                "glue:DeletePartition",
                "glue:DeleteTable",
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetPartition",
                "glue:GetPartitions",
                "glue:GetTable",
                "glue:GetTables",
                "glue:UpdateDatabase",
                "glue:UpdatePartition",
                "glue:UpdateTable",
            ],
            "Resource": airbyte_glue_resources,
        },
        *cross_environment_glue_denial(stack_info.env_suffix),
    ],
}
data_lake_policy = iam.Policy(
    "data-lake-access-policy",
    name_prefix="airbyte-datalake-policy-",
    path=f"/ol-applications/airbyte-server/airbyte/{stack_info.env_suffix}/",
    policy=lint_iam_policy(
        data_lake_policy_document,
        stringify=True,
        parliament_config=parliament_config,
    ),
    description="AWS access permissions to allow airbyte to use ol-data-lake-* buckets",
)

# Create IAM policy for Airbyte to read from S3 source buckets
# TODO: Turn this into a stack reference after exporting the bucket names from the  # noqa: FIX002, TD002
# edxapp Pulumi project. (TMM 2023-06-02)
s3_source_buckets = [
    f"{edxapp_deployment}-{stack_info.env_suffix}-edxapp-tracking"
    for edxapp_deployment in ("mitxonline", "mitx", "mitx-staging", "xpro")
]
s3_source_buckets.append(f"ol-data-lake-landing-zone-{stack_info.env_suffix}")

# This should use a reference to the monitoring stack but it seems broken at the moment
# and I can't figure it out
fastly_access_log_bucket_name = "mitodl-fastly-access-logs"
s3_source_buckets.append(fastly_access_log_bucket_name)

s3_source_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject*",
                "s3:ListBucket*",
            ],
            "Resource": [
                f"arn:aws:s3:::{bucket_name}" for bucket_name in s3_source_buckets
            ]
            + [f"arn:aws:s3:::{bucket_name}/*" for bucket_name in s3_source_buckets],
        },
    ],
}
s3_source_policy = iam.Policy(
    "airbyte-s3-source-access-policy",
    name_prefix="airbyte-s3-source-policy-",
    path=f"/ol-applications/airbyte-server/airbyte/{stack_info.env_suffix}/",
    policy=lint_iam_policy(
        s3_source_policy_document,
        stringify=True,
    ),
    description="AWS access permissions to access S3 buckets for data sources",
)

iam.RolePolicyAttachment(
    f"airbyte-server-describe-instance-role-policy-{env_name}",
    policy_arn=policy_stack.require_output("iam_policies")["describe_instances"],
    role=airbyte_server_instance_role.name,
)
iam.RolePolicyAttachment(
    f"airbyte-server-route53-role-policy-{env_name}",
    policy_arn=policy_stack.require_output("iam_policies")["route53_odl_zone_records"],
    role=airbyte_server_instance_role.name,
)
iam.RolePolicyAttachment(
    f"airbyte-server-data-lake-access-policy-{env_name}",
    policy_arn=data_lake_policy.arn,
    role=airbyte_server_instance_role.name,
)
iam.RolePolicyAttachment(
    f"airbyte-server-s3-source-access-polic-{env_name}",
    policy_arn=s3_source_policy.arn,
    role=airbyte_server_instance_role.name,
)
iam.RolePolicyAttachment(
    "airbyte-app-instance-policy-attachement",
    policy_arn=airbyte_app_policy.arn,
    role=airbyte_server_instance_role.name,
)

airbyte_lakeformation_role = iam.Role(
    "airbyte-lakeformation-role",
    assume_role_policy=airbyte_server_instance_role.arn.apply(
        lambda instance_role_arn: json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRole",
                        "Principal": {"AWS": instance_role_arn},
                    },
                ],
            }
        )
    ),
    name=f"airbyte-lakeformation-role-{stack_info.env_suffix}",
    path="/ol-infrastructure/airbyte-app/role/",
    tags=aws_config.tags,
)

iam.RolePolicyAttachment(
    f"airbyte-application-lakeformation-access-policy-{env_name}",
    policy_arn=data_lake_policy.arn,
    role=airbyte_lakeformation_role.name,
)

# Vault policy definition
airbyte_server_vault_policy = vault.Policy(
    "airbyte-server-vault-policy",
    name="airbyte-server",
    policy=Path(__file__).parent.joinpath("airbyte_server_policy.hcl").read_text(),
)

airbyte_vault_k8s_auth_backend_role = vault.kubernetes.AuthBackendRole(
    "airbyte-vault-k8s-auth-backend-role",
    role_name="airbyte",
    backend=cluster_stack.require_output("vault_auth_endpoint"),
    # Only the Vault Secrets Operator's service account (OLVaultK8SResources
    # names it <application_name>-vault). Connector pods run arbitrary images in
    # this namespace and must not be able to log in to Vault.
    bound_service_account_names=["airbyte-vault"],
    bound_service_account_namespaces=[airbyte_namespace],
    token_policies=[airbyte_server_vault_policy.name],
)

# Create the secret mount used for storing configuration secrets
airbyte_vault_mount = vault.Mount(
    "airbyte-server-configuration-secrets-mount",
    path="secret-airbyte",
    type="kv-v2",
    options={"version": 2},
    description="Storage of configuration credentials used in Airbyte connections.",
    opts=ResourceOptions(delete_before_replace=True),
)

# Define a Vault role that can be used to generate credentials for the S3 source policy
vault.aws.SecretBackendRole(
    "airbyte-s3-source-vault-aws-role",
    name="airbyte-sources",
    backend="aws-mitx",
    credential_type="iam_user",
    iam_tags={"OU": "operations", "vault_managed": "True"},
    policy_arns=[s3_source_policy.arn],
)

##################################
#     Network Access Control     #
##################################
# Create security group
airbyte_server_security_group = ec2.SecurityGroup(
    f"airbyte-server-security-group-{env_name}",
    name=f"airbyte-server-{target_vpc_name}-{env_name}",
    description="Access control for airbyte servers",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            protocol="tcp",
            from_port=DEFAULT_HTTPS_PORT,
            to_port=DEFAULT_HTTPS_PORT,
            cidr_blocks=["0.0.0.0/0"],
            description=(
                f"Allow traffic to the airbyte server on port {DEFAULT_HTTPS_PORT}"
            ),
        ),
    ],
    egress=default_egress_args,
    vpc_id=vpc_id,
)

airbyte_db_security_group = ec2.SecurityGroup(
    f"airbyte-db-security-group-{env_name}",
    name=f"airbyte-db-{target_vpc_name}-{env_name}",
    description="Access from airbyte to its own postgres database.",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                airbyte_server_security_group.id,
                vault_stack.require_output("vault_server")["security_group"],
            ],
            cidr_blocks=[target_vpc["cidr"]],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Access to Postgres from Airbyte nodes.",
        ),
        ec2.SecurityGroupIngressArgs(
            cidr_blocks=k8s_pod_subnet_cidrs,
            description="Allow k8s cluster ipblocks to talk to DB",
            from_port=DEFAULT_POSTGRES_PORT,
            protocol="tcp",
            security_groups=[],
            to_port=DEFAULT_POSTGRES_PORT,
        ),
    ],
    tags=aws_config.tags,
    vpc_id=vpc_id,
)

#########################
#     Database Setup    #
#########################
rds_defaults = defaults(stack_info)["rds"]
rds_defaults["instance_size"] = (
    airbyte_config.get("db_instance_size") or rds_defaults["instance_size"]
)
rds_defaults["enhanced_monitoring_interval"] = 0
rds_defaults["performance_insights_enabled"] = False
rds_defaults["use_blue_green"] = False
rds_defaults["read_replica"] = None
rds_password = airbyte_config.require("rds_password")

airbyte_db_config = OLPostgresDBConfig(
    instance_name=f"airbyte-db-{stack_info.env_suffix}",
    password=rds_password,
    storage=airbyte_config.get("db_capacity") or str(AWS_RDS_DEFAULT_DATABASE_CAPACITY),
    subnet_group_name=target_vpc["rds_subnet"],
    security_groups=[airbyte_db_security_group],
    parameter_overrides=[{"name": "rds.force_ssl", "value": 0}],
    tags=aws_config.tags,
    db_name="airbyte",
    **rds_defaults,
)
airbyte_db = OLAmazonDB(airbyte_db_config)

# Shorten a few frequently used attributes from the database
db_address = airbyte_db.db_instance.address
db_port = airbyte_db.db_instance.port
db_name = airbyte_db.db_instance.db_name

# Need special database credentialsA
airbyte_role_statements = postgres_role_statements.copy()
airbyte_role_statements["app"]["create"].append(
    Template("ALTER ROLE ${app_name} WITH CREATEDB;")
)

airbyte_db_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=airbyte_db_config.db_name,
    mount_point=f"{airbyte_db_config.engine}-airbyte",
    db_admin_username=airbyte_db_config.username,
    db_admin_password=rds_password,
    db_host=airbyte_db.db_instance.address,
    role_statements=airbyte_role_statements,
)
airbyte_db_vault_backend = OLVaultDatabaseBackend(airbyte_db_vault_backend_config)


connection_string = Output.all(address=db_address, port=db_port, name=db_name).apply(
    lambda db: (
        "jdbc:postgresql://{address}:{port}/{name}?ssl=true&sslmode=require".format(
            **db
        )
    )
)


##################################
#     General K8S + IAM Config   #
##################################
# Three accounts, so that the pods running connector images, and the API server
# users reach, hold no Kubernetes permissions. The chart binds a Role to
# airbyte-admin that reads every Secret in the namespace and can exec into any
# pod. Only the launcher (starts job pods) and the bootloader (writes the auth
# Secret) call the Kubernetes API. The server has a client too, for the pod and
# node lists in its diagnostics download, but airbyte-admin can't list nodes, so
# it already skips them.
airbyte_service_account_name = "airbyte-admin"
airbyte_platform_service_account_name = "airbyte-platform"
airbyte_jobs_service_account_name = "airbyte-jobs"

airbyte_trust_role_config = OLEKSTrustRoleConfig(
    account_id=aws_account.account_id,
    cluster_name=f"data-{stack_info.name}",
    cluster_identities=cluster_stack.require_output("cluster_identities"),
    description="Trust role for allowing the airbyte service account to "
    "access the aws API",
    policy_operator="StringEquals",
    role_name="airbyte",
    service_account_identifier=[
        f"system:serviceaccount:{airbyte_namespace}:{airbyte_service_account_name}",
        f"system:serviceaccount:{airbyte_namespace}:{airbyte_platform_service_account_name}",
    ],
    network_perimeter_policy_arn=cluster_network_perimeter_policy_arn(cluster_stack),
    tags=aws_config.tags,
)

airbyte_trust_role = OLEKSTrustRole(
    f"{env_name}-ol-trust-role",
    role_config=airbyte_trust_role_config,
)
iam.RolePolicyAttachment(
    "airbyte-service-account-policy-attachement",
    policy_arn=airbyte_app_policy.arn,
    role=airbyte_trust_role.role.name,
)

airbyte_jobs_trust_role = OLEKSTrustRole(
    f"{env_name}-airbyte-jobs-trust-role",
    role_config=OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=f"data-{stack_info.name}",
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        description="Trust role for the pods that run Airbyte connectors",
        policy_operator="StringEquals",
        role_name="airbyte-jobs",
        service_account_identifier=f"system:serviceaccount:{airbyte_namespace}:{airbyte_jobs_service_account_name}",
        network_perimeter_policy_arn=cluster_network_perimeter_policy_arn(
            cluster_stack
        ),
        tags=aws_config.tags,
    ),
)
airbyte_jobs_policy_attachments = [
    iam.RolePolicyAttachment(
        f"airbyte-jobs-{policy_name}-policy-attachment",
        policy_arn=policy.arn,
        role=airbyte_jobs_trust_role.role.name,
    )
    for policy_name, policy in {
        "app": airbyte_jobs_policy,
        "data-lake": data_lake_policy,
        "s3-source": s3_source_policy,
    }.items()
]

airbyte_service_accounts = [
    kubernetes.core.v1.ServiceAccount(
        f"{service_account_name}-service-account",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=service_account_name,
            namespace=airbyte_namespace,
            labels=k8s_global_labels,
            annotations=irsa_service_account_annotations(trust_role.role.arn),
        ),
    )
    for service_account_name, trust_role in {
        airbyte_platform_service_account_name: airbyte_trust_role,
        airbyte_jobs_service_account_name: airbyte_jobs_trust_role,
    }.items()
]

vault_k8s_resources_config = OLVaultK8SResourcesConfig(
    application_name="airbyte",
    namespace=airbyte_namespace,
    labels=k8s_global_labels,
    vault_address=vault_config.require("address"),
    vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
    vault_auth_role_name=airbyte_vault_k8s_auth_backend_role.role_name,
)
vault_k8s_resources = OLVaultK8SResources(
    resource_config=vault_k8s_resources_config,
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[airbyte_vault_k8s_auth_backend_role],
    ),
)

app_db_creds_secret_name = "app-db-creds"  # noqa: S105  # pragma: allowlist secret
app_db_creds_dynamic_secret_config = OLVaultK8SDynamicSecretConfig(
    name="airbyte-app-db-creds",
    dest_secret_labels=k8s_global_labels,
    dest_secret_name=app_db_creds_secret_name,
    exclude_raw=True,
    labels=k8s_global_labels,
    mount=airbyte_db_vault_backend_config.mount_point,
    namespace=airbyte_namespace,
    path="creds/app",
    templates={
        "DATABASE_USER": '{{ get .Secrets "username" }}',
        "DATABASE_PASSWORD": '{{  get .Secrets "password" }}',
    },
    vaultauth=vault_k8s_resources.auth_name,
)
app_db_creds_dynamic_secret = OLVaultK8SSecret(
    "airbyte-app-db-creds-vaultdynamicsecret",
    resource_config=app_db_creds_dynamic_secret_config,
)

# Values for Airbyte's built-in auth. The bootloader copies them into
# airbyte-auth-secrets, the Secret the server reads, on every install and
# upgrade. Left to itself it keeps whatever that Secret already holds, and the
# December 2026 attacker read it. Pods read these keys as env vars at start, so a
# changed value takes effect only once each Airbyte pod restarts.
airbyte_auth_config_secret_name = "airbyte-auth-config"  # noqa: S105  # pragma: allowlist secret
airbyte_auth_config = {
    "AB_INSTANCE_ADMIN_CLIENT_ID": airbyte_config.require_secret(
        "instance_admin_client_id"
    ),
    "AB_INSTANCE_ADMIN_CLIENT_SECRET": airbyte_config.require_secret(
        "instance_admin_client_secret"
    ),
    "AB_INSTANCE_ADMIN_PASSWORD": airbyte_config.require_secret(
        "instance_admin_password"
    ),
    "AB_JWT_SIGNATURE_SECRET": airbyte_config.require_secret("jwt_signature_secret"),
}
airbyte_auth_config_secret = kubernetes.core.v1.Secret(
    f"airbyte-auth-config-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=airbyte_auth_config_secret_name,
        namespace=airbyte_namespace,
        labels=k8s_global_labels,
    ),
    string_data=airbyte_auth_config,
)
# Unsecret so the Helm values stay readable in previews. The values hashed are
# random, so the digest gives nothing away.
airbyte_auth_config_digest = Output.unsecret(
    Output.json_dumps(airbyte_auth_config).apply(
        lambda config: hashlib.sha256(config.encode()).hexdigest()
    )
)

# Airbyte's community edition has one API application, the instance admin, and
# cannot create others. Dagster signs in as it, so this is a copy of the admin
# client credential for Dagster's Vault policy to read.
airbyte_dagster_api_client_secret = vault.kv.SecretV2(
    f"airbyte-dagster-api-client-{stack_info.env_suffix}",
    mount=airbyte_vault_mount.path,
    name="dagster-api-client",
    data_json=Output.json_dumps(
        {
            "client_id": airbyte_config.require_secret("instance_admin_client_id"),
            "client_secret": airbyte_config.require_secret(
                "instance_admin_client_secret"
            ),
        }
    ),
)

default_resources_definition = {
    "requests": {
        "cpu": "200m",
        "memory": "0.5Gi",
    },
}

# Below the 7-day floor of ol-data-platform's Iceberg orphan-file deletes, which
# would remove the files of a sync still running past it. Dagster's
# run_monitoring cap doesn't reach these: the lakehouse code location doesn't
# cancel a sync when its run ends. airbyte-cron's workload monitor fails a sync
# workload older than this (default 30 days), and the replication pod exits on
# its next heartbeat. syncJobMaxTimeoutDays is not a deadline: nothing in the
# platform reads it.
SYNC_WORKLOAD_TIMEOUT = "P2D"

# What Airbyte's pods may connect to. The December 2026 attacker ran shell
# payloads as connector pods, which could reach every service in the cluster and
# our other VPCs. Policies add up, so a pod that none of the narrower ones
# selects gets DNS and nothing else.
#
# Connector pods run images we don't write. They reach public HTTPS, the
# databases they extract from, and the two Airbyte APIs the orchestrator and
# sidecar containers in the same pod call. A policy can't tell those containers
# apart, so connector code can still reach the server API, where Airbyte's own
# auth is the only check. They have no reason to reach Temporal, which has no
# authentication. As of December 2026 no source uses an SSH tunnel.
#
# Two inactive sources fail if they are turned back on: Open Discussions, whose
# publicly accessible database resolves to a public address from this VPC, and
# the forum MongoDB clusters behind Atlas PrivateLink.
AIRBYTE_SERVER_PORT = 8001
AIRBYTE_WORKLOAD_API_PORT = 8007
AIRBYTE_MANIFEST_SERVER_PORT = 8080
AIRBYTE_TEMPORAL_PORT = 7233


def _airbyte_component_rule(
    component: str, port: int
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    return k8s_egress.pods_rule(
        {"app.kubernetes.io/instance": "airbyte", "app.kubernetes.io/name": component},
        [port],
    )


airbyte_job_api_rules = [
    _airbyte_component_rule("server", AIRBYTE_SERVER_PORT),
    _airbyte_component_rule("workload-api-server", AIRBYTE_WORKLOAD_API_PORT),
]
airbyte_egress_policies = [
    k8s_egress.egress_policy(
        f"airbyte-{policy_name}-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"airbyte-{policy_name}",
            namespace=airbyte_namespace,
            labels=k8s_global_labels,
        ),
        pod_selector=pod_selector,
        rules=rules,
    )
    for policy_name, pod_selector, rules in (
        (
            "default-egress",
            kubernetes.meta.v1.LabelSelectorArgs(),
            [k8s_egress.dns_rule()],
        ),
        (
            "connector-egress",
            kubernetes.meta.v1.LabelSelectorArgs(match_labels={"airbyte": "job-pod"}),
            [
                k8s_egress.public_https_rule(),
                *airbyte_job_api_rules,
                *k8s_egress.application_database_rules(network_stack),
            ],
        ),
        # The manifest server runs the manifests that connector authors write.
        (
            "manifest-server-egress",
            k8s_egress.label_in("app.kubernetes.io/name", ["manifest-server"]),
            [k8s_egress.public_https_rule()],
        ),
        # The chart's other pods. Job pods don't carry the instance label.
        (
            "platform-egress",
            kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={"app.kubernetes.io/instance": "airbyte"},
                match_expressions=[
                    kubernetes.meta.v1.LabelSelectorRequirementArgs(
                        key="app.kubernetes.io/name",
                        operator="NotIn",
                        values=["manifest-server"],
                    )
                ],
            ),
            [
                k8s_egress.public_https_rule(),
                *airbyte_job_api_rules,
                _airbyte_component_rule(
                    "manifest-server", AIRBYTE_MANIFEST_SERVER_PORT
                ),
                _airbyte_component_rule("temporal", AIRBYTE_TEMPORAL_PORT),
                k8s_egress.vpc_rule(
                    target_vpc["cidr"],
                    [DEFAULT_POSTGRES_PORT],
                    except_cidrs=k8s_pod_subnet_cidrs,
                ),
            ],
        ),
        # The launcher starts job pods and the bootloader writes the auth Secret.
        (
            "kubernetes-api-egress",
            k8s_egress.label_in(
                "app.kubernetes.io/name", ["bootloader", "workload-launcher"]
            ),
            [k8s_egress.kubernetes_api_rule(target_vpc["k8s_service_subnet_cidr"])],
        ),
    )
]

airbyte_helm_release = kubernetes.helm.v3.Release(
    "airbyte-helm-release",
    kubernetes.helm.v3.ReleaseArgs(
        name="airbyte",
        chart="airbyte",
        version=VERSIONS["AIRBYTE_CHART"],
        namespace=airbyte_namespace,
        cleanup_on_fail=True,
        max_history=10,
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://airbytehq.github.io/charts",
        ),
        values={
            "global": {
                "image": {
                    "registry": "610119931565.dkr.ecr.us-east-1.amazonaws.com/dockerhub",  # noqa: E501
                },
                "airbyteUrl": f"https://{airbyte_config.require('web_host_domain')}",
                # Disabling this for now, but leaving it for documentation about how to
                # customize the host reported in `next` parameters for API
                # requests. (TMM 2025-09-29)
                # "api": {"host": f"https://{airbyte_config.require('api_host_domain')}"},  # noqa: ERA001
                # "server": {  # noqa: ERA001
                #     "host": f"https://{airbyte_config.require('web_host_domain')}"
                # },
                # The chart runs job pods as this account and has no separate
                # setting for them, so every component below names its own. The
                # manifest server doesn't fall back to this: the chart creates an
                # account for it.
                "serviceAccountName": airbyte_jobs_service_account_name,
                "deploymentMode": "oss",
                "edition": "community",
                # AWS SDK v1 (Java) uses AWS_REGION (not AWS_DEFAULT_REGION) in its
                # EnvironmentVariableRegionProvider. Without this, WebIdentity/IRSA
                # credential providers fall through to IMDS which is blocked in EKS.
                # The chart ignores global.extraEnv and reads env_vars instead.
                "env_vars": {"AWS_REGION": aws_config.region},
                # The gateway's OIDC login guards only the web host. The API
                # host can't carry gateway auth, because Airbyte's own Bearer
                # token needs the Authorization header, so Airbyte checks every
                # API call itself. The web UI asks for the instance admin
                # password after the OIDC login.
                "auth": {
                    "enabled": True,
                    "secretName": airbyte_auth_config_secret_name,
                },
                "database": {
                    "type": "external",
                    "secretName": app_db_creds_secret_name,
                    "userSecretKey": "DATABASE_USER",  # pragma: allowlist secret
                    "passwordSecretKey": "DATABASE_PASSWORD",  # pragma: allowlist secret  # noqa: E501
                    "host": db_address,
                    "name": db_name,
                    "port": DEFAULT_POSTGRES_PORT,
                    "jdbcUrl": connection_string,
                    # Chart v2.1 always injects CONFIG_DATABASE_REPLICA_USER and
                    # CONFIG_DATABASE_REPLICA_PASSWORD from the same secret.  We
                    # don't run a read replica, so point these keys at the
                    # existing DATABASE_USER / DATABASE_PASSWORD values so the
                    # bootloader pod can start successfully.
                    "replica": {
                        "userSecretKey": "DATABASE_USER",  # pragma: allowlist secret
                        "passwordSecretKey": "DATABASE_PASSWORD",  # pragma: allowlist secret  # noqa: E501
                    },
                },
                "storage": {
                    "type": "s3",
                    "bucket": {
                        "log": airbyte_bucket_name,
                        "state": airbyte_bucket_name,
                        "workloadOutput": airbyte_bucket_name,
                        "activityPayload": airbyte_bucket_name,
                        "auditLogging": airbyte_bucket_name,
                    },
                    "s3": {
                        "region": aws_config.region,
                        "authenticationType": "instanceProfile",
                    },
                },
                "secretsManager": {
                    "enabled": True,
                    "type": "AWS_SECRET_MANAGER",
                    "awsSecretManager": {
                        # The policy scopes Secrets Manager ARNs to this region.
                        "region": aws_config.region,
                        "authenticationType": "instanceProfile",
                        "tags": [{"key": "OU", "value": "data"}],
                    },
                },
                # In Airbyte chart v2 the v1 path global.jobs.resources was
                # replaced by global.workloads.resources.  The v2 path controls:
                #   mainContainer  → JOB_MAIN_CONTAINER_MEMORY_{LIMIT,REQUEST}
                #                    (source / destination connector containers)
                #   replication    → REPLICATION_ORCHESTRATOR_MEMORY_{LIMIT,REQUEST}
                #                    (JVM orchestrator container)
                # Running syncs have shown destination containers reaching ~1.8Gi
                # and orchestrators hitting java.lang.OutOfMemoryError: Java heap
                # space at the previous 2Gi ceiling.  Raising both to 4Gi gives
                # the JVM adequate heap while keeping requests modest so Karpenter
                # doesn't over-provision.
                "workloads": {
                    "resources": {
                        "mainContainer": {
                            "memory": {"limit": "4Gi", "request": "2Gi"},
                            "cpu": {"limit": "2", "request": "1"},
                        },
                        "replication": {
                            "memory": {"limit": "4Gi", "request": "2Gi"},
                            "cpu": {"limit": "2", "request": "1"},
                        },
                    },
                    "containerOrchestrator": {
                        "secretName": "",
                        "secretMountPath": "",
                    },
                },
                "jobs": {
                    "kube": {"annotations": {"karpenter.sh/do-not-disrupt": "true"}},
                },
            },
            "postgresql": {"enabled": False},
            "serviceAccount": {
                "create": True,
                "name": airbyte_service_account_name,
                "annotations": irsa_service_account_annotations(
                    airbyte_trust_role.role.arn
                ),
            },
            "webapp": {
                "enabled": False,
            },
            "server": {
                "enabled": True,
                "serviceAccountName": airbyte_platform_service_account_name,
                "replicaCount": 2,
                "deploymentStrategyType": "RollingUpdate",
                "podLabels": workload_labels(Component.api),
                "resources": {
                    "requests": {"memory": "1Gi", "cpu": "300m"},
                    "limits": {"memory": "2Gi", "cpu": "500m"},
                },
                # The server takes about a minute to start on this CPU limit.
                # The chart's 30 second delay kills it at about that point, so
                # it restarts until one start happens to be fast enough.
                "livenessProbe": {"initialDelaySeconds": 180},
                "httpIdleTimeout": "20m",
                "extraEnv": [  # How long to attempt new source schema discovery
                    {"name": "READ_TIMEOUT", "value": "30m"},
                ],
            },
            "worker": {
                "enabled": True,
                "serviceAccountName": airbyte_platform_service_account_name,
                "hpa": {"enabled": True},
                "podLabels": workload_labels(Component.worker),
                "resources": {
                    "requests": {"memory": "500Mi", "cpu": "100m"},
                    "limits": {"memory": "1Gi", "cpu": "200m"},
                },
                "syncJobMaxTimeoutDays": 45,
            },
            "workloadLauncher": {
                "enabled": True,
                "serviceAccountName": airbyte_service_account_name,
                # The launcher reads the job pods' account from a ConfigMap at
                # startup. Without a change to its own pod template, a running
                # launcher keeps starting jobs under the previous account.
                "podAnnotations": {
                    "ol.mit.edu/job-service-account": airbyte_jobs_service_account_name
                },
                "hpa": {"enabled": True},
                "podLabels": workload_labels(Component.controller),
                "resources": {
                    "requests": {"memory": "500Mi", "cpu": "100m"},
                    "limits": {"memory": "1Gi", "cpu": "200m"},
                },
                # The launcher takes about 45 seconds to start on this CPU
                # limit. The chart's defaults kill it after three failed
                # probes, at about 50 seconds.
                "livenessProbe": {"initialDelaySeconds": 120},
            },
            "metrics": {
                "enabled": False,
            },
            "airbyteBootloader": {
                "enabled": True,
                "serviceAccountName": airbyte_service_account_name,
                "podLabels": k8s_global_labels,
                # The bootloader is a Helm hook, so it only re-copies
                # airbyte-auth-config when the release's values change.
                "podAnnotations": {
                    "ol.mit.edu/auth-config-sha256": airbyte_auth_config_digest,
                },
                "resources": default_resources_definition,
                "log": {
                    "level": "DEBUG",
                },
            },
            "temporal": {
                "enabled": True,
                "serviceAccountName": airbyte_platform_service_account_name,
                "replicaCount": 1,
                "podLabels": workload_labels(Component.queue),
                "resources": default_resources_definition,
            },
            "cron": {
                "enabled": True,
                "serviceAccountName": airbyte_platform_service_account_name,
                "replicaCount": 1,
                "podLabels": workload_labels(Component.worker),
                "resources": default_resources_definition,
                "extraEnv": [
                    {"name": "SYNC_WORKLOAD_TIMEOUT", "value": SYNC_WORKLOAD_TIMEOUT},
                ],
            },
            # manifestServer replaces connectorBuilderServer in chart 2.1+
            # (connectorBuilderServer was removed; manifestServer is now enabled)
            "manifestServer": {
                "enabled": True,
                "podLabels": workload_labels(Component.api),
                "resources": default_resources_definition,
            },
            "workloadApiServer": {
                "serviceAccountName": airbyte_platform_service_account_name,
                "podLabels": workload_labels(Component.api),
                "resources": default_resources_definition,
            },
        },
        skip_await=True,
    ),
    opts=ResourceOptions(
        depends_on=[
            app_db_creds_dynamic_secret,
            airbyte_auth_config_secret,
            airbyte_trust_role,
            *airbyte_jobs_policy_attachments,
            *airbyte_service_accounts,
            *airbyte_egress_policies,
            airbyte_db_vault_backend,
            airbyte_db,
        ],
        delete_before_replace=True,
    ),
)

# A filthy hack to override the development.yaml file that comes standard with
# the installation of temporal.
#
# This WILL NOT take effect until temporal is restarted manually with something like:
# `kubectl rollout restart deployment airbyte-temporal -n airbyte`
override_dynamicconfig_data = (
    Path(__file__).parent.joinpath("files/override-dynamicconfig.yaml").read_text()
)

override_dynamicconfig_configmap_patch = kubernetes.core.v1.ConfigMapPatch(
    "airbyte-override-dynamicconfig-configmap-patch",
    metadata=kubernetes.meta.v1.ObjectMetaPatchArgs(
        name="airbyte-temporal-dynamicconfig",
        namespace=airbyte_namespace,
        annotations={
            "pulumi.com/patchForce": "true",
        },
    ),
    data={"development.yaml": override_dynamicconfig_data},
    opts=ResourceOptions(
        parent=airbyte_helm_release,
        depends_on=[airbyte_helm_release],
        delete_before_replace=True,
    ),
)

##################################
##    APISix Ingress Setup      ##
##################################

airbyte_web_domain = airbyte_config.require("web_host_domain")
airbyte_api_domain = airbyte_config.require("api_host_domain")

# Setup OIDC resources for web interface using the same Vault secret path
# as the old traefik-forward-auth
airbyte_oidc_resources = OLApisixOIDCResources(
    f"airbyte-oidc-resources-{stack_info.env_suffix}",
    oidc_config=OLApisixOIDCConfig(
        application_name="airbyte",
        k8s_namespace=airbyte_namespace,
        k8s_labels=k8s_global_labels,
        oidc_scope="openid profile email",
        oidc_session_idling_timeout=0,
        oidc_session_rolling_timeout=0,
        credentials=OLApisixOIDCVaultCredentials(
            mount="secret-operations",
            mount_type="kv-v1",
            path="sso/airbyte",
            vaultauth=vault_k8s_resources.auth_name,
        ),
    ),
    opts=ResourceOptions(
        depends_on=[airbyte_helm_release],
        delete_before_replace=True,
    ),
)

# TLS certificate configuration for web interface
airbyte_web_tls_secret_name = "airbyte-webapp-tls"  # pragma: allowlist secret # noqa: S105
cert_manager_certificate_web = OLCertManagerCert(
    f"airbyte-web-cert-manager-certificate-{stack_info.env_suffix}",
    cert_config=OLCertManagerCertConfig(
        application_name="airbyte-web",
        k8s_namespace=airbyte_namespace,
        k8s_labels=k8s_global_labels,
        create_apisixtls_resource=True,
        dest_secret_name=airbyte_web_tls_secret_name,
        dns_names=[airbyte_web_domain],
    ),
)

# TLS certificate configuration for API interface
airbyte_api_tls_secret_name = "airbyte-api-tls"  # pragma: allowlist secret # noqa: S105
cert_manager_certificate_api = OLCertManagerCert(
    f"airbyte-api-cert-manager-certificate-{stack_info.env_suffix}",
    cert_config=OLCertManagerCertConfig(
        application_name="airbyte-api",
        k8s_namespace=airbyte_namespace,
        k8s_labels=k8s_global_labels,
        create_apisixtls_resource=True,
        dest_secret_name=airbyte_api_tls_secret_name,
        dns_names=[airbyte_api_domain],
    ),
)

# Shared plugin config.  Both routes below predate OLApisixSharedPlugins and
# referenced no plugin config at all, so neither emitted a prometheus series or
# an OTLP span -- airbyte was simply absent from any gateway dashboard broken
# down by route -- and both served every response uncompressed.
#
# enable_cors=False: airbyte is reached through its own two hosts, the web UI
# behind an APISIX-managed session cookie and the API behind Airbyte's own
# token auth.  Nothing calls either from another origin, so there is no reason to
# take on the wildcard reflect-with-credentials CORS default.
airbyte_shared_plugins = OLApisixSharedPlugins(
    f"airbyte-{stack_info.env_suffix}-ol-shared-plugins",
    plugin_config=OLApisixSharedPluginsConfig(
        application_name="airbyte",
        resource_suffix="ol-shared-plugins",
        k8s_namespace=airbyte_namespace,
        k8s_labels=k8s_global_labels,
        enable_cors=False,
    ),
)

# Without a NetworkPolicy any pod in the cluster reaches
# airbyte-airbyte-server-svc:8001 directly, past the gateway's deny routes: a
# Dagster run pod, or an OpenMetadata test-connection pod fetching a URL a user
# supplied. Temporal, the workload API and the manifest server are reachable the
# same way. This admits traffic from Airbyte's own pods (server, worker, launcher,
# cron and the connector pods they start) and from the gateway to the server,
# and refuses everything else. Kubelet probes come from the node, which
# NetworkPolicy always admits. Dagster reaches Airbyte through the gateway
# (api_host_domain).
#
# This closes the path from other namespaces, not the path from a connector that
# is already running. A connector runs whatever image its definition names, in
# the same pod as the replication orchestrator, which calls the server's API, so
# no NetworkPolicy can admit one and refuse the other. That connector can call
# the server directly, past the gateway's deny routes below. Those routes are
# what keep a new image from being added.
#
# OpenMetadata's Airbyte ingestion (substructure/open_metadata,
# scripts/airbyte_metadata.py) is left out on purpose, as it is from the Dagster
# webserver policy: OpenMetadata runs test-connection workflows that fetch URLs a
# user supplies, under the same service account, so admitting its pods admits
# whoever can drive OpenMetadata. It goes through the gateway instead; see
# openmetadata_gateway.py.
kubernetes.networking.v1.NetworkPolicy(
    f"airbyte-namespace-ingress-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="airbyte-namespace-ingress",
        namespace=airbyte_namespace,
        labels=k8s_global_labels,
    ),
    spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
        pod_selector=kubernetes.meta.v1.LabelSelectorArgs(),
        policy_types=["Ingress"],
        ingress=[
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    kubernetes.networking.v1.NetworkPolicyPeerArgs(
                        pod_selector=kubernetes.meta.v1.LabelSelectorArgs()
                    )
                ],
            ),
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    kubernetes.networking.v1.NetworkPolicyPeerArgs(
                        namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                            match_labels={"kubernetes.io/metadata.name": "operations"}
                        ),
                        pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                            match_labels={
                                "app.kubernetes.io/name": "apache-apisix",
                                "app.kubernetes.io/component": "gateway",
                            }
                        ),
                    )
                ],
                ports=[
                    kubernetes.networking.v1.NetworkPolicyPortArgs(
                        port=AIRBYTE_SERVER_PORT
                    )
                ],
            ),
        ],
    ),
)

# A custom connector definition names any image, and Airbyte runs it as a
# connector pod with whatever entrypoint the image has. The December 2026
# attacker used that to run alpine with a shell and read the connector configs.
# The connector builder runs a user-written manifest that fetches any URL from
# inside the cluster. The gateway refuses both on either host. Definitions that
# already exist keep syncing, because the worker calls the server inside the
# namespace, not through the gateway. Updating a definition's version stays
# allowed: SourceDefinitionUpdate and DestinationDefinitionUpdate change only
# the tag, not the repository. actor_definitions/update takes a new image name,
# so it is refused. notifications/try and try_webhook make the server POST to a
# webhook URL the caller names, from inside the cluster, so they are refused
# as well. The routes match every method, so reads under these paths are
# refused too, on purpose: the config API takes POST for reads and writes
# alike, so a method match could not tell them apart, and nothing we run reads
# the public API's definition lists (Dagster calls /workspaces/{id},
# /connections, /jobs and /destinations/{id}).
airbyte_connector_definition_deny_plugin = OLApisixPluginConfig(
    name="fault-injection",
    config={
        "abort": {
            "http_status": 403,
            "body": "Custom connector definitions and the connector builder "
            "are disabled on this Airbyte instance.\n",
        }
    },
)
airbyte_connector_definition_deny_priority = 20

# The API host has no gateway login, and Airbyte answers these without a token:
# instance_configuration/setup rewrites the default organization's email, which
# is the UI login name; /api/login takes the admin password with no rate limit;
# dataplanes/token and service_accounts/token trade a dataplane credential,
# which the attacker read, for a token; SCIM checks a token of its own. Dagster
# needs none of them, and Airbyte's own pods call the server inside the
# namespace. The web host keeps them behind its OIDC login.
airbyte_api_host_deny_plugin = OLApisixPluginConfig(
    name="fault-injection",
    config={
        "abort": {
            "http_status": 403,
            "body": "This path is not served on the Airbyte API host.\n",
        }
    },
)

# OpenMetadata's Airbyte ingestion gets a key and a path that only reads.
openmetadata_route_configs: list[OLApisixRouteConfig] = []
openmetadata_route_dependencies: list[Resource] = []
if airbyte_config.get_bool("openmetadata_ingestion_route"):
    openmetadata_key_secret_name = (
        "openmetadata-ingestion-key"  # pragma: allowlist secret  # noqa: S105
    )
    # The ingress controller takes a key-auth consumer's key from the `key` field.
    openmetadata_key_secret = kubernetes.core.v1.Secret(
        f"airbyte-openmetadata-ingestion-key-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=openmetadata_key_secret_name,
            namespace=airbyte_namespace,
            labels=k8s_global_labels,
        ),
        string_data={
            "key": Output.secret(
                read_yaml_secrets(
                    Path(f"open_metadata/secrets.{stack_info.env_suffix}.yaml")
                )["airbyte"]["gateway_key"]
            ),
        },
        opts=ResourceOptions(delete_before_replace=True),
    )
    openmetadata_consumer = kubernetes.apiextensions.CustomResource(
        f"airbyte-openmetadata-apisix-consumer-{stack_info.env_suffix}",
        api_version="apisix.apache.org/v2",
        kind="ApisixConsumer",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=OPENMETADATA_CONSUMER_NAME,
            namespace=airbyte_namespace,
            labels=k8s_global_labels,
        ),
        spec={
            "ingressClassName": "apache-apisix",
            "authParameter": {
                "keyAuth": {"secretRef": {"name": openmetadata_key_secret_name}},
            },
        },
        opts=ResourceOptions(depends_on=[openmetadata_key_secret]),
    )
    # Not airbyte-auth-config: the ingress controller copies every key of the
    # Secret into the gateway's config, and that one also holds the admin password
    # and the JWT signing key.
    openmetadata_admin_client_secret_name = (
        "openmetadata-route-admin-client"  # pragma: allowlist secret  # noqa: S105
    )
    openmetadata_admin_client_secret = kubernetes.core.v1.Secret(
        f"airbyte-openmetadata-route-admin-client-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=openmetadata_admin_client_secret_name,
            namespace=airbyte_namespace,
            labels=k8s_global_labels,
        ),
        string_data=openmetadata_admin_client_secret_data(
            airbyte_config.require_secret("instance_admin_client_id"),
            airbyte_config.require_secret("instance_admin_client_secret"),
        ),
        opts=ResourceOptions(delete_before_replace=True),
    )
    openmetadata_route_dependencies += [
        openmetadata_consumer,
        openmetadata_admin_client_secret,
    ]
    openmetadata_route_configs.append(
        OLApisixRouteConfig(
            route_name="airbyte-openmetadata",
            # Above the API route's /*, which has no gateway login.
            priority=20,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_api_domain],
            paths=[f"{OPENMETADATA_PATH_PREFIX}/*"],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
            plugins=openmetadata_route_plugins(
                airbyte_namespace,
                f"http://airbyte-airbyte-server-svc.{airbyte_namespace}"
                f".svc.cluster.local:{AIRBYTE_SERVER_PORT}",
                openmetadata_admin_client_secret_name,
            ),
        )
    )

# APISix route configuration
airbyte_apisix_route = OLApisixRoute(
    f"airbyte-apisix-route-{stack_info.env_suffix}",
    route_configs=[
        OLApisixRouteConfig(
            route_name="airbyte-deny-connector-definitions",
            priority=airbyte_connector_definition_deny_priority,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_web_domain, airbyte_api_domain],
            paths=[
                "/api/v1/source_definitions/create_custom*",
                "/api/v1/destination_definitions/create_custom*",
                "/api/v1/actor_definitions/*",
                "/api/v1/declarative_source_definitions/*",
                "/api/v1/connector_builder_projects/*",
                "/api/v1/connector_builder_assist/*",
                "/api/v1/notifications/try*",
            ],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
            plugins=[airbyte_connector_definition_deny_plugin],
        ),
        # The public API creates custom definitions under
        # /workspaces/{workspaceId}/definitions/{sources,destinations,
        # declarative_sources}. A path can only end in a wildcard, so the
        # workspace id segment is matched by expression.
        OLApisixRouteConfig(
            route_name="airbyte-deny-public-api-definitions",
            priority=airbyte_connector_definition_deny_priority,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_web_domain, airbyte_api_domain],
            paths=["/api/public/v1/workspaces/*"],
            exprs=[
                {
                    "subject": {"scope": "Path"},
                    "op": "RegexMatch",
                    "value": "^/api/public/v1/workspaces/[^/]+/definitions(/|$)",
                }
            ],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
            plugins=[airbyte_connector_definition_deny_plugin],
        ),
        OLApisixRouteConfig(
            route_name="airbyte-api-deny-anonymous",
            priority=airbyte_connector_definition_deny_priority,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_api_domain],
            paths=[
                "/api/v1/instance_configuration/setup*",
                "/api/login*",
                "/api/oauth/access_token*",
                "/api/v1/dataplanes/token*",
                "/api/v1/service_accounts/token*",
                "/scim/*",
            ],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
            plugins=[airbyte_api_host_deny_plugin],
        ),
        # Web interface with OIDC authentication
        OLApisixRouteConfig(
            route_name="airbyte-web",
            priority=10,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_web_domain],
            paths=["/*"],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
            plugins=[
                OLApisixPluginConfig(
                    **airbyte_oidc_resources.get_full_oidc_plugin_config(
                        unauth_action="auth"
                    )
                ),
                # Everyone shares Airbyte's one admin account, so only the
                # gateway can say who made a change.
                gateway_actor_log_plugin(),
            ],
        ),
        # API interface. Airbyte checks the caller's Bearer token itself.
        OLApisixRouteConfig(
            route_name="airbyte-api",
            priority=10,
            shared_plugin_config_name=airbyte_shared_plugins.resource_name,
            hosts=[airbyte_api_domain],
            paths=["/*"],
            backend_service_name="airbyte-airbyte-server-svc",
            backend_service_port=AIRBYTE_SERVER_PORT,
        ),
        *openmetadata_route_configs,
    ],
    k8s_namespace=airbyte_namespace,
    k8s_labels=k8s_global_labels,
    opts=ResourceOptions(
        depends_on=[
            airbyte_helm_release,
            airbyte_oidc_resources,
            airbyte_shared_plugins,
            *openmetadata_route_dependencies,
        ]
    ),
)

export("lakeformation_role_arn", airbyte_lakeformation_role.arn)
