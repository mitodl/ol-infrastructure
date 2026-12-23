import base64
import hashlib
import json
from pathlib import Path
from string import Template
from typing import Any

import pulumi_kubernetes as kubernetes
import pulumi_tls as tls
import pulumi_vault as vault
from pulumi import Config, Output, ResourceOptions, export
from pulumi_aws import ec2, get_caller_identity, iam

from bridge.lib.magic_numbers import (
    AWS_RDS_DEFAULT_DATABASE_CAPACITY,
    DEFAULT_HTTPS_PORT,
    DEFAULT_POSTGRES_PORT,
    OPEN_METADATA_MAX_ACTIVE_SESSIONS_PER_USER,
    OPEN_METADATA_SESSION_EXPIRY_SECONDS,
    SECONDS_IN_ONE_DAY,
)
from bridge.lib.versions import OPEN_METADATA_VERSION
from bridge.secrets import sops as _bridge_sops
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.applications.open_metadata.access_allowlist import checked_cidrs
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.eks import (
    OLEKSGateway,
    OLEKSGatewayConfig,
    OLEKSGatewayListenerConfig,
    OLEKSGatewayRouteConfig,
    OLEKSTrustRole,
    OLEKSTrustRoleConfig,
    cluster_network_perimeter_policy_document,
)
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.components.services.traefik import OLTraefikMiddleware
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SDynamicSecretConfig,
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
    OLVaultPostgresDatabaseConfig,
)
from ol_infrastructure.lib import k8s_egress
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    cached_image_uri,
    check_cluster_namespace,
    irsa_service_account_annotations,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import (
    BEDROCK_PARLIAMENT_CONFIG,
    IAM_POLICY_VERSION,
    bedrock_invoke_statements,
    cross_environment_glue_denial,
    data_lake_glue_resources,
    lint_iam_policy,
)
from ol_infrastructure.lib.aws.rds_helper import DBInstanceTypes
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Application,
    AWSBase,
    BusinessUnit,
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
from ol_infrastructure.substructure.keycloak.openmetadata_provisioner import (
    OPENMETADATA_PROVISIONER_USERNAME,
    OPENMETADATA_PROVISIONER_VAULT_MOUNT,
    OPENMETADATA_PROVISIONER_VAULT_NAME,
)

# Resolve the bridge secrets directory once at module level using the sops
# module's own __file__ — the same base path read_yaml_secrets uses internally.
_BRIDGE_SECRETS_DIR = Path(_bridge_sops.__file__).parent

setup_vault_provider()
stack_info = parse_stack()

open_metadata_config = Config("open_metadata")
dns_stack = make_stack_reference(projects.DNS, "default")
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
opensearch_stack = make_stack_reference(
    projects.OPENSEARCH, f"open_metadata.{stack_info.name}"
)
cluster_stack = make_stack_reference(projects.EKS, f"data.{stack_info.name}")

opensearch_cluster = opensearch_stack.require_output("cluster")
apps_vpc = network_stack.require_output("applications_vpc")
data_vpc = network_stack.require_output("data_vpc")
k8s_pod_subnet_cidrs = data_vpc["k8s_pod_subnet_cidrs"]
open_metadata_environment = f"operations-{stack_info.env_suffix}"
aws_config = AWSBase(
    tags={"OU": "operations", "Environment": open_metadata_environment},
)

vault_config = Config("vault")

setup_vault_provider(stack_info)

k8s_labels = K8sAppLabels(
    application=Application.open_metadata,
    product=Product.data,
    service=Services.open_metadata,
    ou=BusinessUnit.data,
    source_repository="https://github.com/open-metadata/OpenMetadata",
    stack=stack_info,
)
k8s_global_labels = k8s_labels.model_dump()

setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

aws_account = get_caller_identity()

open_metadata_namespace = "open-metadata"
open_metadata_service_account_name = "openmetadata"
# Users' roles come from the `roles` claim that the ol-open_metadata-client
# Keycloak client sends (substructure/keycloak ol_data_platform.py
# OPEN_METADATA_ROLE_BY_REALM_ROLE). The claim never carries `Admin`. Admins
# come only from initialAdmins below, which also names the Keycloak service
# account that Pulumi manages bots with.
#
# OpenMetadata reads the claim only at login. The tokens it issues itself
# (session JWTs, personal access tokens) carry a snapshot of the user's roles,
# but 2.0.7 does not sync from them (JwtFilter.getUserRolesFromClaims) and
# authorizes with the roles stored on the user. The team-keycloak-sync CronOMJob
# in substructure/open_metadata resets those stored roles to the mapping every
# hour and clears isAdmin on anyone outside adminPrincipals, after which a
# user's tokens carry only what they now hold.
#
# To demote an admin: remove them from initialAdmins below. The om-auth-config
# init container writes the shortened list into the authorizerConfiguration row, and the
# team-keycloak-sync job then clears their isAdmin within the hour (or
# OpenMetadata does at their next login); revoke their personal access tokens by
# hand if they should lose those too.
open_metadata_use_roles_from_provider = True
# CI's authenticationConfiguration row was seeded while this was still "public",
# and public means the implicit flow, which ol-open_metadata-client no longer
# allows. om-auth-config reconciles the row to this value.
open_metadata_client_type = "confidential"
# The label on the login page's sign-in button. 2.1's login page refuses a
# Custom OIDC configuration without one, and our stored rows were seeded empty,
# so om-auth-config writes it into the row as well.
open_metadata_provider_name = "MIT Open Learning"
# The chart renders this into AUTHORIZER_ADMIN_PRINCIPALS in a Secret the server
# reads through envFrom, with no checksum on the pods. It is also in the
# om-auth-config init container's environment, which rolls the server when this
# changes: the server only creates the admins at startup.
open_metadata_initial_admins = [
    "tmacey",
    "mas48",
    "cpatti",
    "quazi",
    OPENMETADATA_PROVISIONER_USERNAME,
]
# Anonymous OAuth client registration at /mcp/register. While this is off, an MCP
# client that has not registered yet (e.g. mcp-remote on its first connection)
# needs a personal access token: 2.1.2 has no other way to issue a client ID.
open_metadata_mcp_dynamic_client_registration = False
# Used both for the chart's own ingestion pods and for om-auth-config,
# which borrows it for psycopg2 rather than carrying a second image.
om_ingestion_image = (
    f"docker.getcollate.io/openmetadata/ingestion-base:{OPEN_METADATA_VERSION}"
)
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(open_metadata_namespace, ns)
)

open_metadata_database_security_group = ec2.SecurityGroup(
    f"open-metadata-database-security-group-{stack_info.env_suffix}",
    name=f"open-metadata-database-security-group-{stack_info.env_suffix}",
    description="Access control for the open metadata database.",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                # add k8s ingress?
                vault_stack.require_output("vault_server")["security_group"],
            ],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Access to postgres from open metadata servers.",
        ),
        # TODO @Ardiea: switch to use pod-security-groups once implemented  # noqa: FIX002
        ec2.SecurityGroupIngressArgs(
            security_groups=[],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            cidr_blocks=k8s_pod_subnet_cidrs,
            description="Allow k8s cluster to talk to DB",
        ),
    ],
    vpc_id=apps_vpc["id"],
    tags=aws_config.tags,
)

rds_defaults = defaults(stack_info)["rds"]
rds_defaults["instance_size"] = (
    open_metadata_config.get("db_instance_size") or DBInstanceTypes.small.value
)
rds_defaults["enhanced_monitoring_interval"] = 0
rds_defaults["performance_insights_enabled"] = False
rds_defaults["use_blue_green"] = False
rds_defaults["read_replica"] = None
open_metadata_db_config = OLPostgresDBConfig(
    instance_name=f"open-metadata-db-{stack_info.env_suffix}",
    password=open_metadata_config.get("db_password"),
    subnet_group_name=apps_vpc["rds_subnet"],
    security_groups=[open_metadata_database_security_group],
    storage=open_metadata_config.get("db_capacity")
    or str(AWS_RDS_DEFAULT_DATABASE_CAPACITY),
    tags=aws_config.tags,
    db_name="open_metadata",
    **rds_defaults,
)
open_metadata_db = OLAmazonDB(open_metadata_db_config)

# Ref: https://docs.open-metadata.org/latest/deployment/kubernetes/eks
open_metadata_role_statements = postgres_role_statements.copy()
open_metadata_role_statements["app"]["create"].append(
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
open_metadata_role_statements["app"]["create"].append(
    Template(
        """
        DO
        $$do$$
        BEGIN
           IF EXISTS (
              SELECT FROM pg_catalog.pg_extension
              WHERE  extname = 'pg_trgm') THEN
                  RAISE NOTICE 'Extension "pg_trgm" already exists. Skipping.';
           ELSE
              BEGIN   -- nested block
                 CREATE EXTENSION pg_trgm;
              EXCEPTION
                 WHEN duplicate_object THEN
                    RAISE NOTICE 'Extension "pg_trgm" was just created by a concurrent transaction. Skipping.';
              END;
           END IF;
        END
        $$do$$;"""  # noqa: E501
    )
)

open_metadata_db_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=open_metadata_db_config.db_name,
    mount_point=f"{open_metadata_db_config.engine}-open-metadata",
    db_admin_username=open_metadata_db_config.username,
    db_admin_password=open_metadata_config.get("db_password"),
    db_host=open_metadata_db.db_instance.address,
    role_statements=open_metadata_role_statements,
)
open_metadata_db_vault_backend = OLVaultDatabaseBackend(
    open_metadata_db_vault_backend_config,
    opts=ResourceOptions(delete_before_replace=True, parent=open_metadata_db),
)

# Create a vault policy and associate it with an auth backend role
# on the vault k8s cluster auth endpoint
open_metadata_vault_policy = vault.Policy(
    "open-metadata-vault-policy",
    name="open-metadata",
    policy=Path(__file__).parent.joinpath("open_metadata_policy.hcl").read_text(),
)
open_metadata_vault_auth_backend_role = vault.kubernetes.AuthBackendRole(
    "open-metadata-vault-k8s-auth-backend-role",
    role_name="open-metadata",
    backend=cluster_stack.require_output("vault_auth_endpoint"),
    bound_service_account_names=["open-metadata-vault"],
    bound_service_account_namespaces=[open_metadata_namespace],
    token_policies=[open_metadata_vault_policy.name],
)

vault_k8s_resources_config = OLVaultK8SResourcesConfig(
    application_name="open-metadata",
    namespace=open_metadata_namespace,
    labels=k8s_global_labels,
    vault_address=vault_config.require("address"),
    vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
    vault_auth_role_name=open_metadata_vault_auth_backend_role.role_name,
)
vault_k8s_resources = OLVaultK8SResources(
    resource_config=vault_k8s_resources_config,
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[open_metadata_vault_auth_backend_role],
    ),
)

db_creds_secret_name = "pgsql-db-creds"  # noqa: S105  # pragma: allowlist secret
db_creds_secret_config = OLVaultK8SDynamicSecretConfig(
    name="openmetadata-db-creds",
    namespace=open_metadata_namespace,
    dest_secret_labels=k8s_global_labels,
    dest_secret_name=db_creds_secret_name,
    labels=k8s_global_labels,
    mount=open_metadata_db_vault_backend_config.mount_point,
    path="creds/app",
    restart_target_kind="Deployment",
    restart_target_name="openmetadata",
    templates={
        "DB_USER": '{{ get .Secrets "username" }}',
        "DB_USER_PASSWORD": '{{ get .Secrets "password" }}',
    },
    vaultauth=vault_k8s_resources.auth_name,
)
db_creds_secret = OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-db-creds-secret",
    db_creds_secret_config,
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)
oidc_config_secret_name = "oidc-config"  # noqa: S105  # pragma: allowlist secret
oidc_config_secret_config = OLVaultK8SStaticSecretConfig(
    name="openmetadata-oidc-config",
    namespace=open_metadata_namespace,
    dest_secret_labels=k8s_global_labels,
    dest_secret_name=oidc_config_secret_name,
    labels=k8s_global_labels,
    mount="secret-operations",
    mount_type="kv-v1",
    path="sso/open_metadata",
    restart_target_kind="Deployment",
    restart_target_name="openmetadata",
    templates={
        "AUTHENTICATION_PUBLIC_KEYS": '[http://openmetadata:8585/api/v1/system/config/jwks,{{ get .Secrets "url" }}/protocol/openid-connect/certs]',  # noqa: E501
        "AUTHENTICATION_AUTHORITY": '{{ get .Secrets "url" }}',
        "AUTHENTICATION_CLIENT_ID": '{{ get .Secrets "client_id" }}',
        "OIDC_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
        # Required for confidential OIDC (MCP OAuth SSO handler initialisation).
        # Keycloak discovery endpoint is <realm_url>/.well-known/openid-configuration.
        "OIDC_DISCOVERY_URI": '{{ get .Secrets "url" }}/.well-known/openid-configuration',  # noqa: E501
    },
    vaultauth=vault_k8s_resources.auth_name,
)
oidc_config_secret = OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-oidc-config-secret",
    oidc_config_secret_config,
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)

# The Helm chart's confidential OIDC helper expects a K8s secret named
# "oidc-secrets" with keys openmetadata-oidc-client-id and
# openmetadata-oidc-client-secret. Create it from the same Vault path.
oidc_helm_secret = OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-oidc-helm-secret",
    OLVaultK8SStaticSecretConfig(
        name="openmetadata-oidc-helm",
        namespace=open_metadata_namespace,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name="oidc-secrets",  # noqa: S106  # pragma: allowlist secret
        labels=k8s_global_labels,
        mount="secret-operations",
        mount_type="kv-v1",
        path="sso/open_metadata",
        restart_target_kind="Deployment",
        restart_target_name="openmetadata",
        templates={
            "openmetadata-oidc-client-id": '{{ get .Secrets "client_id" }}',
            "openmetadata-oidc-client-secret": '{{ get .Secrets "client_secret" }}',
        },
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)

# Connector credentials for OpenMetadata ingestion pipelines.
# Credentials are read from SOPS-encrypted bridge secrets, written to a
# dedicated Vault mount, and synced into K8s secrets via vault-secrets-operator.
open_metadata_connector_secrets_path = (
    _BRIDGE_SECRETS_DIR / f"open_metadata/secrets.{stack_info.env_suffix}.yaml"
)
open_metadata_connector_secrets: dict[str, Any] = {}
if open_metadata_connector_secrets_path.exists():
    _raw_secrets = read_yaml_secrets(open_metadata_connector_secrets_path)
    if not isinstance(_raw_secrets, dict):
        msg = (
            f"Failed to decrypt {open_metadata_connector_secrets_path}: "
            f"expected a dict but got {type(_raw_secrets).__name__}. "
            "Check that sops can decrypt the file and that AWS KMS is accessible."
        )
        raise TypeError(msg)
    open_metadata_connector_secrets = _raw_secrets

open_metadata_connector_vault_mount = vault.Mount(
    f"open-metadata-connector-vault-mount-{stack_info.env_suffix}",
    description="Static connector credentials for OpenMetadata ingestion pipelines",
    path="secret-openmetadata",
    type="kv",
    options={"version": "2"},
    opts=ResourceOptions(parent=vault_k8s_resources),
)

connector_secrets: list[OLVaultK8SSecret] = []
connector_secret_names: list[str] = []

if open_metadata_connector_secrets:
    open_metadata_connector_vault_secret = vault.generic.Secret(
        f"open-metadata-connector-vault-secret-{stack_info.env_suffix}",
        path="secret-openmetadata/connectors",
        data_json=Output.secret(json.dumps(open_metadata_connector_secrets)),
        opts=ResourceOptions(
            depends_on=[open_metadata_connector_vault_mount],
            parent=vault_k8s_resources,
        ),
    )

    # Each entry maps connector name → K8s env var → Vault template.
    # Uses nested index syntax because secrets are stored as a map-of-maps.
    # Only include connectors whose top-level key exists in the secrets file
    # so stacks without a given connector's credentials don't create a K8s
    # secret with unresolvable Vault template references.
    _all_connector_configs: dict[str, dict[str, str | Output[str]]] = {
        "trino": {
            "OM_TRINO_HOST_PORT": '{{ index .Secrets "trino" "host_port" }}',
            "OM_TRINO_USERNAME": '{{ index .Secrets "trino" "login_email" }}',
            "OM_TRINO_PASSWORD": '{{ index .Secrets "trino" "password" }}',
            "OM_TRINO_CATALOG": '{{ index .Secrets "trino" "catalog" }}',
        },
    }
    connector_configs = {
        name: templates
        for name, templates in _all_connector_configs.items()
        if name in open_metadata_connector_secrets
    }

    for connector_name, templates in connector_configs.items():
        secret_name = f"om-connector-{connector_name}"
        secret_config = OLVaultK8SStaticSecretConfig(
            name=f"openmetadata-connector-{connector_name}",
            namespace=open_metadata_namespace,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=secret_name,
            labels=k8s_global_labels,
            mount="secret-openmetadata",
            mount_type="kv-v2",
            path="connectors",
            restart_target_kind="Deployment",
            restart_target_name="openmetadata",
            templates=templates,
            vaultauth=vault_k8s_resources.auth_name,
        )
        connector_secret = OLVaultK8SSecret(
            f"open-metadata-{stack_info.name}-connector-{connector_name}-secret",
            secret_config,
            opts=ResourceOptions(
                delete_before_replace=True,
                parent=vault_k8s_resources,
                depends_on=[open_metadata_connector_vault_secret],
            ),
        )
        connector_secrets.append(connector_secret)
        connector_secret_names.append(secret_name)

# Superset ingestion authenticates as Superset's own Keycloak client, which the
# keycloak substructure stack writes to Vault in every environment. Reading it
# from there tracks secret rotation instead of copying it into the SOPS file.
# Only the superset CronOMJob reads it, so it stays out of the server's envFrom
# and has no restart target; each job pod picks up the current value at start.
superset_connector_secret = OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-connector-superset-secret",
    OLVaultK8SStaticSecretConfig(
        name="openmetadata-connector-superset",
        namespace=open_metadata_namespace,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name="om-connector-superset",  # noqa: S106  # pragma: allowlist secret
        labels=k8s_global_labels,
        mount="secret-operations",
        mount_type="kv-v1",
        path="sso/superset",
        templates={
            "OM_SUPERSET_OIDC_REALM_URL": '{{ get .Secrets "url" }}',
            "OM_SUPERSET_OIDC_CLIENT_ID": '{{ get .Secrets "client_id" }}',
            "OM_SUPERSET_OIDC_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
        },
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)
connector_secrets.append(superset_connector_secret)

# The keys the Dagster and Airbyte gateway routes accept from the CronOMJob of the
# same name. Only that job reads each, so like the Superset secret they stay out of the
# server's envFrom and have no restart target. The dagster and airbyte stacks give the
# same SOPS values to their consumers.
for connector_name, key_env_var in {
    "dagster": "DAGSTER_GATEWAY_KEY",
    "airbyte": "AIRBYTE_GATEWAY_KEY",
}.items():
    if connector_name not in open_metadata_connector_secrets:
        continue
    connector_secrets.append(
        OLVaultK8SSecret(
            f"open-metadata-{stack_info.name}-connector-{connector_name}-secret",
            OLVaultK8SStaticSecretConfig(
                name=f"openmetadata-connector-{connector_name}",
                namespace=open_metadata_namespace,
                dest_secret_labels=k8s_global_labels,
                dest_secret_name=f"om-connector-{connector_name}",
                labels=k8s_global_labels,
                mount="secret-openmetadata",
                mount_type="kv-v2",
                path="connectors",
                templates={
                    key_env_var: (
                        f'{{{{ index .Secrets "{connector_name}" "gateway_key" }}}}'
                    ),
                },
                vaultauth=vault_k8s_resources.auth_name,
            ),
            opts=ResourceOptions(
                delete_before_replace=True,
                parent=vault_k8s_resources,
                depends_on=[open_metadata_connector_vault_secret],
            ),
        )
    )

# Keycloak client and parent group for the team-keycloak-sync CronOMJob, which
# mirrors OpenMetadata team membership into Keycloak groups. Written to Vault by
# the keycloak substructure stack. Only that job reads it, so like the Superset
# secret it has no restart target.
OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-team-keycloak-sync-secret",
    OLVaultK8SStaticSecretConfig(
        name="openmetadata-team-keycloak-sync",
        namespace=open_metadata_namespace,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name="om-team-keycloak-sync",  # noqa: S106  # pragma: allowlist secret
        labels=k8s_global_labels,
        mount="secret-openmetadata",
        mount_type="kv-v2",
        path="keycloak-team-sync",
        templates={
            "KEYCLOAK_REALM_URL": '{{ get .Secrets "url" }}',
            "KEYCLOAK_ADMIN_URL": '{{ get .Secrets "admin_url" }}',
            "KEYCLOAK_CLIENT_ID": '{{ get .Secrets "client_id" }}',
            "KEYCLOAK_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
            "KEYCLOAK_PARENT_GROUP_ID": '{{ get .Secrets "parent_group_id" }}',
        },
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)

# The provisioner's Keycloak client, whose service account is in initialAdmins,
# for the role half of the same job: setting another user's roles or isAdmin is
# admin-only. The ingestion service account that runs
# the job can already read this namespace's secrets, the server's database
# credentials among them, so this grants it nothing it could not do already.
OLVaultK8SSecret(
    f"open-metadata-{stack_info.name}-provisioner-secret",
    OLVaultK8SStaticSecretConfig(
        name="openmetadata-provisioner",
        namespace=open_metadata_namespace,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name="om-provisioner",  # noqa: S106  # pragma: allowlist secret
        labels=k8s_global_labels,
        mount=OPENMETADATA_PROVISIONER_VAULT_MOUNT,
        mount_type="kv-v2",
        path=OPENMETADATA_PROVISIONER_VAULT_NAME,
        templates={
            "OM_ADMIN_CLIENT_ID": '{{ get .Secrets "client_id" }}',
            "OM_ADMIN_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
        },
        vaultauth=vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        parent=vault_k8s_resources,
    ),
)

# Read-only StarRocks credentials for the StarRocks ingestion job, issued by
# Vault's `database-starrocks` mount. The mount name is not environment
# qualified: QA and Production each run their own Vault server. The jobs that
# read it live in the substructure stack, which has no CI stack, so skip on CI.
#
# Like the Superset secret, only CronOMJob pods read this one, so it stays out
# of the server's envFrom and has no restart target. Vault rotates the lease on
# its own and each job pod reads the current value at start.
if stack_info.name != "CI":
    starrocks_connector_secret = OLVaultK8SSecret(
        f"open-metadata-{stack_info.name}-connector-starrocks-secret",
        OLVaultK8SDynamicSecretConfig(
            name="openmetadata-connector-starrocks",
            namespace=open_metadata_namespace,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name="om-connector-starrocks",  # noqa: S106  # pragma: allowlist secret
            labels=k8s_global_labels,
            mount="database-starrocks",
            path="creds/openmetadata",
            templates={
                "OM_STARROCKS_USERNAME": '{{ get .Secrets "username" }}',
                "OM_STARROCKS_PASSWORD": '{{ get .Secrets "password" }}',
            },
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            parent=vault_k8s_resources,
        ),
    )
    connector_secrets.append(starrocks_connector_secret)

# The system bots whose JWTs the substructure stack's CronOMJobs use. That
# stack reads each token from OpenMetadata and writes it to
# secret-openmetadata/<bot>; this syncs it into a K8s secret (``om-<bot>``)
# with the single key ``OM_BOT_JWT_TOKEN``, so every ingestion script reads the
# same env var. The substructure stack has no CI stack, so neither do these.
#
# Only the Jobs read them, so like the Superset secret they stay out of the
# server's envFrom and have no restart target. The server would otherwise fail
# to start in a new environment until the substructure stack, which needs the
# server running to read the tokens, had written them.
_OM_BOTS = ("ingestion-bot", "lineage-bot", "profiler-bot")

for _bot_name in _OM_BOTS if stack_info.name != "CI" else ():
    OLVaultK8SSecret(
        f"open-metadata-{stack_info.name}-{_bot_name}-secret",
        OLVaultK8SStaticSecretConfig(
            name=f"openmetadata-{_bot_name}",
            namespace=open_metadata_namespace,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=f"om-{_bot_name}",
            labels=k8s_global_labels,
            mount="secret-openmetadata",
            mount_type="kv-v2",
            path=_bot_name,
            templates={"OM_BOT_JWT_TOKEN": '{{ get .Secrets "token" }}'},
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            parent=vault_k8s_resources,
        ),
    )

# IRSA trust role granting the OpenMetadata server pod read access to AWS Glue and S3.
# Uses OLEKSTrustRole directly (rather than OLEKSAuthBinding) because Vault K8s
# auth is already managed above via OLVaultK8SResources; OLEKSAuthBinding would
# create a conflicting duplicate Vault auth backend role.
open_metadata_glue_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetTable",
                "glue:GetTables",
                "glue:GetPartition",
                "glue:GetPartitions",
            ],
            "Resource": data_lake_glue_resources(stack_info.env_suffix),
        },
        *cross_environment_glue_denial(stack_info.env_suffix),
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject",
                "s3:ListBucket",
            ],
            "Resource": [
                f"arn:aws:s3:::ol-data-lake-*-{stack_info.env_suffix}",
                f"arn:aws:s3:::ol-data-lake-*-{stack_info.env_suffix}/*",
            ],
        },
    ],
}

open_metadata_glue_iam_policy = iam.Policy(
    f"open-metadata-glue-read-policy-{stack_info.env_suffix}",
    name=f"open-metadata-glue-read-policy-{stack_info.env_suffix}",
    path=f"/ol-applications/open-metadata/open_metadata/{stack_info.env_suffix}/",
    description=(
        "Read-only access to AWS Glue catalog and S3 data lake"
        " for OpenMetadata ingestion pipelines"
    ),
    policy=lint_iam_policy(
        open_metadata_glue_policy_document,
        stringify=True,
        parliament_config={"RESOURCE_EFFECTIVELY_STAR": {}},
    ),
    tags=aws_config.tags,
)

# Grants the server pod access to invoke the Bedrock embedding model used for
# semantic search (see EMBEDDING_PROVIDER below). Through 2.0.x the DJL
# provider was unusable on the official OpenMetadata image: DJL downloads a
# glibc-linked PyTorch native runtime, but the image was Alpine/musl, so it
# failed every time with
# `UnsatisfiedLinkError: ... initial-exec TLS resolves to dynamic definition`
# (https://github.com/open-metadata/OpenMetadata/issues/29576). 2.1 moved the
# server to a glibc distroless Debian base; staying on Bedrock keeps the
# existing vector index, which Titan embeddings built.
open_metadata_bedrock_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": ["bedrock:InvokeModel"],
            "Resource": ["arn:aws:bedrock:*::foundation-model/amazon.titan-embed-*"],
        },
    ],
}

open_metadata_bedrock_iam_policy = iam.Policy(
    f"open-metadata-bedrock-embedding-policy-{stack_info.env_suffix}",
    name=f"open-metadata-bedrock-embedding-policy-{stack_info.env_suffix}",
    path=f"/ol-applications/open-metadata/open_metadata/{stack_info.env_suffix}/",
    description=(
        "Allows the OpenMetadata server to invoke the Bedrock Titan embedding"
        " model used for semantic/vector search"
    ),
    policy=lint_iam_policy(
        open_metadata_bedrock_policy_document,
        stringify=True,
        # Parliament's RESOURCE_MISMATCH check doesn't recognize the
        # foundation-model resource type for bedrock:InvokeModel.
        parliament_config={"RESOURCE_EFFECTIVELY_STAR": {}, "RESOURCE_MISMATCH": {}},
    ),
    tags=aws_config.tags,
)

# The platform LLM (LLM_* in extraEnvs below). In 2.1 its only enabled caller is
# Context Center memory extraction: on an article's create or body change (or
# its manual Extract), and on a document upload, the server sends that text to
# the model to derive memories, then sends each new memory with similar
# existing ones to judge duplicates. Nothing sends column metadata or sample
# data. OpenMetadata defaults to an eu. profile, which would send the text to
# EU regions, so the model is always set here.
# The server's AWS region (AWS_DEFAULT_REGION and AWS_REGION in extraEnvs).
OPEN_METADATA_AWS_REGION = "us-east-1"
OPEN_METADATA_LLM_PROFILE = "us.anthropic.claude-haiku-5-5"
# The model's reasoning counts toward this cap, so at OpenMetadata's default of
# 4096 it spent the whole budget reasoning on a 35 KB article and returned no
# text, and extraction failed. With room to finish, that article took 7,714
# tokens in 28s. The server also gives each call 60s (bedrock timeoutSeconds,
# which has no env var in 2.1), and this model produced ~280 tokens/s, so a
# larger cap would turn a truncated reply into a timeout unless the timeout is
# raised too (-Ddw.llmConfiguration.bedrock.timeoutSeconds in OPENMETADATA_OPTS).
OPEN_METADATA_LLM_MAX_OUTPUT_TOKENS = 16384
open_metadata_llm_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": bedrock_invoke_statements(
        aws_account.account_id, inference_profiles=[OPEN_METADATA_LLM_PROFILE]
    ),
}

open_metadata_llm_iam_policy = iam.Policy(
    f"open-metadata-bedrock-llm-policy-{stack_info.env_suffix}",
    name=f"open-metadata-bedrock-llm-policy-{stack_info.env_suffix}",
    path=f"/ol-applications/open-metadata/open_metadata/{stack_info.env_suffix}/",
    description=(
        "Allows the OpenMetadata server to call the Bedrock model behind its"
        " platform LLM through a US inference profile"
    ),
    policy=lint_iam_policy(
        open_metadata_llm_policy_document,
        stringify=True,
        parliament_config=BEDROCK_PARLIAMENT_CONFIG,
    ),
    tags=aws_config.tags,
)

# Backs 2.0's asset uploader (Context Center Documents and attachments). The
# server builds its S3 client from the AWS default credential chain whenever no
# custom endpoint is set, so the pod's IRSA role is what authenticates;
# ASSET_UPLOADER_S3_USE_IAM_ROLE only satisfies the config validator and
# ASSET_UPLOADER_S3_IAM_ROLE_ARN is never read. S3AssetService calls PutObject,
# GetObject and DeleteObject and nothing else. Context Center file downloads
# default to a 307 to a presigned URL, but the UI requests redirect=false and
# gets the bytes through the server, so no browser script reads the bucket and
# it needs no CORS. API clients that follow the redirect need only GetObject,
# from wherever they are, so the IRSA role's network perimeter leaves reads of
# this bucket's objects open.
open_metadata_assets_bucket_name = (
    f"ol-data-open-metadata-assets-{stack_info.env_suffix}"
)
open_metadata_assets_bucket = OLBucket(
    f"open-metadata-assets-bucket-{stack_info.env_suffix}",
    S3BucketConfig(
        bucket_name=open_metadata_assets_bucket_name,
        versioning_enabled=True,
        # A document deleted through the UI stays restorable by version id for
        # 30 days, then stops being billed.
        noncurrent_version_expiration_days=30,
        tags=aws_config.tags,
    ),
)

open_metadata_assets_iam_policy = iam.Policy(
    f"open-metadata-assets-policy-{stack_info.env_suffix}",
    name=f"open-metadata-assets-policy-{stack_info.env_suffix}",
    path=f"/ol-applications/open-metadata/open_metadata/{stack_info.env_suffix}/",
    description="Read/write on the OpenMetadata asset uploader bucket",
    policy=open_metadata_assets_bucket.bucket_v2.arn.apply(
        lambda bucket_arn: lint_iam_policy(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "s3:GetObject",
                            "s3:PutObject",
                            "s3:DeleteObject",
                        ],
                        "Resource": [f"{bucket_arn}/*"],
                    },
                ],
            },
            stringify=True,
        )
    ),
    tags=aws_config.tags,
)

open_metadata_irsa_role = OLEKSTrustRole(
    f"open-metadata-irsa-trust-role-{stack_info.env_suffix}",
    role_config=OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        description=(
            "Trust role for OpenMetadata service account"
            " to access AWS Glue and S3 data lake"
        ),
        policy_operator="StringEquals",
        role_name="open-metadata",
        service_account_name=open_metadata_service_account_name,
        service_account_namespace=open_metadata_namespace,
        network_perimeter_policy_document=cluster_network_perimeter_policy_document(
            cluster_stack,
            presigned_s3_object_arns=[
                f"arn:aws:s3:::{open_metadata_assets_bucket_name}/*"
            ],
        ),
        tags=aws_config.tags,
    ),
)

open_metadata_glue_policy_attachment = iam.RolePolicyAttachment(
    f"open-metadata-glue-policy-attachment-{stack_info.env_suffix}",
    policy_arn=open_metadata_glue_iam_policy.arn,
    role=open_metadata_irsa_role.role.name,
    opts=ResourceOptions(parent=open_metadata_irsa_role),
)

open_metadata_bedrock_policy_attachment = iam.RolePolicyAttachment(
    f"open-metadata-bedrock-policy-attachment-{stack_info.env_suffix}",
    policy_arn=open_metadata_bedrock_iam_policy.arn,
    role=open_metadata_irsa_role.role.name,
    opts=ResourceOptions(parent=open_metadata_irsa_role),
)

open_metadata_llm_policy_attachment = iam.RolePolicyAttachment(
    f"open-metadata-bedrock-llm-policy-attachment-{stack_info.env_suffix}",
    policy_arn=open_metadata_llm_iam_policy.arn,
    role=open_metadata_irsa_role.role.name,
    opts=ResourceOptions(parent=open_metadata_irsa_role),
)

open_metadata_assets_policy_attachment = iam.RolePolicyAttachment(
    f"open-metadata-assets-policy-attachment-{stack_info.env_suffix}",
    policy_arn=open_metadata_assets_iam_policy.arn,
    role=open_metadata_irsa_role.role.name,
    opts=ResourceOptions(parent=open_metadata_irsa_role),
)

# Reconcile the two 2.0 session settings, clientType, useRolesFromProvider,
# adminPrincipals and the MCP client registration switch into the database rows
# the server actually reads.  The AUTHENTICATION_* entries in extraEnvs below and
# the authorizer Helm values only bind on an install whose
# `authenticationConfiguration` / `authorizerConfiguration` row does not exist
# yet, because `SettingsCache.createDefaultConfiguration` seeds each row from the
# YAML only when it is absent and `SecurityConfigurationManager` reads them back
# from the database on every boot.  Our rows were written by 1.13.x.
#
# This runs as an init container of the server, after the chart's migration one,
# because the server snapshots these settings during startup and a new
# environment has no settings table until the migrations have run. The script is
# idempotent and does nothing when the rows already agree. It and its values are
# part of the pod template, so changing either rolls the pods.
om_auth_config_init_container = {
    "name": "om-auth-config",
    "image": om_ingestion_image,
    "command": [
        "python",
        "-c",
        (Path(__file__).parent / "scripts" / "om_auth_config.py").read_text(),
    ],
    "env": [
        {"name": "OM_DB_HOST", "value": open_metadata_db.db_instance.address},
        {"name": "OM_DB_PORT", "value": str(open_metadata_db_config.port)},
        {"name": "OM_DB_NAME", "value": open_metadata_db_config.db_name},
        {
            "name": "OM_SESSION_EXPIRY_SECONDS",
            "value": str(OPEN_METADATA_SESSION_EXPIRY_SECONDS),
        },
        {
            "name": "OM_MAX_ACTIVE_SESSIONS_PER_USER",
            "value": str(OPEN_METADATA_MAX_ACTIVE_SESSIONS_PER_USER),
        },
        {"name": "OM_CLIENT_TYPE", "value": open_metadata_client_type},
        {"name": "OM_PROVIDER_NAME", "value": open_metadata_provider_name},
        {
            "name": "OM_USE_ROLES_FROM_PROVIDER",
            "value": json.dumps(open_metadata_use_roles_from_provider),
        },
        {
            "name": "OM_ADMIN_PRINCIPALS",
            "value": json.dumps(open_metadata_initial_admins),
        },
        {
            "name": "OM_MCP_DYNAMIC_CLIENT_REGISTRATION_ENABLED",
            "value": json.dumps(open_metadata_mcp_dynamic_client_registration),
        },
    ],
    "envFrom": [{"secretRef": {"name": db_creds_secret_name}}],
    "resources": {
        "requests": {"cpu": "100m", "memory": "128Mi"},
        "limits": {"cpu": "500m", "memory": "256Mi"},
    },
    "securityContext": {
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "runAsNonRoot": True,
    },
}

# The server records who logged in, and who created, changed or deleted an entity, in
# its database and in logs/audit.log. conf/openmetadata.yaml keeps those lines out of
# the console, so this sidecar prints the file for Loki. 2.1.2 records nothing for a
# generated bot token or an automation workflow. For those, the request log shows the
# call and the address, but not the user.
_om_logs_volume_name = "openmetadata-logs"
_om_logs_path = "/opt/openmetadata/logs"
om_audit_log_sidecar = {
    "name": "audit-log",
    "image": f"docker.getcollate.io/openmetadata/server:{OPEN_METADATA_VERSION}",
    "command": ["tail", "-n", "+1", "-F", f"{_om_logs_path}/audit.log"],
    "volumeMounts": [
        {"name": _om_logs_volume_name, "mountPath": _om_logs_path, "readOnly": True}
    ],
    "resources": {
        "requests": {"cpu": "10m", "memory": "16Mi"},
        "limits": {"memory": "64Mi"},
    },
    "securityContext": {
        # The image's own user, which the server runs as.
        "runAsUser": 65532,
        "runAsGroup": 65532,
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
    },
}

# The RSA key the server signs its own JWTs with: bot tokens, PATs and login
# sessions. Without the key paths the chart uses the keypair bundled in the image,
# which every OpenMetadata install shares, so a token minted by any of them
# would verify here. The key lives in this stack's state, encrypted with the
# stack's KMS key. Replacing it invalidates every token the server has issued:
# run `./bootstrap/openmetadata-ops.sh regenerate-bot-tokens --skip-current` in
# the server pod once it serves the new key, then `pulumi up --refresh` the
# substructure stack, which reads the bot tokens only on refresh, so
# secret-openmetadata/<bot> picks the new ones up. Leave --expiry at its
# Unlimited default: the substructure stack refuses a system bot token that
# expires.
_om_jwt_keys_volume_name = "jwt-keys"
_om_jwt_keys_path = "/jwt-keys"
open_metadata_jwt_key = tls.PrivateKey(
    f"open-metadata-{stack_info.name}-jwt-signing-key",
    algorithm="RSA",
    rsa_bits=2048,
)


def _pem_to_der_b64(pem: str) -> str:
    """Return the base64 DER inside a PEM block, the form a Secret's data takes.

    :param pem: A single PEM-armored key.
    :returns: The base64 of the DER encoding, with no line breaks.
    :rtype: str
    """
    return "".join(line for line in pem.strip().splitlines() if "-----" not in line)


open_metadata_jwt_keys_secret = kubernetes.core.v1.Secret(
    f"open-metadata-{stack_info.name}-jwt-keys-secret",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="openmetadata-jwt-keys",
        namespace=open_metadata_namespace,
        labels=k8s_global_labels,
    ),
    type="Opaque",
    # The server reads these with PKCS8EncodedKeySpec and X509EncodedKeySpec,
    # which take the DER inside the PKCS#8 and PKIX PEM forms unchanged.
    data={
        "private_key.der": open_metadata_jwt_key.private_key_pem_pkcs8.apply(
            _pem_to_der_b64
        ),
        "public_key.der": open_metadata_jwt_key.public_key_pem.apply(_pem_to_der_b64),
    },
)
# Derived from the public key so it changes whenever the key does, and a token
# signed by an earlier key fails on the key id before the signature is checked.
open_metadata_jwt_key_id = open_metadata_jwt_key.public_key_pem.apply(
    lambda pem: hashlib.sha256(base64.b64decode(_pem_to_der_b64(pem))).hexdigest()[:32]
)

# The keys that encrypt the credentials OpenMetadata stores in its database, as a
# comma-separated list. The server encrypts with the first and decrypts with any.
# To replace the key, put a new one first and apply, which runs the re-encrypt Job
# below; once that Job has succeeded, remove the old key and apply again.
open_metadata_fernet_keys = open_metadata_config.require_secret("fernet_keys")
open_metadata_fernet_keys_secret = kubernetes.core.v1.Secret(
    f"open-metadata-{stack_info.name}-fernet-keys-secret",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="openmetadata-fernet-keys",
        namespace=open_metadata_namespace,
        labels=k8s_global_labels,
    ),
    type="Opaque",
    string_data={"FERNET_KEY": open_metadata_fernet_keys},
)
open_metadata_fernet_keys_hash = Output.unsecret(
    open_metadata_fernet_keys.apply(
        lambda keys: hashlib.sha256(keys.encode()).hexdigest()[:8]
    )
)

# The December 2026 attacker used OpenMetadata's test-connection workflows, which
# fetch a URL the caller supplies, to reach the Dagster webserver and other
# services inside the cluster. These policies let each pod out to public HTTPS and
# to the private destinations listed here. Other namespaces' services and the
# node metadata service are refused. Public hosts stay reachable on 443, because
# a NetworkPolicy can't match hostnames and the connectors' hosts (AWS, Trino,
# Superset, Keycloak) have no fixed addresses.
#
# Dagster and Airbyte are left out on purpose, matching the ingress policies in
# their own stacks. Ingestion that calls either one's in-cluster Service fails
# until it goes through their gateway hosts instead.
#
# Policies add up, so the server policy's selector has to exclude the pods the
# narrower ones select.
OPEN_METADATA_SERVER_PORT = 8585
STARROCKS_FE_QUERY_PORT = 9030
AUTOMATION_COMPONENT = "automation"
INGESTION_COMPONENTS = ["ingestion", "application"]
open_metadata_server_egress_rule = k8s_egress.pods_rule(
    {
        "app.kubernetes.io/instance": "open-metadata",
        "app.kubernetes.io/name": "openmetadata",
    },
    [OPEN_METADATA_SERVER_PORT],
)
connector_egress_rules = [
    k8s_egress.dns_rule(),
    k8s_egress.public_https_rule(),
    open_metadata_server_egress_rule,
    k8s_egress.pods_rule(
        {"app.kubernetes.io/component": "fe"},
        [STARROCKS_FE_QUERY_PORT],
        namespace="starrocks",
    ),
]
kubernetes_api_egress_rule = k8s_egress.kubernetes_api_rule(
    data_vpc["k8s_service_subnet_cidr"]
)


def _component_expression(
    operator: str, components: list[str]
) -> kubernetes.meta.v1.LabelSelectorArgs:
    return kubernetes.meta.v1.LabelSelectorArgs(
        match_expressions=[
            kubernetes.meta.v1.LabelSelectorRequirementArgs(
                key="app.kubernetes.io/component",
                operator=operator,
                values=components,
            )
        ]
    )


open_metadata_egress_policies = [
    kubernetes.networking.v1.NetworkPolicy(
        f"open-metadata-{policy_name}-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"open-metadata-{policy_name}",
            namespace=open_metadata_namespace,
            labels=k8s_global_labels,
        ),
        spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
            pod_selector=pod_selector,
            policy_types=["Egress"],
            egress=egress_rules,
        ),
    )
    for policy_name, pod_selector, egress_rules in (
        # Test-connection and other automation workflows, run on request.
        (
            "automation-egress",
            _component_expression("In", [AUTOMATION_COMPONENT]),
            connector_egress_rules,
        ),
        # Scheduled ingestion, and the applications the server runs in pods of the
        # same image. The exit handler reads the main pod's status and logs from
        # the Kubernetes API.
        (
            "ingestion-egress",
            _component_expression("In", INGESTION_COMPONENTS),
            [*connector_egress_rules, kubernetes_api_egress_rule],
        ),
        # Everything else: the server, the OMJob operator, and the Jobs that
        # configure the server and clean up OMJobs. The database is in the
        # applications VPC and OpenSearch in the data VPC. Neither has a fixed
        # address, so the rules admit the port on the whole VPC less its pods.
        (
            "server-egress",
            _component_expression(
                "NotIn", [AUTOMATION_COMPONENT, *INGESTION_COMPONENTS]
            ),
            [
                k8s_egress.dns_rule(),
                k8s_egress.public_https_rule(),
                kubernetes_api_egress_rule,
                open_metadata_server_egress_rule,
                k8s_egress.vpc_rule(
                    apps_vpc["cidr"],
                    [DEFAULT_POSTGRES_PORT],
                    except_cidrs=apps_vpc["k8s_pod_subnet_cidrs"],
                ),
                k8s_egress.vpc_rule(
                    data_vpc["cidr"],
                    [DEFAULT_HTTPS_PORT],
                    except_cidrs=data_vpc["k8s_pod_subnet_cidrs"],
                ),
            ],
        ),
    )
]

# Install the openmetadata helm chart
# https://github.com/mitodl/ol-infrastructure/issues/2680
open_metadata_application = kubernetes.helm.v3.Release(
    f"open-metadata-{stack_info.name}-application-helm-release",
    kubernetes.helm.v3.ReleaseArgs(
        name="open-metadata",
        chart="openmetadata",
        version=OPEN_METADATA_VERSION,
        namespace=open_metadata_namespace,
        cleanup_on_fail=True,
        max_history=10,
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://helm.open-metadata.org",
        ),
        values={
            # commonLabels is the chart's only label key. It reaches the server
            # pods, the two CronJobs' pods and the OMJob operator Deployment's
            # metadata, which do not share a role, so it carries the tier and no
            # component. The operator's pod template takes no labels at all.
            "commonLabels": k8s_labels.workload_labels(alert_tier=AlertTier.notify),
            "podAnnotations": {
                # The chart has no checksum annotation for the keys Secret, so
                # without this a replaced key would not restart the server.
                "ol.mit.edu/om-jwt-key-id": open_metadata_jwt_key_id,
                "ol.mit.edu/om-fernet-keys": open_metadata_fernet_keys_hash,
            },
            "openmetadata": {
                "config": {
                    # The chart adds extraVolumeMounts and sidecars to these two
                    # CronJobs as well, which would give them the signing keys and a
                    # `tail -F` that never exits. It renders them suspended, and we
                    # don't run them.
                    "deployPipelinesConfig": {"enabled": False},
                    "reindexConfig": {"enabled": False},
                    # Ref: https://docs.open-metadata.org/latest/deployment/security/keycloak/kubernetes
                    "authorizer": {
                        "enabled": True,
                        "className": "org.openmetadata.service.security.DefaultAuthorizer",  # noqa: E501
                        "containerRequestFilter": "org.openmetadata.service.security.JwtFilter",  # noqa: E501
                        # Not bootstrap-only. The chart renders this into
                        # adminPrincipals, om-auth-config writes the same
                        # list into the authorizerConfiguration row (the copy the
                        # API and logins read), and every
                        # OIDC login makes anyone in adminPrincipals an admin
                        # again (AuthenticationCodeFlowHandler.getOrCreateOidcUser).
                        # These are the only admins: no Keycloak role maps to
                        # `Admin`. See the demotion steps at
                        # open_metadata_use_roles_from_provider.
                        #
                        # The server also creates each entry as an admin user on
                        # every boot (UserRepository.initializeUsers), which is
                        # what makes the provisioner's service account an admin
                        # without an OIDC login. substructure/open_metadata uses
                        # it to create bots, which only an admin can do.
                        "initialAdmins": open_metadata_initial_admins,
                        "principalDomain": "mit.edu",
                        "useRolesFromProvider": open_metadata_use_roles_from_provider,
                    },
                    "authentication": {
                        "provider": "custom-oidc",
                        # Ref: https://docs.open-metadata.org/v1.12.x/deployment/security/keycloak/kubernetes
                        "clientType": open_metadata_client_type,
                        "callbackUrl": f"https://{open_metadata_config.require('domain')}/callback",
                        # publicKeys, authority, clientId loaded from vault via env vars
                        "oidcConfiguration": {
                            "enabled": True,
                            "oidcType": "Keycloak",
                            # callbackUrl and serverUrl must be the external-facing URL
                            # so OpenMetadata builds correct OAuth redirect/issuer URLs
                            # for MCP OAuth.
                            "callbackUrl": f"https://{open_metadata_config.require('domain')}/callback",
                            "serverUrl": f"https://{open_metadata_config.require('domain')}",
                            # discoveryUri loaded from vault via OIDC_DISCOVERY_URI env var.  # noqa: E501
                            # How long before re-authentication is required (seconds).
                            "tokenValidity": "21600",  # 6 hours
                            # Overall session length (seconds). This renders
                            # OIDC_SESSION_EXPIRY, which 2.0 marks "Deprecated fallback;
                            # use AUTHENTICATION_SESSION_EXPIRY" (conf/openmetadata.yaml
                            # line 502). This is what our installs have actually
                            # been running on: the stored authenticationConfiguration
                            # row has no top-level sessionExpiry, so
                            # SessionTimeoutResolver falls through to this one. Kept
                            # at the same value om-auth-config writes, so the
                            # fallback and the supported key agree and retiring it
                            # later changes nothing.
                            "sessionExpiry": str(OPEN_METADATA_SESSION_EXPIRY_SECONDS),
                        },
                    },
                    "jwtTokenConfiguration": {
                        "enabled": True,
                        "rsapublicKeyFilePath": f"{_om_jwt_keys_path}/public_key.der",
                        "rsaprivateKeyFilePath": (
                            f"{_om_jwt_keys_path}/private_key.der"
                        ),
                        "keyId": open_metadata_jwt_key_id,
                    },
                    "fernetkey": {
                        "secretRef": open_metadata_fernet_keys_secret.metadata.name,
                        "secretKey": "FERNET_KEY",  # pragma: allowlist secret
                    },
                    "pipelineServiceClientConfig": {
                        "enabled": True,
                        "type": "k8s",
                        # Tells OpenMetadata its own public API URL, used when
                        # constructing OAuth discovery metadata for MCP OAuth.
                        "metadataApiEndpoint": f"https://{open_metadata_config.require('domain')}/api",
                        "k8s": {
                            # The schema doesn't yet support this value (TMM 2026-02-26)
                            # "namespace": open_metadata_namespace,  # noqa: ERA001
                            # Pin the ingestion SA name (the chart default) so the
                            # cross-stack contract is explicit: the substructure stack
                            # creates this SA + its IRSA role/RBAC under this name.
                            "serviceAccountName": "openmetadata-ingestion",
                            "enableFailureDiagnostics": True,
                            "ingestionImage": om_ingestion_image,
                            "useOMJobOperator": True,
                            # The chart's k8s-pipeline-rbac.yaml stamps the shared
                            # `serviceAccount.annotations` (the server IRSA role) onto
                            # the ingestion SA too, which collides with the distinct
                            # ingestion IRSA role applied in the substructure stack.
                            # Disable chart-managed RBAC and own the ingestion SA, its
                            # Role/RoleBinding, and the server pipeline-manager
                            # Role/RoleBinding in substructure/open_metadata instead.
                            "rbac": {"enabled": False},
                        },
                    },
                    "elasticsearch": {
                        "host": opensearch_cluster["endpoint"],
                        "port": DEFAULT_HTTPS_PORT,
                        "scheme": "https",
                    },
                    "database": {
                        "host": open_metadata_db.db_instance.address,
                        "port": open_metadata_db_config.port,
                        "databaseName": open_metadata_db_config.db_name,
                        "driverClass": "org.postgresql.Driver",
                        "dbScheme": "postgresql",
                        # Null out the auth elements in favor of our own
                        # secret pulled in with envFrom below.
                        "auth": {
                            "username": "",
                            "password": {
                                "secretRef": "",
                                "secretKey": "",
                            },
                        },
                    },
                },
            },
            "hpa": {
                "enabled": True,
            },
            # Ref: https://docs.open-metadata.org/latest/deployment/semantic-search
            # Hybrid search is automatic when SEMANTIC_SEARCH_ENABLED=true; there is no
            # per-query semanticSearch flag. Run the Search Index App after upgrading
            # to populate vector fields in OpenSearch.
            # 2.0 moved the embedding settings out of naturalLanguageSearch:
            # provider/model now live under llmConfiguration.embeddings, while
            # credentials live under llmConfiguration.bedrock.awsConfig. Every env var
            # name below remains except AWS_BEDROCK_REGION. llmConfiguration's own
            # `enabled` flag gates only the chat/completion client, not embeddings, so
            # semantic search needs no LLM_* vars.
            # EMBEDDING_PROVIDER=bedrock (not djl): see
            # open_metadata_bedrock_policy_document above for why.
            # Bedrock auth uses the pod's IRSA role (open_metadata_bedrock_iam_policy
            # above) via the AWS default credential provider chain - no API key
            # needed, just the region and the IAM-auth flag below.
            # LOG_FORMAT=json enables JSON-structured Dropwizard server logs.
            "extraInitContainers": [om_auth_config_init_container],
            # The signing keys are mounted here and not through the chart's keysSecret.
            # The chart indents its own mount differently from extraVolumeMounts, so
            # setting both renders invalid YAML.
            "extraVolumes": [
                {"name": _om_logs_volume_name, "emptyDir": {}},
                {
                    "name": _om_jwt_keys_volume_name,
                    "secret": {
                        "secretName": open_metadata_jwt_keys_secret.metadata.name
                    },
                },
            ],
            "extraVolumeMounts": [
                {"name": _om_logs_volume_name, "mountPath": _om_logs_path},
                {
                    "name": _om_jwt_keys_volume_name,
                    "mountPath": _om_jwt_keys_path,
                    "readOnly": True,
                },
            ],
            "sidecars": [om_audit_log_sidecar],
            "extraEnvs": [
                {
                    "name": "SEMANTIC_SEARCH_ENABLED",
                    "value": "true",
                },
                {
                    "name": "EMBEDDING_PROVIDER",
                    "value": "bedrock",
                },
                # BedrockEmbeddingClient rejects an empty embeddingModelId in its
                # constructor, and 1.13.x defaulted AWS_BEDROCK_EMBED_MODEL_ID to "",
                # so the vector search service never initialized: OM logged a single
                # ERROR ("Bedrock embedding model ID is required") per pod start and
                # per reindex, then served lexical-only results without complaint.
                # 2.0 now defaults to this same model id, making the setting redundant
                # but explicit - it pins the model the existing index was built with.
                {
                    "name": "AWS_BEDROCK_EMBED_MODEL_ID",
                    "value": "amazon.titan-embed-text-v2:0",
                },
                # titan-embed-text-v2 supports 1024/512/256. 512 matches the 2.0
                # default, so the knn_vector mapping does not change at upgrade time.
                {
                    "name": "AWS_BEDROCK_EMBEDDING_DIMENSION",
                    "value": "512",
                },
                # Selects the IRSA credential chain over the static access-key fields,
                # which are empty. 2.0 already defaults this to true, so it is
                # redundant - kept because being explicit beats depending on a default
                # that upstream has already flipped once (1.13.x had it false).
                {
                    "name": "BEDROCK_AWS_IAM_AUTH_ENABLED",
                    "value": "true",
                },
                # Two region vars for two consumers. 2.0 reads the Bedrock block's
                # region from AWS_DEFAULT_REGION (llmConfiguration.bedrock.awsConfig);
                # AWS_BEDROCK_REGION, which 1.13.x used, no longer appears anywhere in
                # conf/openmetadata.yaml. The AWS SDK v2 region-provider chain used by
                # the IRSA credentials exchange only recognizes AWS_REGION.
                {
                    "name": "AWS_DEFAULT_REGION",
                    "value": OPEN_METADATA_AWS_REGION,
                },
                {
                    "name": "AWS_REGION",
                    "value": OPEN_METADATA_AWS_REGION,
                },
                # The platform LLM, for Context Center memory extraction from the
                # articles ol-data-platform publishes (see
                # open_metadata_llm_policy_document above). Ontology AI is a
                # separate switch (RDF_AI_ENABLED) and stays off.
                {
                    "name": "LLM_ENABLED",
                    "value": "true",
                },
                {
                    "name": "LLM_PROVIDER",
                    "value": "bedrock",
                },
                {
                    "name": "LLM_MEMORY_EXTRACTION_ENABLED",
                    "value": "true",
                },
                {
                    "name": "LLM_BEDROCK_MODEL_ID",
                    "value": OPEN_METADATA_LLM_PROFILE,
                },
                {
                    "name": "LLM_BEDROCK_MAX_TOKENS",
                    "value": str(OPEN_METADATA_LLM_MAX_OUTPUT_TOKENS),
                },
                {
                    "name": "LOG_FORMAT",
                    "value": "json",
                },
                # At DEBUG, Jetty's HttpParser logs request headers verbatim, including
                # `Authorization: Bearer <jwt>` and the OM_SESSION cookie, and these
                # logs ship to Loki. 2.0 splits org.eclipse.jetty off the root logger
                # via this var; pinning it keeps a LOG_LEVEL=DEBUG session from
                # turning on that header dump.
                {
                    "name": "JETTY_LOG_LEVEL",
                    "value": "INFO",
                },
                # Two auth settings 2.0 added that 1.13.3 did not have. Both are read
                # from the top-level `authentication` block rather than from
                # `oidcConfiguration`, so the chart's values have no field for them and
                # they can only be set here. Verified against conf/openmetadata.yaml in
                # the running 2.0.2 image, lines 477-478.
                #
                # These only bind on an install that has no
                # `authenticationConfiguration` row yet, since that is the only case in
                # which the server seeds the row from this YAML. On an existing install
                # om-auth-config above is what makes the values effective.
                #
                # Same 7 days as oidcConfiguration.sessionExpiry above. Set explicitly
                # so the session length comes from the supported key instead of from
                # the OIDC_SESSION_EXPIRY fallback that 2.0 marks deprecated.
                {
                    "name": "AUTHENTICATION_SESSION_EXPIRY",
                    "value": str(OPEN_METADATA_SESSION_EXPIRY_SECONDS),
                },
                # Defaults to 5, counting every authorization, so browsers and MCP
                # OAuth clients draw on the same allowance. Eviction is by
                # lastAccessedAt ascending, so the least recently used session goes
                # first: a polling MCP client is safe and an idle one is dropped. That
                # failure is silent. Upstream logs only when the limit cannot be
                # enforced, not when it revokes, which matches three weeks of QA logs
                # on 2.0 containing no line naming the cap.
                {
                    "name": "AUTHENTICATION_MAX_ACTIVE_SESSIONS_PER_USER",
                    "value": str(OPEN_METADATA_MAX_ACTIVE_SESSIONS_PER_USER),
                },
                # conf/openmetadata.yaml reads providerName from this var and
                # defaults it to "". The chart has no value for it. Like the two
                # above, it only seeds a new install's row; om-auth-config writes
                # it into existing ones.
                {
                    "name": "CUSTOM_OIDC_AUTHENTICATION_PROVIDER_NAME",
                    "value": open_metadata_provider_name,
                },
                # Asset uploader, see open_metadata_assets_bucket above. Objects
                # are keyed by asset id under the prefix. AES256 (SSE-S3) because
                # aws:kms would need a key and kms grants on the IRSA role for no
                # gain here: the bucket is private and only this role can read it.
                {"name": "ASSET_UPLOADER_ENABLE", "value": "true"},
                {"name": "ASSET_UPLOADER_PROVIDER", "value": "s3"},
                {
                    "name": "ASSET_UPLOADER_S3_BUCKET_NAME",
                    "value": open_metadata_assets_bucket.bucket_v2.bucket,
                },
                {"name": "ASSET_UPLOADER_S3_REGION", "value": aws_config.region},
                {"name": "ASSET_UPLOADER_S3_USE_IAM_ROLE", "value": "true"},
                {"name": "ASSET_UPLOADER_S3_PREFIX_PATH", "value": "assets"},
                {"name": "ASSET_UPLOADER_S3_SSE_ALGORITHM", "value": "AES256"},
            ],
            "serviceAccount": {
                "create": True,
                "name": open_metadata_service_account_name,
                "annotations": irsa_service_account_annotations(
                    open_metadata_irsa_role.role.arn
                ),
            },
            # The chart defaults omjobOperator to 256Mi/128Mi, which is well under
            # what this actually uses. Measured on data-production over 7 days to
            # 2026-08-31: working set idles at ~215Mi right after a restart, climbs
            # monotonically, and gets OOMKilled at the 256Mi ceiling having peaked at
            # 254Mi - 11 kills in 7 days, roughly one every 15 hours. The old 128Mi
            # request understated real usage (p50 ~230Mi) by nearly half, so the
            # scheduler was placing this pod as if it were tiny.
            # Not version-specific: the same sawtooth shows on 1.13.3, 1.13.4 and
            # (in QA) 2.0.0, while CI on 2.0.0 never restarts. It tracks OMJob volume,
            # so the busiest environment is the most exposed.
            # That 254Mi peak was censored by the limit, so the limit was raised to
            # 1Gi to find the real plateau. Unclipped, 2026-08-31 to 2026-09-18 in QA
            # and production (2.0.0 and 2.0.1): the working set climbs for 2-3 days
            # after a restart and then flattens at 315-353Mi, with zero restarts in
            # either cluster. It is undersized, not leaking. The limit gives ~45%
            # headroom over the 353Mi peak; the request sits just above the plateau.
            # The heap is a separate ceiling: the JVM takes its default 25% of
            # the limit (128Mi), and the chart has no env passthrough to raise it.
            # That heap ran out in QA (2026-11-03) and production (2026-10-30 and
            # 2026-11-04) once ~1,800 OMJobs had piled up; omjob_cleanup_cron_job
            # below keeps that count down.
            "omjobOperator": {
                "enabled": True,
                "image": {
                    "repository": "docker.getcollate.io/openmetadata/omjob-operator",
                    "tag": OPEN_METADATA_VERSION,
                },
                "resources": {
                    "requests": {"cpu": "100m", "memory": "384Mi"},
                    "limits": {"cpu": "500m", "memory": "512Mi"},
                },
                # The heap exhaustion kills the operator's threads one by one but
                # never the process, so the container stayed Running for a day
                # without reconciling anything. The /health server's dispatcher
                # thread is among the casualties, so its liveness probe turns
                # that into a restart.
                "healthCheck": {"enabled": True},
                # Left empty, the chart watches every namespace and binds the
                # operator to a ClusterRole that reads Secrets cluster-wide. Every
                # OMJob and CronOMJob lives here, so a namespace list renders a
                # Role/RoleBinding in this namespace only.
                "env": {"watchNamespaces": open_metadata_namespace},
            },
            "envFrom": [
                {
                    "secretRef": {
                        "name": db_creds_secret_name,
                    },
                },
                {
                    "secretRef": {
                        "name": oidc_config_secret_name,
                    },
                },
                *[{"secretRef": {"name": name}} for name in connector_secret_names],
            ],
        },
        skip_await=False,
    ),
    opts=ResourceOptions(
        parent=vault_k8s_resources,
        delete_before_replace=True,
        depends_on=[
            open_metadata_db,
            db_creds_secret,
            oidc_config_secret,
            oidc_helm_secret,
            open_metadata_jwt_keys_secret,
            open_metadata_fernet_keys_secret,
            open_metadata_irsa_role,
            open_metadata_glue_policy_attachment,
            open_metadata_bedrock_policy_attachment,
            open_metadata_llm_policy_attachment,
            open_metadata_assets_policy_attachment,
            *connector_secrets,
            *open_metadata_egress_policies,
        ],
    ),
)

# Production's first run, which moved every value, took 20 minutes.
FERNET_REENCRYPT_DEADLINE_SECONDS = 2 * 60 * 60

# Follows the release, so the server can already read the new key when values start
# moving to it. It is idempotent, and fails while any value is still on another key.
_fernet_reencrypt_script = (
    Path(__file__).parent / "scripts" / "om_fernet_reencrypt.py"
).read_text()
_fernet_reencrypt_script_hash = hashlib.sha256(
    _fernet_reencrypt_script.encode()
).hexdigest()[:8]
open_metadata_fernet_reencrypt_job = kubernetes.batch.v1.Job(
    f"open-metadata-{stack_info.name}-fernet-reencrypt-job",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=Output.concat(
            "om-fernet-reencrypt-",
            _fernet_reencrypt_script_hash,
            "-",
            open_metadata_fernet_keys_hash,
        ),
        namespace=open_metadata_namespace,
        labels=k8s_global_labels,
    ),
    spec=kubernetes.batch.v1.JobSpecArgs(
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels={**k8s_global_labels, "app": "om-fernet-reencrypt"},
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                restart_policy="Never",
                security_context=kubernetes.core.v1.PodSecurityContextArgs(
                    run_as_user=1000,
                    run_as_group=1000,
                    run_as_non_root=True,
                ),
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="om-fernet-reencrypt",
                        image=om_ingestion_image,
                        command=["python", "-c", _fernet_reencrypt_script],
                        security_context=kubernetes.core.v1.SecurityContextArgs(
                            allow_privilege_escalation=False,
                            read_only_root_filesystem=True,
                            capabilities=kubernetes.core.v1.CapabilitiesArgs(
                                drop=["ALL"]
                            ),
                        ),
                        env=[
                            kubernetes.core.v1.EnvVarArgs(
                                name="OM_DB_HOST",
                                value=open_metadata_db.db_instance.address,
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="OM_DB_PORT",
                                value=str(open_metadata_db_config.port),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="OM_DB_NAME",
                                value=open_metadata_db_config.db_name,
                            ),
                        ],
                        env_from=[
                            kubernetes.core.v1.EnvFromSourceArgs(
                                secret_ref=kubernetes.core.v1.SecretEnvSourceArgs(
                                    name=secret_name,
                                ),
                            )
                            for secret_name in (
                                db_creds_secret_name,
                                open_metadata_fernet_keys_secret.metadata.name,
                            )
                        ],
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={"cpu": "100m", "memory": "256Mi"},
                            limits={"memory": "512Mi"},
                        ),
                    )
                ],
            ),
        ),
        backoff_limit=3,
        active_deadline_seconds=FERNET_REENCRYPT_DEADLINE_SECONDS,
        ttl_seconds_after_finished=SECONDS_IN_ONE_DAY,
    ),
    opts=ResourceOptions(
        parent=vault_k8s_resources,
        delete_before_replace=True,
        depends_on=[open_metadata_application, db_creds_secret],
    ),
)

# The omjob-operator deletes an OMJob's pods after ttlSecondsAfterFinished but
# never the OMJob, and the 2.0.7 operator ignores the CronOMJob
# successful/failedJobsHistoryLimit fields. Each OMJob carries its CronOMJob's
# whole pod spec, and the operator's informer cache holds all of them. About
# 35 a day are created (since the hourly team-keycloak-sync), so 7 days keeps
# ~250, where ~1,800 exhausted the heap. See scripts/omjob_cleanup.py.
OMJOB_CLEANUP_NAME = "omjob-cleanup"
OMJOB_RETENTION_DAYS = 7
omjob_cleanup_labels = {**k8s_global_labels, "app.kubernetes.io/name": "omjob-cleanup"}
omjob_cleanup_service_account = kubernetes.core.v1.ServiceAccount(
    f"open-metadata-{stack_info.name}-omjob-cleanup-service-account",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=OMJOB_CLEANUP_NAME,
        namespace=open_metadata_namespace,
        labels=omjob_cleanup_labels,
    ),
)
omjob_cleanup_role = kubernetes.rbac.v1.Role(
    f"open-metadata-{stack_info.name}-omjob-cleanup-role",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=OMJOB_CLEANUP_NAME,
        namespace=open_metadata_namespace,
        labels=omjob_cleanup_labels,
    ),
    rules=[
        kubernetes.rbac.v1.PolicyRuleArgs(
            api_groups=["pipelines.openmetadata.org"],
            resources=["omjobs"],
            verbs=["list", "delete"],
        ),
    ],
)
omjob_cleanup_role_binding = kubernetes.rbac.v1.RoleBinding(
    f"open-metadata-{stack_info.name}-omjob-cleanup-role-binding",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=OMJOB_CLEANUP_NAME,
        namespace=open_metadata_namespace,
        labels=omjob_cleanup_labels,
    ),
    subjects=[
        kubernetes.rbac.v1.SubjectArgs(
            kind="ServiceAccount",
            name=OMJOB_CLEANUP_NAME,
            namespace=open_metadata_namespace,
        )
    ],
    role_ref=kubernetes.rbac.v1.RoleRefArgs(
        kind="Role",
        name=OMJOB_CLEANUP_NAME,
        api_group="rbac.authorization.k8s.io",
    ),
)
omjob_cleanup_cron_job = kubernetes.batch.v1.CronJob(
    f"open-metadata-{stack_info.name}-omjob-cleanup-cron-job",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=OMJOB_CLEANUP_NAME,
        namespace=open_metadata_namespace,
        labels=omjob_cleanup_labels,
    ),
    spec=kubernetes.batch.v1.CronJobSpecArgs(
        # Clear of the 02:00-09:00 UTC ingestion runs.
        schedule="0 12 * * *",
        concurrency_policy="Forbid",
        successful_jobs_history_limit=1,
        failed_jobs_history_limit=3,
        job_template=kubernetes.batch.v1.JobTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(labels=omjob_cleanup_labels),
            spec=kubernetes.batch.v1.JobSpecArgs(
                # The next day's run is the retry.
                backoff_limit=0,
                active_deadline_seconds=1800,
                # failed_jobs_history_limit keeps a lone failed Job forever, and
                # the WorkloadJobFailed rules alert while it exists. Two days
                # keeps a failure visible past the next run.
                ttl_seconds_after_finished=2 * SECONDS_IN_ONE_DAY,
                template=kubernetes.core.v1.PodTemplateSpecArgs(
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        labels=omjob_cleanup_labels
                    ),
                    spec=kubernetes.core.v1.PodSpecArgs(
                        restart_policy="Never",
                        service_account_name=OMJOB_CLEANUP_NAME,
                        containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name=OMJOB_CLEANUP_NAME,
                                image=cached_image_uri("python:3.12-slim"),
                                command=[
                                    "python",
                                    "-c",
                                    (
                                        Path(__file__).parent
                                        / "scripts"
                                        / "omjob_cleanup.py"
                                    ).read_text(),
                                ],
                                env=[
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="OMJOB_RETENTION_DAYS",
                                        value=str(OMJOB_RETENTION_DAYS),
                                    ),
                                ],
                                security_context=kubernetes.core.v1.SecurityContextArgs(
                                    run_as_non_root=True,
                                    run_as_user=1000,
                                    run_as_group=1000,
                                    allow_privilege_escalation=False,
                                    read_only_root_filesystem=True,
                                    capabilities=kubernetes.core.v1.CapabilitiesArgs(
                                        drop=["ALL"]
                                    ),
                                ),
                                resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                    requests={"cpu": "25m", "memory": "64Mi"},
                                    limits={"cpu": "250m", "memory": "128Mi"},
                                ),
                            )
                        ],
                    ),
                ),
            ),
        ),
    ),
    opts=ResourceOptions(depends_on=[omjob_cleanup_role_binding]),
)


# While restrict_access is set, only the admin addresses and the Concourse workers
# that deploy substructure/open_metadata get past the gateway. That stack applies
# the admin-only policies through this API, so they can't be in place before the
# server is up. Traefik matches the connection's own address, not X-Forwarded-For.
gateway_route_filters: list[dict[str, Any]] = []
if open_metadata_config.get_bool("restrict_access"):
    # The infra workers are replaced at least daily and get new public addresses,
    # so deploy this stack right before each deploy of substructure/open_metadata.
    concourse_worker_cidrs = ec2.get_instances_output(
        filters=[
            ec2.GetInstancesFilterArgs(
                name="tag:Name", values=["concourse-worker-infra-production"]
            )
        ],
        instance_state_names=["running"],
    ).public_ips.apply(lambda ips: [f"{ip}/32" for ip in sorted(ips)])
    access_allowlist = OLTraefikMiddleware(
        f"open-metadata-{stack_info.name}-access-allowlist",
        middleware_name="open-metadata-access-allowlist",
        namespace=open_metadata_namespace,
        labels=k8s_global_labels,
        spec={
            "ipAllowList": {
                "sourceRange": Output.all(
                    # A JSON list. Set it with --secret: these can be people's
                    # home addresses, and this repository is public.
                    open_metadata_config.require_secret_object("admin_client_cidrs"),
                    concourse_worker_cidrs,
                ).apply(lambda cidrs: [*checked_cidrs(cidrs[0]), *cidrs[1]])
            }
        },
    )
    gateway_route_filters.append(access_allowlist.gateway_filter)

gateway_config = OLEKSGatewayConfig(
    cert_issuer="letsencrypt-production",
    cert_issuer_class="cluster-issuer",
    gateway_name="open-metadata",
    labels=k8s_global_labels,
    namespace=open_metadata_namespace,
    listeners=[
        OLEKSGatewayListenerConfig(
            name="https",
            hostname=open_metadata_config.require("domain"),
            port=8443,
            tls_mode="Terminate",
            certificate_secret_name="openmetadata-tls",  # cert-manager will create this  # noqa: S106  # pragma: allowlist secret
            certificate_secret_namespace=open_metadata_namespace,
        ),
    ],
    routes=[
        OLEKSGatewayRouteConfig(
            backend_service_name="openmetadata",  # sourced from the helm chart
            backend_service_namespace=open_metadata_namespace,
            backend_service_port=8585,  # sourced from the helm chart
            filters=gateway_route_filters,
            hostnames=[open_metadata_config.require("domain")],
            name="open-metadata-https",
            listener_name="https",
            port=8443,
        ),
    ],
)

gateway = OLEKSGateway(
    f"open-metadata-{stack_info.name}-gateway",
    gateway_config=gateway_config,
    opts=ResourceOptions(
        parent=open_metadata_application,
        delete_before_replace=True,
    ),
)

# Read by substructure/open_metadata, whose OpenMetadata dynamic providers call
# the API from wherever Pulumi runs rather than from inside the cluster.
export(
    "open_metadata",
    {"api_url": f"https://{open_metadata_config.require('domain')}/api"},
)
