"""Deploy Superset to EKS."""

import json
import os
from pathlib import Path
from typing import Any

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import Config, Output, ResourceOptions, export, log
from pulumi_aws import ec2, get_caller_identity, route53, ses

from bridge.lib.magic_numbers import (
    DEFAULT_POSTGRES_PORT,
    DEFAULT_REDIS_PORT,
    FIVE_MINUTES,
)
from bridge.lib.versions import SUPERSET_CHART_VERSION
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.components.applications.eks import (
    OLEKSAuthBinding,
    OLEKSAuthBindingConfig,
)
from ol_infrastructure.components.aws.cache import OLAmazonCache, OLAmazonRedisConfig
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.eks import (
    OLEKSGateway,
    OLEKSGatewayConfig,
    OLEKSGatewayListenerConfig,
    OLEKSGatewayRouteConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SDynamicSecretConfig,
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
    OLVaultPostgresDatabaseConfig,
    OLVaultRestartTarget,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    ecr_image_uri,
    irsa_service_account_annotations,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION
from ol_infrastructure.lib.k8s_vpa import make_vpa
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
from ol_infrastructure.lib.vault import setup_vault_provider

setup_vault_provider()
superset_config = Config("superset")
stack_info = parse_stack()
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
dns_stack = make_stack_reference(projects.DNS, "default")
vault_infra_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
vault_mount_stack = make_stack_reference(
    projects.VAULT_STATIC_MOUNTS, f"operations.{stack_info.name}"
)
policy_stack = make_stack_reference(projects.POLICIES, "default")
cluster_stack = make_stack_reference(projects.EKS, f"data.{stack_info.name}")

mitol_zone_id = dns_stack.require_output("ol")["id"]
operations_vpc = network_stack.require_output("operations_vpc")
data_vpc = network_stack.require_output("data_vpc")
superset_env = f"data-{stack_info.env_suffix}"
superset_vault_kv_path = vault_mount_stack.require_output("superset_kv")["path"]
aws_config = AWSBase(tags={"OU": "data", "Environment": superset_env})

SUPERSET_TAG = os.environ.get("SUPERSET_IMAGE_TAG", "latest")
# The release's fullnameOverride, which names the web Service and prefixes
# the chart's other resources (superset-worker, superset-mcp), and the web
# Service's port. Report workers and the gateway route use both.
SUPERSET_SERVICE_NAME = "superset"
SUPERSET_SERVICE_PORT = 8088

# Kubernetes provider setup
# mypy/pylance: Output[str] is acceptable at runtime
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))
superset_namespace = "superset"
# Validate namespace exists in the cluster (declared by EKS stack)
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(superset_namespace, ns)
)
# Use a valid, existing service enum for labels
k8s_labels = K8sAppLabels(
    application=Application.superset,
    product=Product.data,
    service=Services.superset,
    source_repository="https://apache.github.io/superset",
    ou=BusinessUnit.data,
    stack=stack_info,
)
k8s_global_labels = k8s_labels.model_dump()


def workload_labels(component: Component) -> dict[str, str]:
    """Label one Superset Deployment with its role and alert tier.

    Superset is an internal BI tool, so every workload is notify.

    :param component: The Deployment's functional role.
    :returns: The stack's ol.mit.edu labels plus component and alert_tier.
    """
    return k8s_labels.workload_labels(alert_tier=AlertTier.notify, component=component)


aws_account = get_caller_identity()
superset_domain = superset_config.require("domain")
superset_mail_domain = f"mail.{superset_domain}"

# S3 policy for Superset pods (IRSA)
superset_bucket_name = f"ol-superset-{stack_info.env_suffix}"
superset_policy_document = {
    "Version": IAM_POLICY_VERSION,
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
                "s3:GetObject",
                "s3:PutObject",
                "s3:DeleteObject*",
            ],
            "Resource": [
                f"arn:aws:s3:::{superset_bucket_name}",
                f"arn:aws:s3:::{superset_bucket_name}/*",
            ],
        },
        {
            "Effect": "Allow",
            "Action": ["ses:SendEmail", "ses:SendRawEmail"],
            "Resource": [
                "arn:*:ses:*:*:identity/*mit.edu",
                f"arn:aws:ses:*:*:configuration-set/superset-{superset_env}",
            ],
        },
        {
            "Effect": "Allow",
            "Action": ["ses:GetSendQuota"],
            "Resource": "*",
        },
        {
            "Effect": "Allow",
            "Action": [
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
            ],
            "Resource": [
                # Foundation models (single-region invocation)
                "arn:aws:bedrock:*::foundation-model/anthropic.*",
                # Cross-region inference profiles
                "arn:aws:bedrock:*:*:inference-profile/us.anthropic.*",
            ],
        },
    ],
}

superset_parliament_config: dict[str, Any] = {
    # Bedrock policy only covers foundation-model and inference-profile resource
    # types; parliament flags unmatched resource types for InvokeModel actions.
    "RESOURCE_MISMATCH": {},
}

_POLICY_DIR = Path(__file__).parent

# Build the Vault policy text dynamically so the exact mount path is baked in
# without wildcards. StarRocks only has QA and Production substructure stacks,
# so skip on CI. The mount name is not environment-specific: QA and Production
# each run their own, entirely separate Vault deployment, so that server (not
# the mount path) is what scopes the environment.
starrocks_vault_mount_path = "database-starrocks"
superset_vault_policy_kwargs: dict[str, Any]
if stack_info.name != "CI":
    _base_vault_policy = (_POLICY_DIR / "superset_server_policy.hcl").read_text(
        encoding="utf-8"
    )
    superset_vault_policy_kwargs = {
        "vault_policy_text": (
            _base_vault_policy
            + f'\npath "{starrocks_vault_mount_path}/creds/readonly" {{\n'
            '  capabilities = ["read"]\n'
            "}\n"
        )
    }
else:
    superset_vault_policy_kwargs = {
        "vault_policy_path": _POLICY_DIR / "superset_server_policy.hcl"
    }

superset_app = OLEKSAuthBinding(
    OLEKSAuthBindingConfig(
        application_name="superset",
        namespace=superset_namespace,
        stack_info=stack_info,
        aws_config=aws_config,
        iam_policy_document=superset_policy_document,
        parliament_config=superset_parliament_config,
        **superset_vault_policy_kwargs,
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        irsa_service_account_name="superset",
        vault_sync_service_account_names="superset-vault",
        k8s_labels=k8s_labels,
    )
)

superset_secrets = read_yaml_secrets(
    Path(f"superset/data.{stack_info.env_suffix}.yaml")
)
# To rotate SECRET_KEY, move the old value to app-config.previous_secret_key in
# SOPS. While that field exists, the init job re-encrypts the credentials Superset
# stores in its database. Remove it once that has run, so pods drop the old key.
rekey_in_progress = "previous_secret_key" in superset_secrets["app-config"]
if rekey_in_progress:
    log.warn(
        "app-config.previous_secret_key is set, so this deploy re-encrypts Superset's"
        " stored credentials. Remove it from SOPS once the init job has succeeded."
    )
reencrypt_command = "python /app/configs/reencrypt_secrets.py; "
superset_vault_secrets = {
    path: vault.kv.SecretV2(
        f"superset-vault-secret-{path}",
        mount=superset_vault_kv_path,
        name=path,
        data_json=json.dumps(data),
    )
    for path, data in superset_secrets.items()
}

########################################
# Create SES Service For superset Emails #
########################################

superset_ses_domain_identity = ses.DomainIdentity(
    "superset-ses-domain-identity",
    domain=superset_mail_domain,
)
superset_ses_verification_record = route53.Record(
    "superset-ses-domain-identity-verification-dns-record",
    zone_id=mitol_zone_id,
    name=superset_ses_domain_identity.id.apply("_amazonses.{}".format),
    type="TXT",
    ttl=FIVE_MINUTES,
    records=[superset_ses_domain_identity.verification_token],
)
superset_ses_domain_identity_verification = ses.DomainIdentityVerification(
    "superset-ses-domain-identity-verification-resource",
    domain=superset_ses_domain_identity.id,
    opts=ResourceOptions(depends_on=[superset_ses_verification_record]),
)
superset_mail_from_domain = ses.MailFrom(
    "superset-ses-mail-from-domain",
    domain=superset_ses_domain_identity_verification.domain,
    mail_from_domain=superset_ses_domain_identity_verification.domain.apply(
        "bounce.{}".format
    ),
)
superset_mail_from_address = ses.EmailIdentity(
    "superset-ses-mail-from-identity",
    email=superset_config.require("sender_email_address"),
)
# Example Route53 MX record
superset_ses_domain_mail_from_mx = route53.Record(
    f"superset-ses-mail-from-mx-record-for-{superset_env}",
    zone_id=mitol_zone_id,
    name=superset_mail_from_domain.mail_from_domain,
    type="MX",
    ttl=FIVE_MINUTES,
    records=["10 feedback-smtp.us-east-1.amazonses.com"],
)
ses_domain_mail_from_txt = route53.Record(
    "superset-ses-domain-mail-from-text-record",
    zone_id=mitol_zone_id,
    name=superset_mail_from_domain.mail_from_domain,
    type="TXT",
    ttl=FIVE_MINUTES,
    records=["v=spf1 include:amazonses.com -all"],
)
superset_ses_domain_dkim = ses.DomainDkim(
    "superset-ses-domain-dkim", domain=superset_ses_domain_identity.domain
)
for loop_counter in range(3):
    route53.Record(
        f"superset-ses-domain-dkim-record-{loop_counter}",
        zone_id=mitol_zone_id,
        name=superset_ses_domain_dkim.dkim_tokens[loop_counter].apply(
            lambda dkim_name: f"{dkim_name}._domainkey.{superset_mail_domain}"
        ),
        type="CNAME",
        ttl=FIVE_MINUTES,
        records=[
            superset_ses_domain_dkim.dkim_tokens[loop_counter].apply(
                "{}.dkim.amazonses.com".format
            )
        ],
    )
superset_ses_configuration_set = ses.ConfigurationSet(
    "superset-ses-configuration-set",
    reputation_metrics_enabled=True,
    sending_enabled=True,
    name=f"superset-{superset_env}",
)
superset_ses_event_destintations = ses.EventDestination(
    "superset-ses-event-destination-routing",
    configuration_set_name=superset_ses_configuration_set.name,
    enabled=True,
    matching_types=[
        "send",
        "reject",
        "bounce",
        "complaint",
        "delivery",
        "open",
        "click",
        "renderingFailure",
    ],
    cloudwatch_destinations=[
        ses.EventDestinationCloudwatchDestinationArgs(
            default_value="default",
            dimension_name=f"superset-{superset_env}",
            value_source="emailHeader",
        )
    ],
)

# Create RDS Postgres instance and connect with Vault
k8s_pod_subnet_cidrs = data_vpc["k8s_pod_subnet_cidrs"]

superset_db_security_group = ec2.SecurityGroup(
    "superset-rds-security-group",
    name_prefix=f"superset-rds-{superset_env}-",
    description="Grant access to RDS from Superset",
    ingress=[
        # Allow from k8s pod subnets
        ec2.SecurityGroupIngressArgs(
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            protocol="tcp",
            cidr_blocks=k8s_pod_subnet_cidrs,
            description="Grant access to RDS from EKS pods",
        ),
        # Allow Vault as well
        ec2.SecurityGroupIngressArgs(
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            protocol="tcp",
            security_groups=[
                vault_infra_stack.require_output("vault_server")["security_group"]
            ],
            description="Grant access to RDS from Vault",
        ),
    ],
    tags=aws_config.merged_tags({"Name": f"superset-rds-{superset_env}"}),
    vpc_id=data_vpc["id"],
)
rds_defaults = defaults(stack_info)["rds"]
rds_defaults["enhanced_monitoring_interval"] = 0
rds_defaults["performance_insights_enabled"] = False
rds_defaults["use_blue_green"] = False
rds_defaults["read_replica"] = None
superset_db_config = OLPostgresDBConfig(
    instance_name=f"ol-superset-db-{stack_info.env_suffix}",
    password=superset_config.require("db_password"),
    subnet_group_name=data_vpc["rds_subnet"],
    security_groups=[superset_db_security_group],
    tags=aws_config.tags,
    db_name="superset",
    **rds_defaults,
)
superset_db = OLAmazonDB(superset_db_config)

superset_vault_db_config = OLVaultPostgresDatabaseConfig(
    db_name=superset_db_config.db_name,
    mount_point=f"{superset_db_config.engine}-superset",
    db_admin_username=superset_db_config.username,
    db_admin_password=superset_config.require("db_password"),
    db_host=superset_db.db_instance.address,
)
superset_db_vault_backend = OLVaultDatabaseBackend(superset_vault_db_config)


# Create an Elasticache cluster for Redis caching and Celery broker
redis_config = Config("redis")
redis_cluster_security_group = ec2.SecurityGroup(
    f"superset-redis-cluster-{superset_env}",
    name_prefix=f"superset-redis-{superset_env}-",
    description="Grant access to Redis from Open edX",
    ingress=[
        # Allow from EKS pods
        ec2.SecurityGroupIngressArgs(
            from_port=DEFAULT_REDIS_PORT,
            to_port=DEFAULT_REDIS_PORT,
            protocol="tcp",
            cidr_blocks=k8s_pod_subnet_cidrs,
            description=(
                "Allow access from EKS pods to Redis for caching and queueing"
            ),
        ),
        # Allow from celery monitoring pods in Operations VPC
        ec2.SecurityGroupIngressArgs(
            from_port=DEFAULT_REDIS_PORT,
            to_port=DEFAULT_REDIS_PORT,
            protocol="tcp",
            cidr_blocks=operations_vpc["k8s_pod_subnet_cidrs"],
            description=(
                "Allow access from Operations VPC celery monitoring pods to Redis"
            ),
        ),
    ],
    tags=aws_config.merged_tags({"Name": f"superset-redis-{superset_env}"}),
    vpc_id=data_vpc["id"],
)

redis_defaults = defaults(stack_info)["redis"]
redis_instance_type = (
    redis_config.get("instance_type") or redis_defaults["instance_type"]
)
redis_auth_token = superset_secrets["redis"]["token"]
redis_cache_config = OLAmazonRedisConfig(
    encrypt_transit=True,
    auth_token=redis_auth_token,
    cluster_mode_enabled=False,
    encrypted=True,
    engine_version="7.2",
    engine="valkey",
    instance_type=redis_instance_type,
    monitoring_profile_name=redis_defaults["monitoring_profile_name"],
    num_instances=3,
    shard_count=1,
    auto_upgrade=True,
    cluster_description="Redis cluster for edX platform tasks and caching",
    cluster_name=f"superset-redis-{superset_env}",
    security_groups=[redis_cluster_security_group.id],
    subnet_group=data_vpc[
        "elasticache_subnet"
    ],  # the name of the subnet group created in the OLVPC component resource
    tags=aws_config.tags,
)
superset_redis_cache = OLAmazonCache(redis_cache_config)

########################################
# Vault Secrets synced into Kubernetes  #
########################################

# K8s/Vault resources (service account + VaultAuth/Connection)
vault_k8s_resources = superset_app.vault_k8s_resources

# Every Superset process reads the secrets below through envFrom, so a pod keeps
# the value it started with until it restarts. The names are the Deployments the
# Helm chart creates for release "superset".
env_secret_restart_targets = [
    OLVaultRestartTarget(kind="Deployment", name=name)
    for name in (
        "superset",
        "superset-worker",
        "superset-celerybeat",
        "superset-mcp",
    )
]

# DB dynamic creds secret for Superset
db_creds_secret_name = "superset-db-creds"  # pragma: allowlist secret  # noqa: S105
db_creds_secret = Output.all(
    address=superset_db.db_instance.address,
    port=superset_db.db_instance.port,
    db_name=superset_db.db_instance.db_name,
).apply(
    lambda db: OLVaultK8SSecret(
        f"superset-db-creds-{stack_info.env_suffix}",
        OLVaultK8SDynamicSecretConfig(
            name="superset-db-creds",
            namespace=superset_namespace,
            labels=k8s_global_labels,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=db_creds_secret_name,
            mount=superset_db_vault_backend.db_mount.path,
            path="creds/app",
            exclude_raw=True,
            templates={
                "DB_USER": "{{ .Secrets.username }}",
                "DB_PASS": "{{ .Secrets.password }}",
                "DB_NAME": f"{db['db_name']}",
            },
            restart_targets=env_secret_restart_targets,
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=vault_k8s_resources,
        ),
    )
)

# Redis password from KV -> Kubernetes Secret
redis_secret_name = "superset-redis-secret"  # pragma: allowlist secret  # noqa: S105
redis_password_secret = OLVaultK8SSecret(
    f"superset-redis-password-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        name="superset-redis-token",
        namespace=superset_namespace,
        labels=k8s_global_labels,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name=redis_secret_name,
        dest_secret_type="Opaque",  # pragma: allowlist secret  # noqa: S106
        mount=superset_vault_kv_path,
        mount_type="kv-v2",
        path="redis",
        templates={
            "REDIS_PASSWORD": '{{ get .Secrets "token" }}',
        },
        refresh_after="1h",
        restart_targets=env_secret_restart_targets,
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(delete_before_replace=True, depends_on=vault_k8s_resources),
)

# App configuration (SECRET_KEY, optional Slack token) from Vault KV
app_config_secret_name = "superset-app-secret"  # pragma: allowlist secret # noqa: S105
# The DB and Redis host/port combos need to be in this secret so that the init
# containers running Dockerize have the values in their environment at startup.
app_config_secret = Output.all(
    db_host=superset_db.db_instance.address,
    db_port=superset_db.db_instance.port,
    redis_host=superset_redis_cache.address,
).apply(
    lambda kwargs: OLVaultK8SSecret(
        f"superset-app-config-{stack_info.env_suffix}",
        resource_config=OLVaultK8SStaticSecretConfig(
            name="superset-app-config",
            namespace=superset_namespace,
            labels=k8s_global_labels,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=app_config_secret_name,
            dest_secret_type="Opaque",  # pragma: allowlist secret  # noqa: S106
            mount=superset_vault_kv_path,
            mount_type="kv-v2",
            path="app-config",
            templates={
                "SECRET_KEY": '{{ get .Secrets "secret_key" }}',
                **(
                    {
                        "PREVIOUS_SECRET_KEY": (
                            '{{ get .Secrets "previous_secret_key" }}'
                        )
                    }
                    if rekey_in_progress
                    else {}
                ),
                # Optional Slack token for Alerts & Reports
                "SLACK_API_TOKEN": '{{ get .Secrets "slack_token" | default "" }}',
                "DB_PORT": str(kwargs["db_port"]),
                "DB_HOST": kwargs["db_host"],
                "REDIS_HOST": kwargs["redis_host"],
                "REDIS_PORT": str(DEFAULT_REDIS_PORT),
            },
            refresh_after="1h",
            restart_targets=env_secret_restart_targets,
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            # A sync that runs before the Vault write waits an hour for the next.
            depends_on=[vault_k8s_resources, superset_vault_secrets["app-config"]],
        ),
    )
)

# OIDC (Keycloak) config from operations KV -> Kubernetes Secret env
oidc_secret_name = "superset-oidc-secret"  # pragma: allowlist secret  # noqa: S105
oidc_secret = OLVaultK8SSecret(
    f"superset-oidc-config-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        name="superset-oidc-config",
        namespace=superset_namespace,
        labels=k8s_global_labels,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name=oidc_secret_name,
        dest_secret_type="Opaque",  # pragma: allowlist secret  # noqa: S106
        mount="secret-operations",
        mount_type="kv-v1",
        path="sso/superset",
        templates={
            "OIDC_URL": '{{ get .Secrets "url" }}',
            "OIDC_CLIENT_ID": '{{ get .Secrets "client_id" }}',
            "OIDC_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
        },
        refresh_after="1h",
        restart_targets=env_secret_restart_targets,
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(delete_before_replace=True, depends_on=vault_k8s_resources),
)

# StarRocks dynamic credentials from Vault -> Kubernetes Secret env.
# Provides rotating read-only credentials for the StarRocks connection.
# StarRocks only has QA and Production substructure stacks; skip on CI.
starrocks_creds_secret_name: str | None = None
if stack_info.name != "CI":
    starrocks_creds_secret_name = "superset-starrocks-creds"  # pragma: allowlist secret  # noqa: S105
    starrocks_creds_secret = OLVaultK8SSecret(
        f"superset-starrocks-creds-{stack_info.env_suffix}",
        resource_config=OLVaultK8SDynamicSecretConfig(
            name=starrocks_creds_secret_name,
            namespace=superset_namespace,
            labels=k8s_global_labels,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=starrocks_creds_secret_name,
            mount=starrocks_vault_mount_path,
            path="creds/readonly",
            exclude_raw=True,
            templates={
                "STARROCKS_USER": "{{ .Secrets.username }}",
                "STARROCKS_PASS": "{{ .Secrets.password }}",
            },
            restart_targets=env_secret_restart_targets,
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True, depends_on=vault_k8s_resources
        ),
    )

########################################
# Superset Helm chart on Kubernetes    #
########################################

# Mount the OL Data Platform logo as a ConfigMap so it is always present in
# the running pods, independent of image build caching.
_LOGO_SVG = (Path(__file__).parent / "ol-data-platform-logo.svg").read_text(
    encoding="utf-8"
)
_LOGO_FILENAME = "ol-data-platform-logo.svg"
_LOGO_CONFIGMAP_NAME = "superset-logo"
_LOGO_MOUNT_PATH = f"/app/superset/static/assets/images/{_LOGO_FILENAME}"

# "mcp" is the container port name the chart assigns to supersetMcp.service.port.
# `httpGet: None` is load-bearing: Helm deep-merges these over the chart's
# defaults rather than replacing them, so without an explicit null the chart's
# default httpGet block survives alongside tcpSocket and the API server rejects
# the pod for declaring two probe handlers.
_MCP_TCP_PROBE = {
    "httpGet": None,
    "tcpSocket": {"port": "mcp"},
    "initialDelaySeconds": 15,
    "timeoutSeconds": 3,
    "periodSeconds": 15,
    "failureThreshold": 3,
    "successThreshold": 1,
}

logo_configmap = kubernetes.core.v1.ConfigMap(
    "superset-logo-configmap",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=_LOGO_CONFIGMAP_NAME,
        namespace=superset_namespace,
        labels=k8s_global_labels,
    ),
    data={_LOGO_FILENAME: _LOGO_SVG},
)

superset_chart = kubernetes.helm.v3.Release(
    "superset-helm-release",
    kubernetes.helm.v3.ReleaseArgs(
        name="superset",
        chart="superset",
        version=SUPERSET_CHART_VERSION,
        namespace=superset_namespace,
        cleanup_on_fail=True,
        max_history=10,
        # Helm skips the init job if the rollout outlasts this. During a SECRET_KEY
        # rotation that leaves the stored credentials unreadable.
        timeout=2 * FIVE_MINUTES,
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://apache.github.io/superset",
        ),
        values={
            "fullnameOverride": SUPERSET_SERVICE_NAME,
            "image": {
                # Use our custom image that bundles config and deps
                "repository": ecr_image_uri("mitodl/superset"),
                "tag": SUPERSET_TAG,
            },
            # Bring your own Postgres/Redis
            "postgresql": {"enabled": False},
            "redis": {"enabled": False},
            # Do not let the chart create its own env secret; use Vault-synced ones
            "secretEnv": {"create": False},
            "service": {"port": SUPERSET_SERVICE_PORT},
            "extraEnv": {
                "REDIS_PROTO": "rediss",
                # Public URL for MCP-generated links (chart previews, etc.)
                "SUPERSET_MCP_PUBLIC_URL": f"https://{superset_domain}",
                # Report workers fetch from SUPERSET_INTERNAL_URL and link to
                # SUPERSET_PUBLIC_URL in emails (superset_config.py).
                "SUPERSET_INTERNAL_URL": (
                    f"http://{SUPERSET_SERVICE_NAME}:{SUPERSET_SERVICE_PORT}/"
                ),
                "SUPERSET_PUBLIC_URL": f"https://{superset_domain}/",
            },
            "configOverrides": {
                "config": Path(__file__)
                .parent.joinpath("superset_config.py")
                .read_text(encoding="utf-8")
            },
            # Mount the governance roles JSON via extraConfigs (mounted at
            # /app/configs by the Helm chart) so the init command can import
            # them via `flask fab import-roles`.
            # RLS policies are managed independently via `ol-superset apply-rls`
            # (the ol-superset CLI in ol-data-platform).
            "extraConfigs": {
                "ol_governance_roles.json": (
                    _POLICY_DIR / "ol_governance_roles.json"
                ).read_text(encoding="utf-8"),
                **(
                    {
                        "reencrypt_secrets.py": (
                            Path(__file__).parent / "reencrypt_secrets.py"
                        ).read_text(encoding="utf-8")
                    }
                    if rekey_in_progress
                    else {}
                ),
            },
            # Override init command to load governance roles after superset init.
            # `flask fab import-roles` is idempotent: it creates missing roles and
            # updates existing ones without touching Admin/Alpha/Gamma/Public.
            # `set -e` ensures any failure aborts the whole init sequence.
            # Note: extraConfigs are mounted at /app/configs (not /app/pythonpath).
            "init": {
                "command": [
                    "/bin/sh",
                    "-c",
                    "set -e; "
                    ". /app/pythonpath/superset_bootstrap.sh; "
                    "superset db upgrade; "
                    f"{reencrypt_command if rekey_in_progress else ''}"
                    "superset init; "
                    "flask fab import-roles"
                    " --path /app/configs/ol_governance_roles.json",
                ]
            },
            "envFromSecret": app_config_secret_name,
            "envFromSecrets": [
                secret_name
                for secret_name in [
                    redis_secret_name,
                    db_creds_secret_name,
                    oidc_secret_name,
                    starrocks_creds_secret_name,
                ]
                if secret_name is not None
            ],
            # Connections (non-secret parts). `database`/`cache` supersede the
            # chart's deprecated `supersetNode.connections.*` keys as of 0.20.0.
            "database": {
                "host": superset_db.db_instance.address,
                "port": str(DEFAULT_POSTGRES_PORT),
                "name": superset_db_config.db_name,
            },
            "cache": {
                "host": superset_redis_cache.address,
                "port": str(DEFAULT_REDIS_PORT),
            },
            "supersetNode": {
                "podLabels": workload_labels(Component.webapp),
                "deploymentLabels": workload_labels(Component.webapp),
                "replicas": {"enabled": False},
                # CPU is the only HPA metric. A gunicorn web pod's memory is a
                # resident baseline that does not fall when replicas are added,
                # so a memory Utilization target above that baseline can never
                # be satisfied and the HPA ratchets to maxReplicas (production
                # sat at 48 idle pods on a 768Mi request for a year).
                "autoscaling": {
                    "enabled": True,
                    "minReplicas": 2,
                    "maxReplicas": 8,
                    "targetCPUUtilizationPercentage": "60",
                },
                # The single gunicorn worker never returns heap: its working
                # set steps up on heavy dashboard/SQL Lab requests and only
                # grows, so recycle it before it reaches the limit. run-server.sh
                # in the pinned 6.1.0 image maps these to gunicorn's
                # --max-requests / --max-requests-jitter. Scoped to supersetNode
                # so only the web Deployment recycles, not celery.
                # Probes alone are 480 req/pod/hour (11.5k/day, measured), plus
                # 330-2200 real req/hour, so a pod recycles a little under daily
                # at idle and about twice daily under load.
                "env": {
                    "WORKER_MAX_REQUESTS": "10000",
                    "WORKER_MAX_REQUESTS_JITTER": "2000",
                },
                # Sized to the un-recycled peak on purpose: 24h-old pods reached
                # 1412MiB and 1885MiB working set on 2026-09-22, so the request
                # stays until a week of post-recycling data says what the bounded
                # peak actually is.
                "resources": {
                    "limits": {"cpu": "2000m", "memory": "3Gi"},
                    "requests": {"cpu": "500m", "memory": "1536Mi"},
                },
                "podDisruptionBudget": {"enabled": True, "minAvailable": 1},
            },
            "supersetWorker": {
                "podLabels": workload_labels(Component.celery),
                "deploymentLabels": workload_labels(Component.celery),
                "replicas": {"enabled": True, "replicaCount": 1},
                # The chart's default command plus --without-gossip: gossip
                # leaks an orphan celeryev.<uuid> queue on the Redis broker
                # for every worker start (see the celery worker command in
                # components/services/k8s.py for the mechanism).
                "command": [
                    "/bin/sh",
                    "-c",
                    ". /app/pythonpath/superset_bootstrap.sh; exec celery"
                    " --app=superset.tasks.celery_app:app worker --without-gossip",
                ],
            },
            "supersetCeleryBeat": {
                "enabled": True,
                "podLabels": workload_labels(Component.beat),
            },
            # MCP server for AI clients (Claude Desktop, Claude Code, etc.) to
            # interact with dashboards, datasets, and SQL Lab. Shares the same
            # image, config (via configOverrides), envFromSecret(s), and
            # service account/IRSA as the rest of the chart. Exposed at /mcp
            # via the custom Gateway API HTTPRoute below.
            "supersetMcp": {
                "enabled": True,
                "replicaCount": 2,
                "podLabels": workload_labels(Component.api)
                | {"ol.mit.edu/process": "mcp"},
                "resources": {
                    "limits": {"cpu": "500m", "memory": "512Mi"},
                    "requests": {"cpu": "100m", "memory": "256Mi"},
                },
                # The chart defaults every MCP probe to `httpGet /health`, but
                # Superset 6.1.0 exposes health_check as an MCP *tool*, not an
                # HTTP route -- the FastMCP app only serves the streamable-HTTP
                # endpoint, so /health returns 404 and the pods never pass their
                # startup probe. Probe the socket instead; a plain GET to the
                # MCP endpoint is not a valid probe either, since it expects
                # JSON-RPC with an SSE Accept header.
                # Startup budget of 15s + 30*5s = 165s, comfortably inside the
                # 300s Helm wait that this Release is subject to.
                "startupProbe": _MCP_TCP_PROBE
                | {"periodSeconds": 5, "failureThreshold": 30},
                "readinessProbe": _MCP_TCP_PROBE,
                "livenessProbe": _MCP_TCP_PROBE,
            },
            "serviceAccount": {
                "create": True,
                "name": "superset",
                "annotations": irsa_service_account_annotations(
                    superset_app.irsa_role.arn
                ),
            },
            # Disable chart's ingress; we'll attach Gateway API below
            "ingress": {"enabled": False},
            # Mount OL logo into all Superset pods so that APP_ICON resolves
            # to the correct SVG without relying on the Docker image build.
            "extraVolumes": [
                {
                    "name": "ol-logo",
                    "configMap": {"name": _LOGO_CONFIGMAP_NAME},
                }
            ],
            "extraVolumeMounts": [
                {
                    "name": "ol-logo",
                    "mountPath": _LOGO_MOUNT_PATH,
                    "subPath": _LOGO_FILENAME,
                    "readOnly": True,
                }
            ],
        },
    ),
    # The init job reads the app config Secret, so it has to be current first.
    opts=ResourceOptions(depends_on=[logo_configmap, app_config_secret]),
)

celery_keda_scaling = kubernetes.apiextensions.CustomResource(
    "superset-celery-worker-scaledobject",
    api_version="keda.sh/v1alpha1",
    kind="ScaledObject",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="superset-celery",
        namespace=superset_namespace,
        labels=k8s_global_labels
        | {"ol.mit.edu/process": "celery-worker", "ol.mit.edu/worker-name": "default"},
    ),
    spec=Output.all(
        address=superset_redis_cache.cache_cluster.primary_endpoint_address,
        token=superset_redis_cache.cache_cluster.auth_token,
    ).apply(
        lambda cache: {
            "scaleTargetRef": {
                "kind": "Deployment",
                "name": f"{SUPERSET_SERVICE_NAME}-worker",
            },
            "pollingInterval": 3,
            "cooldownPeriod": 10,
            "maxReplicaCount": 10,
            "minReplicaCount": 1,
            "triggers": [
                {
                    "type": "redis",
                    "metadata": {
                        "address": f"{cache['address']}:{DEFAULT_REDIS_PORT}",
                        "username": "default",
                        "databaseIndex": "0",
                        "password": cache["token"],
                        "listName": "celery",
                        "listLength": "5",
                        "enableTLS": "true",
                    },
                },
            ],
        }
    ),
    opts=ResourceOptions(delete_before_replace=True),
)

########################################
# Gateway API routing + TLS certificate #
########################################

gateway_config = OLEKSGatewayConfig(
    cert_issuer="letsencrypt-production",
    cert_issuer_class="cluster-issuer",
    gateway_name="superset",
    namespace=superset_namespace,
    listeners=[
        OLEKSGatewayListenerConfig(
            name="https-web",
            hostname=superset_domain,
            port=8443,
            tls_mode="Terminate",
            certificate_secret_name="superset-tls",  # pragma: allowlist secret  # noqa: S106
            certificate_secret_namespace=superset_namespace,
        ),
    ],
    routes=[
        # Each OLEKSGatewayRouteConfig becomes a separate HTTPRoute resource;
        # list order does not affect matching.  Gateway API selects the most
        # specific matching route by prefix length, so /mcp always wins over /.
        OLEKSGatewayRouteConfig(
            backend_service_name=f"{SUPERSET_SERVICE_NAME}-mcp",
            backend_service_namespace=superset_namespace,
            backend_service_port=5008,
            name="superset-mcp-https",
            listener_name="https-web",
            hostnames=[superset_domain],
            port=8443,
            matches=[{"path": {"type": "PathPrefix", "value": "/mcp"}}],
        ),
        OLEKSGatewayRouteConfig(
            backend_service_name=SUPERSET_SERVICE_NAME,
            backend_service_namespace=superset_namespace,
            backend_service_port=SUPERSET_SERVICE_PORT,
            name="superset-https-root",
            listener_name="https-web",
            hostnames=[superset_domain],
            port=8443,
            matches=[{"path": {"type": "PathPrefix", "value": "/"}}],
        ),
    ],
)

_gateway = OLEKSGateway(
    "superset-gateway",
    gateway_config=gateway_config,
    opts=ResourceOptions(parent=superset_chart, depends_on=[superset_chart]),
)
# DNS is managed at the Gateway/ingress layer via cert-manager/external-dns

# VPA objects for Superset workloads.
# No webapp VPA yet: the HPA owns the cpu axis, and a memory-only VPA is only
# safe once WORKER_MAX_REQUESTS has been observed to bound the worker's growth.
# Until then it would chase that growth up to maxAllowed.
# Worker uses KEDA (Redis queue depth) so CPU+memory VPA is safe there.
make_vpa(
    name="superset-worker-vpa",
    namespace=superset_namespace,
    target_kind="Deployment",
    target_name=f"{SUPERSET_SERVICE_NAME}-worker",
    controlled_resources=["cpu", "memory"],
    container_name="superset",
    min_allowed={"cpu": "25m", "memory": "128Mi"},
    max_allowed={"cpu": "2000m", "memory": "4Gi"},
    opts=ResourceOptions(depends_on=[superset_chart]),
)

export(
    "superset",
    {
        "deployment": SUPERSET_SERVICE_NAME,
        "redis": superset_redis_cache.address,
        # The provider output, not the raw redis_auth_token string. pulumi_aws
        # wraps ReplicationGroup.auth_token in Output.secret(), so this is masked
        # in the Outputs: block and encrypted in state. Exporting the plain str
        # printed the live token in every CI, QA and Production build.
        "redis_token": superset_redis_cache.cache_cluster.auth_token,
        "db_host": superset_db.db_instance.address,
        "db_resource_id": superset_db.db_instance.resource_id,
        "url": Output.from_input(superset_domain).apply(lambda d: f"https://{d}"),
    },
)
