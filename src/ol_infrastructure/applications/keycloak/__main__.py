"""The complete state needed to provision Keycloak running on Docker."""

import json
import os
from itertools import chain
from pathlib import Path

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
import requests
import yaml
from pulumi import Alias, Config, Output, ResourceOptions, export
from pulumi_aws import ec2, get_caller_identity, iam
from pydantic import SecretStr

from bridge.lib.magic_numbers import (
    AWS_RDS_DEFAULT_DATABASE_CAPACITY,
    DEFAULT_HTTPS_PORT,
    DEFAULT_POSTGRES_PORT,
)
from bridge.lib.versions import KEYCLOAK_OPERATOR_CRD_VERSION
from bridge.secrets.sops import read_yaml_secrets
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
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultK8SSecret,
    OLVaultPostgresDatabaseConfig,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.ec2_helper import default_egress_args
from ol_infrastructure.lib.aws.eks_helper import (
    cached_image_uri,
    check_cluster_namespace,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.rds_helper import DBInstanceTypes
from ol_infrastructure.lib.k8s_crds import keycloak_operator_crd_urls
from ol_infrastructure.lib.ol_types import (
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
from ol_infrastructure.lib.vault import setup_vault_provider

setup_vault_provider()

keycloak_config = Config("keycloak")
vault_config = Config("vault")
stack_info = parse_stack()

aws_account = get_caller_identity()

cluster_stack = make_stack_reference(projects.EKS, f"operations.{stack_info.name}")
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
dns_stack = make_stack_reference(projects.DNS, "default")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
vault_pki_stack = make_stack_reference(
    projects.VAULT_PKI, f"operations.{stack_info.name}"
)

# target vpc is 'operations', for a non-app-specific service
target_vpc_name = keycloak_config.get("target_vpc") or "operations_vpc"
target_vpc = network_stack.require_output(target_vpc_name)
target_vpc_id = target_vpc["id"]

data_vpc = network_stack.require_output("data_vpc")

mitol_zone_id = dns_stack.require_output("ol")["id"]
keycloak_domain = (
    keycloak_config.get("domain") or f"sso-{stack_info.env_suffix}.ol.mit.edu"
)

k8s_global_labels = K8sAppLabels(
    application=Application.keycloak,
    product=Product.infrastructure,
    ou=BusinessUnit.operations,
    service=Services.keycloak,
    stack=stack_info,
    source_repository="https://github.com/keycloak/keycloak",
).model_dump()
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))
keycloak_namespace = "keycloak"
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(keycloak_namespace, ns)
)

# TODO MD 20230206  # noqa: FIX002, TD002, TD004
# This might be needed in the future but right now it just causes errors
secrets = read_yaml_secrets(Path(f"keycloak/data.{stack_info.env_suffix}.yaml"))
if secrets is None:
    msg = "You must create the secrets structure at src/bridge/secrets/keycloak/data.{stack_info.env_suffix}.yaml"  # noqa: E501
    raise ValueError(msg)

aws_config = AWSBase(
    tags={"OU": "operations", "Environment": f"operations-{stack_info.env_suffix}"}
)

env_name = f"keycloak-{stack_info.env_suffix}"

# Install the keycloak operator into k8s
# download custom resource definitions for the keycloak operator
KEYCLOAK_OPERATOR_CRD_BASE_URL = f"https://raw.githubusercontent.com/keycloak/keycloak-k8s-resources/{KEYCLOAK_OPERATOR_CRD_VERSION}/kubernetes"

keycloak_operator_crds = kubernetes.yaml.v2.ConfigGroup(
    f"{env_name}-keycloak-operator-crds",
    files=keycloak_operator_crd_urls(KEYCLOAK_OPERATOR_CRD_BASE_URL),
    opts=ResourceOptions(
        delete_before_replace=False,
    ),
)

# We need to do some janky stuff to set a namespace on the resources pulled
# down from the github

# First pull the raw file from github
response = requests.get(f"{KEYCLOAK_OPERATOR_CRD_BASE_URL}/kubernetes.yml")  # noqa: S113
content = response.content.decode("utf-8")
raw_resource_documents = yaml.safe_load_all(content)

# safe_load_all returns a generator, so loop over it to make a normal list
# for normal people
keycloak_resource_list = [doc for doc in raw_resource_documents if doc is not None]

# Update metadata.namespace for each resource to ensure it is created in
# the keycloak namespace
for resource in keycloak_resource_list:
    resource["metadata"]["namespace"] = keycloak_namespace

# Finally, create the resources
keycloak_resources = kubernetes.yaml.v2.ConfigGroup(
    f"{env_name}-keycloak-resources",
    objs=keycloak_resource_list,
    opts=ResourceOptions(
        depends_on=[keycloak_operator_crds],
        delete_before_replace=False,
    ),
)


# IAM and instance profile
keycloak_instance_role = iam.Role(
    f"keycloak-instance-role-{env_name}",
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
    path="/ol-operations/keycloak/role/",
    tags=aws_config.tags,
)

iam.RolePolicyAttachment(
    f"keycloak-describe-instance-role-policy-{env_name}",
    policy_arn=policy_stack.require_output("iam_policies")["describe_instances"],
    role=keycloak_instance_role.name,
)
iam.RolePolicyAttachment(
    "keycloak-route53-records-permission",
    policy_arn=policy_stack.require_output("iam_policies")["route53_odl_zone_records"],
    role=keycloak_instance_role.name,
)

keycloak_server_instance_profile = iam.InstanceProfile(
    f"keycloak-instance-profile-{env_name}",
    role=keycloak_instance_role.name,
    path="/ol-operations/keycloak/profile/",
)

# Network Access Control

# Create various security groups
keycloak_server_security_group = ec2.SecurityGroup(
    f"keycloak-server-security-group-{env_name}",
    name=f"keycloak-server-{target_vpc_name}-{env_name}",
    description="Access control for keycloak servers",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            protocol="tcp",
            from_port=DEFAULT_HTTPS_PORT,
            to_port=DEFAULT_HTTPS_PORT,
            cidr_blocks=["0.0.0.0/0"],
            description=(
                f"Allow traffic to the keycloak server on port {DEFAULT_HTTPS_PORT}"
            ),
        ),
        # https://infinispan.org/docs/stable/titles/security/security.html#ports_protocols
        ec2.SecurityGroupIngressArgs(
            self=True,
            from_port=7800,
            to_port=7800,
            protocol="tcp",
            description=(
                "Allow all keycloak servers to talk to all other keycloak servers on"
                " port 7800 tcp for IPSN clustering."
            ),
        ),
        ec2.SecurityGroupIngressArgs(
            self=True,
            from_port=7800,
            to_port=7800,
            protocol="udp",
            description=(
                "Allow all keycloak servers to talk to all other keycloak servers on"
                " port 7800 udp for IPSN clustering."
            ),
        ),
        ec2.SecurityGroupIngressArgs(
            self=True,
            from_port=57800,
            to_port=57800,
            protocol="tcp",
            description=("Failure detection is provided by FD_SOCK2"),
        ),
    ],
    egress=default_egress_args,
    vpc_id=target_vpc_id,
    tags=aws_config.tags,
)

keycloak_database_security_group = ec2.SecurityGroup(
    f"keycloak-database-security-group-{env_name}",
    name=f"keycloak-database-{target_vpc_name}-{env_name}",
    description="Access control for the keycloak database",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                keycloak_server_security_group.id,
                vault_stack.require_output("vault_server")["security_group"],
            ],
            cidr_blocks=[target_vpc["cidr"]],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description=(
                f"Access to Postgres on {DEFAULT_POSTGRES_PORT} from the keycloak"
                f" server and Vault server security groups, and the whole"
                f" {target_vpc_name} CIDR"
            ),
        ),
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                data_vpc["security_groups"]["integrator"],
            ],
            # Airbyte isn't using pod security groups in Kubernetes. This is a
            # workaround to allow for data integration from the data Kubernetes
            # cluster. (TMM 2025-05-16)
            cidr_blocks=data_vpc["k8s_pod_subnet_cidrs"],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Allow access from data VPC pod subnets.",
        ),
    ],
    vpc_id=target_vpc_id,
    tags=aws_config.tags,
    egress=[
        ec2.SecurityGroupEgressArgs(
            from_port=0,
            to_port=0,
            protocol="-1",
            cidr_blocks=[target_vpc["cidr"]],
            ipv6_cidr_blocks=[target_vpc["cidr_v6"]],
            description="Allow all outbound traffic within the VPC",
        )
    ],
)

# Database
rds_defaults = defaults(stack_info)["rds"]
if stack_info.env_suffix == "production":
    rds_defaults["instance_size"] = DBInstanceTypes.general_purpose_xlarge.value

rds_password = keycloak_config.require("rds_password")

keycloak_db_config = OLPostgresDBConfig(
    instance_name=f"keycloak-{stack_info.env_suffix}",
    password=SecretStr(rds_password),
    storage=int(
        keycloak_config.get("db_capacity") or AWS_RDS_DEFAULT_DATABASE_CAPACITY
    ),
    subnet_group_name=target_vpc["rds_subnet"],
    security_groups=[keycloak_database_security_group],
    db_name="keycloak",
    tags=aws_config.tags,
    use_blue_green=keycloak_config.get_bool("db_use_blue_green") or False,
    # Vault-issued readonly credentials (e.g. the keycloak_ingest dlt asset)
    # authenticate with a plain password, never an IAM token. RDS enforces
    # IAM-token auth for any role granted rds_iam, so IAM DB auth must stay
    # off here or those connections fail with "FATAL: PAM authentication
    # failed".
    enable_iam_auth=False,
    **rds_defaults,
)
keycloak_db = OLAmazonDB(keycloak_db_config)

db_address = keycloak_db.db_instance.address
db_port = keycloak_db.db_instance.port

keycloak_db_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=keycloak_db_config.db_name or "keycloak",
    mount_point=f"{keycloak_db_config.engine}-keycloak",
    db_admin_username=keycloak_db_config.username,
    db_admin_password=rds_password,
    db_host=db_address,
)
keycloak_db_vault_backend = OLVaultDatabaseBackend(keycloak_db_vault_backend_config)

subnets = target_vpc["subnet_ids"]
subnet_id = subnets.apply(chain)

# Vault policy definition
keycloak_operator_vault_policy = vault.Policy(
    "keycloak-operator-vault-policy",
    name="keycloak-operator",
    policy=Path(__file__).parent.joinpath("keycloak_server_policy.hcl").read_text(),
)

keycloak_k8s_auth_backend_role = vault.kubernetes.AuthBackendRole(
    f"keycloak-operator-k8s-vault-auth-backend-role-{stack_info.env_suffix}",
    role_name="keycloak-operator",
    backend=cluster_stack.require_output("vault_auth_endpoint"),
    bound_service_account_names=["keycloak-operator-vault"],
    bound_service_account_namespaces=[keycloak_namespace],
    token_policies=[keycloak_operator_vault_policy.name],
)

vault_k8s_resources_config = OLVaultK8SResourcesConfig(
    application_name="keycloak-operator",
    namespace=keycloak_namespace,
    labels=k8s_global_labels,
    vault_address=vault_config.require("address"),
    vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
    vault_auth_role_name=keycloak_k8s_auth_backend_role.role_name,
)

vault_k8s_resources = OLVaultK8SResources(
    resource_config=vault_k8s_resources_config,
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[keycloak_k8s_auth_backend_role],
    ),
)

db_creds_secret_name = "keycloak-db-creds"  # noqa: S105  # pragma: allowlist secret
db_creds_secret = Output.all(
    # These don't seem to be needed but we will include them just because
    address=keycloak_db.db_instance.address,
    port=keycloak_db.db_instance.port,
    db_name=keycloak_db.db_instance.db_name,
).apply(
    lambda db: OLVaultK8SSecret(
        f"keycloak-operator-db-creds-{stack_info.env_suffix}",
        OLVaultK8SDynamicSecretConfig(
            name="keycloak-db-creds",
            namespace=keycloak_namespace,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=db_creds_secret_name,
            labels=k8s_global_labels,
            mount=keycloak_db_vault_backend.db_mount.path,
            path="creds/app",
            templates={
                "username": "{{ .Secrets.username }}",
                "password": "{{ .Secrets.password }}",
                "database": f"{db['db_name']}",
                "port": f"{db['port']}",
                "host": f"{db['address']}",
            },
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=vault_k8s_resources,
        ),
    )
)

# Certificate will be automatically created by cert-manager via Gateway annotation
# The OLEKSGateway component handles this through the cert_issuer config
keycloak_tls_secret_name = "keycloak-tls-cert"  # pragma: allowlist secret #  noqa: S105

# Fail hard if LEARN_AI_DOCKER_TAG is not set
if "KEYCLOAK_DOCKER_DIGEST" not in os.environ:
    msg = "KEYCLOAK_DOCKER_DIGEST must be set"
    raise OSError(msg)
KEYCLOAK_DOCKER_DIGEST = os.getenv("KEYCLOAK_DOCKER_DIGEST")

posthog_api_key = keycloak_config.get("posthog_api_key") or ""
posthog_api_host = keycloak_config.get("posthog_api_host") or "https://app.posthog.com"

if stack_info.name != "CI":
    tracing_config = {
        "enabled": True,
        "endpoint": "http://grafana-k8s-monitoring-alloy-receiver.grafana.svc.cluster.local:4317",
        # No head sampling: Keycloak sits in the auth path for the whole SOA
        # stack, so a fraction here discards end-to-end traces, not Keycloak's.
        # The Alloy tail sampler decides (see lib/otel.py).
        "samplerRatio": 1.0,
    }
else:
    tracing_config = {"enabled": False}

keycloak_resource_name = f"keycloak-{stack_info.env_suffix}"
keycloak_resource = kubernetes.apiextensions.CustomResource(
    f"{env_name}-keycloak",
    api_version="k8s.keycloak.org/v2beta1",
    kind="Keycloak",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=keycloak_resource_name,
        namespace=keycloak_namespace,
        labels=k8s_global_labels,
    ),
    spec={
        # Auto is the correct strategy now that unsupported.podTemplate has been
        # removed. Previously, the operator could not reliably replicate the
        # podTemplate into the compatibility-check Job, causing it to always fall
        # back to RecreateUpdate and creating a reconciliation storm. With only
        # spec.env and first-class CR fields in use, the Job replicates correctly
        # and Auto can detect when a rolling update is safe (e.g. patch releases).
        # See: https://www.keycloak.org/operator/rolling-updates
        "update": {"strategy": "Auto"},
        "instances": keycloak_config.get_int("replicas") or 2,
        "image": cached_image_uri(f"mitodl/keycloak@{KEYCLOAK_DOCKER_DIGEST}"),
        "db": {
            "vendor": "postgres",
            "database": keycloak_db_config.db_name,
            "port": db_port,
            "host": db_address,
            "poolMinSize": 30,
            "poolInitialSize": 30,
            "poolMaxSize": 30,
            "usernameSecret": {
                "name": db_creds_secret_name,
                "key": "username",
            },
            "passwordSecret": {
                "name": db_creds_secret_name,
                "key": "password",
            },
        },
        "resources": {
            "requests": {
                "cpu": keycloak_config.get("cpu_request") or "500m",
                "memory": keycloak_config.get("memory_request") or "512Mi",
            },
            "limits": {
                "cpu": keycloak_config.get("cpu_limit") or "2000m",
                "memory": keycloak_config.get("memory_limit") or "1Gi",
            },
        },
        "startOptimized": stack_info.name != "CI",
        # CI starts non-optimized and re-augments at startup, so it does not
        # inherit --features-disabled=scim-api from the image build
        # (ol-keycloak#317). Repeat it here so CI serves SCIM from the plugin
        # alone, as QA and Production do.
        **({"features": {"disabled": ["scim-api"]}} if stack_info.name == "CI" else {}),
        "http": {
            "tlsSecret": keycloak_tls_secret_name,
        },
        # spec.env is the correct field for custom environment variables that have no
        # first-class CR field and should not be in additionalOptions.
        # Using unsupported.podTemplate.spec.containers[].env instead triggers a
        # persistent HasErrors warning ("The name of the keycloak container cannot be
        # modified") because specifying *any* name: in the containers list is treated
        # as a rename attempt rather than a selector.
        # See: https://www.keycloak.org/operator/advanced-configuration
        "env": [
            {
                "name": "QUARKUS_HTTP_LIMITS_MAX_HEADER_SIZE",
                "value": "128k",
            },
            {
                "name": "QUARKUS_HTTP_LIMITS_MAX_HEADER_LIST_SIZE",
                "value": "32768",
            },
            {
                "name": "POSTHOG_API_KEY",
                "value": posthog_api_key,
            },
            {
                "name": "POSTHOG_API_HOST",
                "value": posthog_api_host,
            },
            # The Docker image is built with --tracing-enabled=true, baking the
            # Quarkus OTel extension into the binary at build time.
            # KC_TRACING_ENABLED=false (from tracing.enabled: false) only disables
            # Keycloak-level trace emission; it does not prevent the OTel SDK from
            # initialising and attempting to export to the default OTLP endpoint
            # (localhost:4317). Without a receiver those connection attempts time out
            # and destabilise the pod. OTEL_SDK_DISABLED is the OpenTelemetry-spec
            # env var that suppresses the entire SDK regardless of build-time
            # compilation.
            *(
                [{"name": "OTEL_SDK_DISABLED", "value": "true"}]
                if stack_info.name == "CI"
                else []
            ),
        ],
        # Disable the operator-managed Ingress; we expose Keycloak through our
        # own APISix Gateway instead.
        "ingress": {"enabled": False},
        # Configure the ServiceMonitor the operator auto-creates when
        # metrics-enabled is set in the image build.
        "serviceMonitor": {"interval": "60s", "scrapeTimeout": "10s"},
        "additionalOptions": [
            {"name": "metrics-enabled", "value": "true"},
            {
                "name": "spi-realm-restapi-extension-scim-admin-url-check",
                "value": "no-context-path",
            },
            {
                # Allows admin-cli (password grant) to authenticate against
                # the scim-for-keycloak admin backend REST API. The plugin
                # only accepts security-admin-console (browser UI) tokens by
                # default; enabling this lets scripted admin operations use
                # admin-cli credentials without a browser session.
                "name": "spi-realm-restapi-extension-scim-accept-admin-cli-login",
                "value": "true",
            },
            {
                "name": "spi-sticky-session-encoder-infinispan-should-attach-route",
                "value": "false",
            },
            {
                "name": "spi-theme-welcome-theme",
                "value": "scim",
            },
            {"name": "spi-login--provider", "value": "ol-freemarker"},
            # The jboss-logging event listener defaults successful-event
            # logging to DEBUG (only failures log at WARN), so successful
            # logins never reach our INFO-level server logs / Loki even with
            # realm events enabled. This raises just that listener's
            # success-event level to INFO so successful LOGIN and
            # IDENTITY_PROVIDER_LOGIN events become visible for dashboarding,
            # without touching any other logging category. This is
            # server-wide (applies to every realm on this Keycloak instance)
            # and increases log volume noticeably, since it now logs every
            # successful auth-related event, not just logins.
            {
                "name": "spi-events-listener--jboss-logging--success-level",
                "value": "info",
            },
            # 26.8 deprecates "Full scope allowed" and logs a WARN on every
            # token issuance for each client that has it on, which is every
            # client we manage. Silence that category until the clients move to
            # explicit scope mappings.
            {
                "name": (
                    "log-level-org.keycloak.protocol.oidc.endpoints"
                    ".TokenEndpoint.full-scope-allowed"
                ),
                "value": "error",
            },
        ],
        "tracing": tracing_config,
        "hostname": {
            "hostname": keycloak_domain,
        },
        "proxy": {
            "headers": "xforwarded",
        },
    },
    opts=ResourceOptions(
        # Alias the old v2alpha1 type so Pulumi matches the existing stack state
        # entry rather than deleting and recreating the Keycloak instance.
        # Both versions are served by the same CRD storage; this is a state
        # identity change only, not a resource replacement.
        aliases=[Alias(type_="kubernetes:k8s.keycloak.org/v2alpha1:Keycloak")],
        delete_before_replace=True,
        depends_on=[keycloak_resources, db_creds_secret],
    ),
)

# PodDisruptionBudget: ensures at least (replicas - 1) pods remain available
# during voluntary disruptions (node drain, cluster upgrades).  With 3 replicas
# this guarantees 2 serving pods at all times, which is also the minimum
# required for the embedded Infinispan cluster to avoid a topology-change 503.
keycloak_pdb = kubernetes.policy.v1.PodDisruptionBudget(
    f"{env_name}-keycloak-pdb",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=f"{keycloak_resource_name}-pdb",
        namespace=keycloak_namespace,
        labels=k8s_global_labels,
    ),
    spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
        max_unavailable=1,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={
                "app": "keycloak",
                "app.kubernetes.io/instance": keycloak_resource_name,
            },
        ),
    ),
    opts=ResourceOptions(
        depends_on=[keycloak_resource],
    ),
)

gateway_config = OLEKSGatewayConfig(
    cert_issuer="letsencrypt-production",
    cert_issuer_class="cluster-issuer",
    gateway_name="keycloak",
    labels=k8s_global_labels,
    namespace=keycloak_namespace,
    listeners=[
        OLEKSGatewayListenerConfig(
            name="https",
            hostname=keycloak_domain,
            port=8443,
            tls_mode="Terminate",
            certificate_secret_name=keycloak_tls_secret_name,
            certificate_secret_namespace=keycloak_namespace,
        ),
    ],
    routes=[
        OLEKSGatewayRouteConfig(
            backend_service_name=f"{keycloak_resource_name}-service",
            backend_service_namespace=keycloak_namespace,
            backend_service_port=8443,
            hostnames=[keycloak_domain],
            name="keycloak-https",
            listener_name="https",
            port=8443,
        )
    ],
)

gateway = OLEKSGateway(
    f"keycloak-gateway-{stack_info.env_suffix}",
    gateway_config=gateway_config,
    opts=ResourceOptions(
        depends_on=[keycloak_resource],
        delete_before_replace=True,
    ),
)

# Traefik >= 3.7.15 no longer infers HTTPS from the "https" port name, and the
# operator-owned Service has no appProtocol, so declare backend TLS explicitly.
# Keycloak serves the same Let's Encrypt cert as the gateway listener.
keycloak_backend_tls_policy = kubernetes.apiextensions.CustomResource(
    f"keycloak-backend-tls-policy-{stack_info.env_suffix}",
    api_version="gateway.networking.k8s.io/v1",
    kind="BackendTLSPolicy",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="keycloak-backend-tls",
        namespace=keycloak_namespace,
        labels=k8s_global_labels,
    ),
    spec={
        "targetRefs": [
            {
                "group": "",
                "kind": "Service",
                "name": f"{keycloak_resource_name}-service",
                "sectionName": "https",
            }
        ],
        "validation": {
            "hostname": keycloak_domain,
            "wellKnownCACertificates": "System",
        },
    },
    opts=ResourceOptions(depends_on=[keycloak_resource]),
)

# Vault KV2 mount definition
keycloak_server_vault_mount = vault.Mount(
    "keycloak-server-configuration-secrets-mount",
    path="secret-keycloak",
    type="kv-v2",
    options={"version": "2"},
    description="Storage of configuration credentials and secrets used by keycloak",
    opts=ResourceOptions(delete_before_replace=True),
)

keycloak_server_secrets = vault.generic.Secret(
    "keycloak-server-configuration-secrets",
    path=keycloak_server_vault_mount.path.apply("{}/keycloak-secrets".format),
    data_json=json.dumps(secrets),
)

export(
    "keycloak",
    {
        "rds_host": db_address,
        **(
            {"rds_replica_host": keycloak_db.db_replica.address}
            if keycloak_db_config.read_replica
            else {}
        ),
    },
)
