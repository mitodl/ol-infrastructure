"""Deploy the StarRocks application to the data EKS cluster."""

import base64
import hashlib
import json
import math
from pathlib import Path
from typing import Any, cast

import pulumi_command as command
import pulumi_kubernetes as kubernetes
import pulumi_vault
from pulumi import Config, InvokeOptions, Output, ResourceOptions, export
from pulumi_aws import ec2, iam, s3

from bridge.lib.versions import STARROCKS_CHART_VERSION, STARROCKS_VERSION
from ol_infrastructure.components.applications.eks import (
    OLEKSAuthBinding,
    OLEKSAuthBindingConfig,
)
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.components.services.apisix import (
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
)
from ol_infrastructure.components.services.apisix_gateway_api import (
    OLApisixHTTPRoute,
    OLApisixHTTPRouteConfig,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import (
    IAM_POLICY_VERSION,
    cross_environment_glue_denial,
    lint_iam_policy,
    query_engine_lake_access,
)
from ol_infrastructure.lib.k8s_keda import (
    PROMETHEUS_SERVER,
    create_webapp_prometheus_trigger_auth,
)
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
    require_stack_output_value,
)
from ol_infrastructure.lib.starrocks_audit_loader import (
    PLUGIN_MOUNT_DIR,
    PLUGIN_ZIP_NAME,
    UPSTREAM_ZIP,
    build_plugin_zip,
)
from ol_infrastructure.lib.vault import setup_vault_provider

_vault_provider = setup_vault_provider()
stack_info = parse_stack()
starrocks_config = Config("starrocks")

cluster_stack = make_stack_reference(projects.EKS, f"data.{stack_info.name}")
_kube_config_raw = require_stack_output_value(cluster_stack, "kube_config")
_kube_config: str = (
    json.dumps(_kube_config_raw)
    if isinstance(_kube_config_raw, dict)
    else _kube_config_raw
)
setup_k8s_provider(_kube_config)
stateful_workload_storage = require_stack_output_value(
    cluster_stack, "stateful_workload_storage"
)

# The FE/CN Helm chart below (starrocks_release) requires the StarRocks operator
# to already be running, or its initPassword hook silently no-ops against a
# nonexistent FE and the FE's root user is left permanently out of sync with the
# k8s secret (see incident 2026-07-17: substructure/aws/eks's operator release
# was installed 3 days after this chart, so initPassword never actually ran).
# Requiring this output fails preview/up hard, before any resources are touched,
# instead of letting the chart install race ahead of the operator.
eks_sub_stack = make_stack_reference(projects.EKS_SUB, f"data.{stack_info.name}")
require_stack_output_value(eks_sub_stack, "starrocks_operator_status")
use_io_optimized_nodes = stateful_workload_storage["use_io_optimized_nodes"]
starrocks_data_storage_class = stateful_workload_storage["storage_class"]

kms_stack = make_stack_reference(projects.KMS, stack_info.name)
s3_kms_key = kms_stack.require_output("kms_s3_data_analytics_key")

network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
data_vpc = network_stack.require_output("data_vpc")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
mit_learn_stack = make_stack_reference(projects.MIT_LEARN, stack_info.name)
concourse_stack = make_stack_reference(projects.CONCOURSE, stack_info.name)
applications_cluster_stack = make_stack_reference(
    projects.EKS, f"applications.{stack_info.name}"
)

starrocks_env = f"data-{stack_info.env_suffix}"
aws_config = AWSBase(tags={"OU": "data", "Environment": starrocks_env})

namespace = "starrocks"
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(namespace, ns)
)

k8s_app_labels = K8sAppLabels(
    application=Application.starrocks,
    product=Product.data,
    service=Services.starrocks,
    ou=BusinessUnit.data,
    source_repository="https://github.com/StarRocks/starrocks-kubernetes-operator",
    stack=stack_info,
)

io_optimized_node_selector = {"ol.mit.edu/io_optimized": "true"}
io_optimized_tolerations = [
    {
        "key": "ol.mit.edu/io-workload",
        "operator": "Equal",
        "value": "true",
        "effect": "NoSchedule",
    }
]
io_optimized_node_affinity = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {
                            "key": "ol.mit.edu/io_optimized",
                            "operator": "In",
                            "values": ["true"],
                        }
                    ]
                }
            ]
        }
    }
}

# Pin FE to the static, non-Karpenter-managed core nodegroup. FE's BDBJE
# metadata group only tolerates losing 1 of 3 replicas before quorum is at
# risk (see the FE PDB below), so it needs the most churn-resistant nodes
# available rather than the Karpenter spot/on-demand fleet that BE/CN use.
core_node_selector = {"ol.mit.edu/core_node": "true"}

# Incident 2026-07-30 (QA + prod): core nodes have no taint, so ordinary
# Deployments (Airbyte, Dagster, JupyterHub, etc.) land there freely and can
# fill a core node before an FE pod needs to reschedule onto it, leaving FE
# Pending indefinitely with no automatic recovery.
#
# A PriorityClass set in the FE spec (#5183) silently did nothing: the
# starrocksclusters.starrocks.com/v1 CRD's starRocksFeSpec has no
# priorityClassName field (still true in operator 1.11.8, upstream issue
# StarRocks/starrocks-kubernetes-operator#642), so the API server pruned it and
# FE kept running at priority 0. Incident 2026-08-05 (prod) was the result:
# fe-2 sat Pending for 5 days behind ~21 Dagster run pods on the only core node
# its anti-affinity rule allowed. The FE pods now get their priority from an
# admission policy instead (fe_priority_class below).
#
# Capacity is the other half: the core nodegroup runs
# one more node than there are FE replicas, and FE's cpu_request is sized to
# observed usage rather than the docs' sizing recommendation, so FE fits in the
# gaps left by other workloads. That headroom is per zone, not cluster-wide:
# each FE's meta/log PVCs are EBS volumes pinned to one AZ, and the core
# nodegroup normally runs one node per AZ, so a spare node in another zone
# cannot take a displaced FE (incident 2026-10-09, fe-0 in us-east-1b). CN is
# kept off core nodes for the
# same reason (see starrocksCnSpec). The CRD does support `tolerations`, so if
# capacity headroom proves insufficient the next step is a NoSchedule taint on
# the core nodegroup plus a matching toleration here.


def _starrocks_pod_anti_affinity(component: str, *, required: bool) -> dict[str, Any]:
    """Spread replicas of one StarRocks pod type across distinct nodes.

    Incident 2026-07-30 (data-QA): a single spot node reclaim took out 2 of 3
    FE replicas at once because nothing prevented the scheduler from
    co-locating them after eviction, dropping FE below BDBJE quorum. `component`
    must match the chart's `app.kubernetes.io/component` pod label (fe/be/cn).
    `required` is hard (blocks scheduling) for FE/BE, whose small fixed replica
    counts make co-location a quorum/redundancy risk. CN on the shared Karpenter
    fleet uses soft/preferred, since a hard constraint would force one node per
    CN replica even at max (10-20) replicas. CN on its dedicated node pool uses
    hard, because there each CN is sized to fill a node.
    """
    pod_affinity_term = {
        "labelSelector": {
            "matchExpressions": [
                {
                    "key": "app.kubernetes.io/component",
                    "operator": "In",
                    "values": [component],
                },
                {
                    "key": "app.starrocks.ownerreference/name",
                    "operator": "In",
                    "values": [f"{stack_info.env_prefix}-starrocks-{component}"],
                },
            ]
        },
        "topologyKey": "kubernetes.io/hostname",
    }
    if required:
        return {
            "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [pod_affinity_term]
            }
        }
    return {
        "podAntiAffinity": {
            "preferredDuringSchedulingIgnoredDuringExecution": [
                {"weight": 100, "podAffinityTerm": pod_affinity_term}
            ]
        }
    }


starrocks_root_password_secret_name = f"{stack_info.env_prefix}-starrocks-root-password"
starrocks_root_password_secret = kubernetes.core.v1.Secret(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-root-password-secret",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=starrocks_root_password_secret_name,
        namespace=namespace,
        labels=k8s_app_labels.model_dump(),
    ),
    string_data={"password": starrocks_config.require("root_password")},
)

# Configure Vault integration for OIDC credentials using OLEKSAuthBinding
starrocks_auth_binding = OLEKSAuthBinding(
    OLEKSAuthBindingConfig(
        application_name=f"starrocks-{stack_info.env_prefix}",
        namespace=namespace,
        stack_info=stack_info,
        aws_config=aws_config,
        vault_policy_path=Path(__file__).parent.joinpath("starrocks_policy.hcl"),
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        irsa_service_account_name="starrocks",
        # OLVaultK8SResources creates a SA named {application_name}-vault, so
        # this must match "starrocks-{env_prefix}-vault" for the Vault k8s auth
        # role to authorize the SA that VaultAuth actually presents.
        vault_sync_service_account_names=[f"starrocks-{stack_info.env_prefix}-vault"],
        k8s_labels=k8s_app_labels,
        # Pre-create the SA so the IRSA role-ARN annotation is present before the
        # StarRocks operator starts and assigns this SA to FE/CN/BE pods.
        create_irsa_service_account=True,
    )
)

# Create OIDC configuration secret if enabled
if starrocks_config.get_bool("oidc_enabled"):
    oidc_config_secret_name = f"{stack_info.env_prefix}-starrocks-oidc-config"
    oidc_config_secret_config = OLVaultK8SStaticSecretConfig(
        name="starrocks-oidc-config",
        namespace=namespace,
        dest_secret_labels=k8s_app_labels.model_dump(),
        dest_secret_name=oidc_config_secret_name,
        labels=k8s_app_labels.model_dump(),
        mount="secret-operations",
        mount_type="kv-v1",
        path="sso/starrocks",
        restart_target_kind="StatefulSet",
        restart_target_name=f"{stack_info.env_prefix}-starrocks-fe",
        templates={
            "OIDC_ISSUER_URL": '{{ get .Secrets "url" }}',
            "OIDC_CLIENT_ID": '{{ get .Secrets "client_id" }}',
            "OIDC_CLIENT_SECRET": '{{ get .Secrets "client_secret" }}',
            "OIDC_JWKS_URL": '{{ get .Secrets "url" }}/protocol/openid-connect/certs',
        },
        vaultauth=starrocks_auth_binding.vault_k8s_resources.auth_name,
    )
    oidc_config_secret = OLVaultK8SSecret(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-oidc-config-secret",
        oidc_config_secret_config,
        opts=ResourceOptions(
            delete_before_replace=True,
            parent=starrocks_auth_binding.vault_k8s_resources,
        ),
    )

# Iceberg catalog integration via AWS Glue
# When enabled, the IRSA role is granted the data-lake query-engine policy for each
# environment so that StarRocks FE/CN pods (which use the annotated "starrocks" service
# account) can call the Glue Data Catalog API and read Iceberg data from the
# corresponding S3 buckets.
#
# The role gets query-engine access to the same lakes the substructure stack
# registers catalogs for (query_engine_lake_access): its own, read/write, and
# QA's on production, read/write, for the QA mirror. QA must not get production's
# policy: the cross-environment denial below covers Glue only, so that policy left
# the QA role with Get/Put/DeleteObject on production's data lake buckets.
#
# The Iceberg external catalogs are created and maintained by the substructure stack
# (substructure/starrocks) using the pulumi-command local.Command resource.
_DATA_LAKE_STACK_NAMES = {"ci": "CI", "qa": "QA", "production": "Production"}
_DATA_LAKE_POLICY_OUTPUTS = {
    "write": "data_lake_query_engine_iam_policy_arn",
    "read": "data_lake_query_engine_read_only_iam_policy_arn",
}

if starrocks_config.get_bool("enable_data_lake_integration"):
    _dw_stacks = {}
    for _data_lake_env, _access in query_engine_lake_access(
        stack_info.env_suffix
    ).items():
        _data_lake_stack_name = _DATA_LAKE_STACK_NAMES[_data_lake_env]
        _dw_stacks[_data_lake_stack_name] = make_stack_reference(
            projects.DATA_WAREHOUSE, _data_lake_stack_name
        )
        iam.RolePolicyAttachment(
            f"starrocks-data-lake-policy-{stack_info.env_suffix}-{_data_lake_stack_name}",
            policy_arn=_dw_stacks[_data_lake_stack_name].require_output(
                _DATA_LAKE_POLICY_OUTPUTS[_access]
            ),
            role=starrocks_auth_binding.irsa_role.name,
            opts=ResourceOptions(parent=starrocks_auth_binding),
        )

    # The attachments above no longer hand a lower environment production's
    # catalog, but this Deny stays as defence in depth. The guard has to be scoped
    # to this role rather than folded into either policy above, since those are
    # shared across environments and a Deny in one of them also lands on the
    # production role and revokes production's access to its own catalog.
    #
    # It is attached as a managed policy, not an inline one: the Concourse deploy
    # role has iam:AttachRolePolicy but not iam:PutRolePolicy, so an inline policy
    # cannot be applied from CI. Gate on the helper rather than on the presence of
    # the stack output -- it is empty in production, where no such policy exists.
    if cross_environment_glue_denial(stack_info.env_suffix):
        iam.RolePolicyAttachment(
            f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-cross-environment-glue-denial",
            policy_arn=_dw_stacks[stack_info.name].require_output(
                "data_lake_cross_environment_glue_denial_policy_arn"
            ),
            role=starrocks_auth_binding.irsa_role.name,
            opts=ResourceOptions(parent=starrocks_auth_binding),
        )

# AWS Java SDK v1 (bundled with StarRocks 4.x) does not automatically resolve
# AWS_ROLE_ARN + AWS_WEB_IDENTITY_TOKEN_FILE env vars through the default credential
# chain when running inside the JVM. Passing them explicitly as JVM system properties
# via JAVA_TOOL_OPTIONS ensures WebIdentityTokenFileCredentialsProvider can resolve
# IRSA credentials for Glue metadata and S3 data-access calls.
irsa_jvm_opts: Output[str] | None = None
if starrocks_config.get_bool("enable_data_lake_integration"):
    irsa_jvm_opts = starrocks_auth_binding.irsa_role.arn.apply(
        lambda arn: (
            f"-Daws.roleArn={arn}"
            " -Daws.webIdentityTokenFile="
            "/var/run/secrets/eks.amazonaws.com/serviceaccount/token"
            " -Daws.roleSessionName=starrocks-glue"
        )
    )

# Shared-data (CN) mode requires an S3 bucket for persistent cluster state.
# The bucket name follows the pattern ol-starrocks-<env_prefix>-<env_suffix>,
# e.g. ol-starrocks-lakehouse-qa.
#
# The IRSA role already covers Glue + data-lake S3 (read); here we add a
# policy granting full read/write on the dedicated shared-data bucket so FE and
# CN pods can write tablet data, metadata snapshots, and compaction output
# without relying on the broader data-lake policy. It is a managed policy rather
# than an inline one for the same reason as the cross-environment Glue denial
# above: the Concourse deploy role cannot call iam:PutRolePolicy.
#
# Versioning is what makes the cluster snapshot restorable to more than one point
# in time. StarRocks keeps a single automated cluster snapshot and purges the
# previous one as soon as the next is taken (substructure/starrocks), so a mistake
# that is snapshotted over is unrecoverable from the cluster's own view. The
# purged meta image and the tablet files only it referenced survive here as
# noncurrent versions for this window. See docs/starrocks-restore-runbook.md.
SHARED_DATA_NONCURRENT_VERSION_DAYS = 14
# Spill to object storage (substructure/starrocks, spill_storage_volume) writes a
# query's intermediate results here once its CN's local spill directory is full,
# and deletes them when the query ends. The bucket is separate from the
# shared-data one because that one is versioned: every freed spill file would be
# kept as a noncurrent version for SHARED_DATA_NONCURRENT_VERSION_DAYS. Files a
# CN leaves behind when it dies mid-query expire after a day, past the default
# insert_timeout (4 hours) and query_timeout (300 s), which no stack overrides.
SPILL_OBJECT_EXPIRATION_DAYS = 1
aws_region = starrocks_config.get("aws_region") or "us-east-1"
shared_data_bucket: OLBucket | None = None
shared_data_bucket_name: str | None = None
spill_bucket: OLBucket | None = None
if starrocks_config.get_bool("use_cn"):
    shared_data_bucket_name = (
        f"ol-starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}"
    )
    spill_bucket_name = f"{shared_data_bucket_name}-spill"
    spill_bucket = OLBucket(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-spill-bucket",
        S3BucketConfig(
            tags=aws_config.tags,
            bucket_name=spill_bucket_name,
            server_side_encryption_enabled=True,
            kms_key_id=s3_kms_key["arn"],
            bucket_key_enabled=True,
            versioning_enabled=False,
            intelligent_tiering_enabled=False,
            abort_incomplete_mpu_days=SPILL_OBJECT_EXPIRATION_DAYS,
            lifecycle_rules=[
                s3.BucketLifecycleConfigurationRuleArgs(
                    id="expire-orphaned-spill",
                    status="Enabled",
                    filter=s3.BucketLifecycleConfigurationRuleFilterArgs(prefix=""),
                    expiration=s3.BucketLifecycleConfigurationRuleExpirationArgs(
                        days=SPILL_OBJECT_EXPIRATION_DAYS
                    ),
                )
            ],
        ),
        opts=ResourceOptions(parent=starrocks_auth_binding),
    )
    shared_data_bucket = OLBucket(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-shared-data-bucket",
        S3BucketConfig(
            tags=aws_config.tags,
            bucket_name=shared_data_bucket_name,
            server_side_encryption_enabled=True,
            kms_key_id=s3_kms_key["arn"],
            bucket_key_enabled=True,
            versioning_enabled=True,
            noncurrent_version_expiration_days=SHARED_DATA_NONCURRENT_VERSION_DAYS,
        ),
        opts=ResourceOptions(parent=starrocks_auth_binding),
    )
    shared_data_s3_policy_name = (
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-shared-data-s3"
    )
    shared_data_s3_policy = iam.Policy(
        f"{shared_data_s3_policy_name}-managed-policy",
        name=shared_data_s3_policy_name,
        path="/ol-infrastructure/starrocks/",
        description=(
            "Read/write on the StarRocks shared-data and spill buckets for the"
            " FE and CN IRSA role."
        ),
        policy=s3_kms_key["arn"].apply(
            lambda kms_arn: json.dumps(
                lint_iam_policy(
                    {
                        "Version": IAM_POLICY_VERSION,
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "s3:GetObject",
                                    "s3:PutObject",
                                    "s3:DeleteObject",
                                    "s3:AbortMultipartUpload",
                                ],
                                "Resource": [
                                    f"arn:aws:s3:::{shared_data_bucket_name}/*",
                                    f"arn:aws:s3:::{spill_bucket_name}/*",
                                ],
                            },
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "s3:ListBucket",
                                    "s3:GetBucketLocation",
                                ],
                                "Resource": [
                                    f"arn:aws:s3:::{shared_data_bucket_name}",
                                    f"arn:aws:s3:::{spill_bucket_name}",
                                ],
                            },
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "kms:GenerateDataKey",
                                    "kms:Decrypt",
                                ],
                                "Resource": kms_arn,
                            },
                        ],
                    }
                )
            )
        ),
        tags=aws_config.tags,
        opts=ResourceOptions(parent=starrocks_auth_binding),
    )
    iam.RolePolicyAttachment(
        f"{shared_data_s3_policy_name}-policy-attachment",
        policy_arn=shared_data_s3_policy.arn,
        role=starrocks_auth_binding.irsa_role.name,
        opts=ResourceOptions(parent=starrocks_auth_binding),
    )

if starrocks_config.get_bool("use_be") and starrocks_config.get_bool("use_cn"):
    msg = (
        "StarRocks can be deployed in either shared-nothing (BE) or shared-storage (CN)"
        " mode, but not both simultaneously."
    )
    raise ValueError(msg)

if not starrocks_config.get_bool("use_be") and not starrocks_config.get_bool("use_cn"):
    msg = (
        "StarRocks can be deployed in either shared-nothing (BE) or shared-storage (CN)"
        " mode. At least one must be specified."
    )
    raise ValueError(msg)

# SSL for client connections to the FE MySQL port (9030).
#
# Requires StarRocks >= 3.4.1. When enabled:
#   - cert-manager adds a PKCS12 keystore to the TLS secret.
#   - FE pods mount the secret and configure fe.conf with the keystore path/password.
#   - Set ssl_force_secure_transport=true only after every client uses TLS, as it
#     rejects plain-text connections (Vault's connection URL uses tls=skip-verify).
# The operator's own connection to FE is covered by its feSslMode chart value
# (starrocks:operator_fe_ssl_mode in substructure/aws/eks), not by anything here.
ssl_enabled = starrocks_config.get_bool("ssl_enabled") or False
ssl_force_secure_transport = (
    starrocks_config.get_bool("ssl_force_secure_transport") or False
)
# Defined here (rather than alongside OLCertManagerCert) so the SSL FE spec block and
# the cert-manager call below can both reference the same secret name.
starrocks_tls_secret_name = f"{stack_info.env_prefix}-starrocks-tls-secret"

ssl_keystore_password_secret: kubernetes.core.v1.Secret | None = None
ssl_keystore_password: Output[str] | None = None
ssl_keystore_password_secret_name: str | None = None


def _require_nonblank_keystore_password(password: str) -> str:
    if not password.strip():
        msg = "starrocks:ssl_keystore_password must not be empty or whitespace-only"
        raise ValueError(msg)
    return password


if ssl_enabled:
    ssl_keystore_password = starrocks_config.require_secret("ssl_keystore_password")
    ssl_keystore_password_secret_name = (
        f"{stack_info.env_prefix}-starrocks-ssl-keystore-password"
    )
    ssl_keystore_password_secret = kubernetes.core.v1.Secret(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-ssl-keystore-password-secret",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=ssl_keystore_password_secret_name,
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        string_data={
            "password": ssl_keystore_password.apply(_require_nonblank_keystore_password)
        },
    )

# Ref: https://github.com/StarRocks/starrocks-kubernetes-operator/blob/main/helm-charts/charts/kube-starrocks/charts/starrocks/values.yaml
fe_config = starrocks_config.get_object("fe_config") or {}
# The FE's preStop hook (stop_fe.sh -g) makes it close idle connections and wait
# this long for running statements before it exits. An INSERT that outlasts it dies
# with the FE, and raising it wouldn't carry a build across: the idle connections
# of dbt's other threads close at once. The hook waits for the FE process, whose exit
# ends the container, so kubelet logs FailedPreStopHook for a clean exit too. Read
# fe.log instead: "handle graceful exit successfully" or "graceful exit timeout". An
# FE whose exit would leave less than a majority of followers alive (CI's single FE,
# or one of three with another down) skips all this and exits at once, logging "can
# only exit forcefully".
fe_graceful_exit_seconds: int = fe_config.get("graceful_exit_seconds", 60)
# StarRocks says to upgrade the CNs (or BEs) before the FEs, but the operator syncs
# the FE first and one STARROCKS_VERSION feeds both. For a minor upgrade, set
# starrocks:fe_version to the running version so STARROCKS_VERSION moves only the
# CNs, then remove it to upgrade the FEs.
fe_version: str = starrocks_config.get("fe_version") or STARROCKS_VERSION
starrocks_cluster_name = f"{stack_info.env_prefix}-starrocks"
# The operator names the FE ClusterIP Service after the cluster.
fe_service_name = f"{starrocks_cluster_name}-fe-service"
starrocks_values: dict[str, Any] = {
    "nameOverride": starrocks_cluster_name,
    "initPassword": {
        "enabled": True,
        "passwordSecret": starrocks_root_password_secret_name,
    },
    "timeZone": "UTC",
    "metrics": {
        "serviceMonitor": {
            "enabled": False,
        },
    },
    "starrocksCluster": {
        "enabledBe": starrocks_config.get_bool("use_be"),
        "enabledCn": starrocks_config.get_bool("use_cn"),
    },
    "starrocksFESpec": {
        "replicas": fe_config.get("replicas", 3),
        "image": {"tag": fe_version},
        "serviceAccount": "starrocks",
        "runAsNonRoot": True,
        "nodeSelector": core_node_selector,
        "affinity": _starrocks_pod_anti_affinity("fe", required=True),
        # A minute past the FE's own limit, for the rest of the shutdown.
        "terminationGracePeriodSeconds": fe_graceful_exit_seconds + 60,
        "service": {
            "type": "ClusterIP",
        },
        # The operator sets failureThreshold = <seconds> / periodSeconds (5s).
        # FE startup involves two slow phases that block the HTTP health endpoint:
        # BDB/BDBJE catalog replay and starmgr loadMeta (the second only runs on
        # the leader). Either can block the HTTP server for 30-120+ seconds.
        # 120s liveness tolerance prevents spurious kills during these phases.
        # See startupProbeFailureSeconds below for the startup-phase tolerance.
        "livenessProbeFailureSeconds": fe_config.get(
            "liveness_probe_failure_seconds", 120
        ),
        "resources": {
            "requests": {
                # StarRocks recommends 8 CPU cores and 16 GB RAM per FE node,
                # but that is a sizing recommendation, not a reservation: FE's
                # observed 7-day peak is ~150m. Requesting the full 8 cores
                # reserved ~50x actual usage and made FE nearly unplaceable on
                # the shared core nodegroup (incident 2026-08-05). Request to
                # observed usage, burst to the recommendation via the limit.
                # Ref: https://docs.starrocks.io/docs/deployment/plan_cluster/
                "cpu": fe_config.get("cpu_request", "1000m"),
                "memory": fe_config.get("memory_request", "16Gi"),
            },
            "limits": {
                "cpu": fe_config.get("cpu_limit", "8000m"),
                "memory": fe_config.get("memory_limit", "16Gi"),
            },
        },
        "storageSpec": {
            "name": f"{stack_info.env_prefix}-fe-storage",
            "storageClassName": "ebs-gp3-sc",
            "storageSize": fe_config.get("storage", "100Gi"),
            "logStorageSize": fe_config.get("log_storage", "100Gi"),
        },
        # After extended downtime, FE must replay accumulated starmgr BDB journals
        # before it can serve traffic. The default 300s startup probe is too short
        # when replaying several days of journals. 7200s (2 hours) is sufficient
        # headroom for even multi-day recovery scenarios.
        "startupProbeFailureSeconds": fe_config.get(
            "startup_probe_failure_seconds", 7200
        ),
        **(
            {"feEnvVars": [{"name": "JAVA_TOOL_OPTIONS", "value": irsa_jvm_opts}]}
            if irsa_jvm_opts is not None
            else {}
        ),
    },
}

# Incidents 2026-07-22 (prod) and 2026-07-30 (QA): Karpenter voluntarily
# consolidating or losing the spot node under an FE pod repeatedly dropped the
# StatefulSet below full replica count for 10+ minutes (EBS detach/reattach is
# slow) and, in the QA case, co-located 2 of 3 FE replicas on the single
# replacement node. FE only tolerates losing 1 of 3 replicas before BDBJE
# quorum is at risk. `core_node_selector` above moves FE off the Karpenter
# fleet entirely (all environments, not just prod), which supersedes the
# prod-only `karpenter.sh/do-not-disrupt` annotation previously used here —
# that annotation only affects Karpenter-owned nodes, and FE no longer runs on
# any.

# Placeholder ConfigMap for the file-based group provider managed by the substructure
# stack (substructure/starrocks keycloak_group_sync.py).  Created here so the FE pods
# have the volume available at startup; the substructure stack populates groups.txt
# via kubectl apply after each pulumi up.  ignore_changes=["data"] prevents this stack
# from overwriting the substructure-managed content on subsequent runs.
if starrocks_config.get_bool("oidc_enabled"):
    _oidc_group_cm_name = f"{stack_info.env_prefix}-starrocks-oidc-groups"
    kubernetes.core.v1.ConfigMap(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-oidc-groups-cm",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=_oidc_group_cm_name,
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        data={"groups.txt": ""},
        opts=ResourceOptions(ignore_changes=["data"]),
    )
    _fe_oidc_spec = cast(dict[str, Any], starrocks_values["starrocksFESpec"])
    _fe_oidc_spec["configMaps"] = [
        {"name": _oidc_group_cm_name, "mountPath": "/opt/starrocks/fe/conf/groups"}
    ]

# Gravitino's certificate comes from a CA local to the gravitino namespace, and
# only the governed catalog's Iceberg REST client trusts it. The entrypoint
# compiles files/CaFileTLSConfigurer.java into fe/lib. Named in the catalog's
# rest.client.tls.configurer-impl (substructure/starrocks), it gives that one
# HTTP client the JDK's CAs plus the Gravitino CA (the client also fetches the
# catalog's token from Keycloak). The rest of the FE JVM (Keycloak JWKS, STS,
# Glue, S3) trusts only the JDK's CAs. The CA has no name constraints, and Java
# PKIX ignores them on a trust anchor anyway, so trusting it JVM-wide would let
# its key holder impersonate any of those hosts to the FE.
#
# The class is compiled at container start because the FE image carries a JDK
# and fe/lib is owned by the FE user, so a changed class reaches the FE only
# when its pods restart. The CA file is read each time the catalog's REST
# client is built (FE start or ALTER CATALOG).
gravitino_catalog_enabled = (
    starrocks_config.get_bool("gravitino_catalog_enabled") or False
)
GRAVITINO_CA_MOUNT_PATH = "/etc/starrocks/gravitino-ca"
ICEBERG_TLS_SOURCE_MOUNT_PATH = "/etc/starrocks/iceberg-tls"
ICEBERG_TLS_SOURCE_FILE = "CaFileTLSConfigurer.java"
ICEBERG_TLS_CONFIGURER = "edu.mit.ol.iceberg.CaFileTLSConfigurer"
# start_fe.sh puts every jar in fe/lib on the classpath, and Iceberg's HTTPClient
# loads the configurer through its own classloader, which is that one.
ICEBERG_TLS_JAR = "/opt/starrocks/fe/lib/ol-iceberg-tls.jar"
gravitino_fe_configmaps: list[kubernetes.core.v1.ConfigMap] = []
if gravitino_catalog_enabled:
    gravitino_stack = make_stack_reference(projects.GRAVITINO_APP, stack_info.name)
    _gravitino = gravitino_stack.require_output("gravitino")
    # Only ca.crt leaves the cluster. The CA Secret also holds the key that signs
    # the reconciler's mTLS client certificate, and an invoke leaves nothing in
    # state, so the certificate in the ConfigMap is all this stack records. The
    # gravitino stack names the CA Certificate after its Secret. The read goes
    # through a variable, not a pipe, because /bin/sh has no pipefail and an
    # empty read must not become an empty trust anchor.
    _gravitino_ca_pem = command.local.run_output(
        command=(
            "_kf=$(mktemp)"
            ' && printf \'%s\' "$KUBECONFIG_CONTENT" > "$_kf"'
            ' && export KUBECONFIG="$_kf"'
            ' && kubectl wait -n "$CA_NAMESPACE" --for=condition=Ready'
            ' "certificate/$CA_SECRET_NAME" --timeout=120s >/dev/null'
            ' && _ca=$(kubectl -n "$CA_NAMESPACE" get secret "$CA_SECRET_NAME"'
            " -o jsonpath='{.data.ca\\.crt}')"
            ' && test -n "$_ca"'
            " && printf '%s' \"$_ca\" | base64 -d"
            '; _rc=$?; rm -f "$_kf"; exit $_rc'
        ),
        environment={
            "KUBECONFIG_CONTENT": _kube_config,
            "CA_NAMESPACE": _gravitino["namespace"],
            "CA_SECRET_NAME": _gravitino["ca_secret_name"],
        },
        logging=command.local.Logging.STDERR,
    ).stdout
    _gravitino_ca_cm_name = f"{stack_info.env_prefix}-starrocks-gravitino-ca"
    gravitino_ca_configmap = kubernetes.core.v1.ConfigMap(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-gravitino-ca-cm",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=_gravitino_ca_cm_name,
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        data={"ca.crt": Output.unsecret(_gravitino_ca_pem)},
    )
    _iceberg_tls_cm_name = f"{stack_info.env_prefix}-starrocks-iceberg-tls"
    iceberg_tls_configmap = kubernetes.core.v1.ConfigMap(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-iceberg-tls-cm",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=_iceberg_tls_cm_name,
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        data={
            ICEBERG_TLS_SOURCE_FILE: Path(__file__)
            .parent.joinpath("files", ICEBERG_TLS_SOURCE_FILE)
            .read_text()
        },
    )
    gravitino_fe_configmaps = [gravitino_ca_configmap, iceberg_tls_configmap]
    _fe_trust_spec = cast(dict[str, Any], starrocks_values["starrocksFESpec"])
    _fe_trust_spec["configMaps"] = [
        *_fe_trust_spec.get("configMaps", []),
        {"name": _gravitino_ca_cm_name, "mountPath": GRAVITINO_CA_MOUNT_PATH},
        {"name": _iceberg_tls_cm_name, "mountPath": ICEBERG_TLS_SOURCE_MOUNT_PATH},
    ]
    # The FE image has to ship a JDK (javac and jar in $JAVA_HOME/bin) and an
    # iceberg-core with rest.auth.TLSConfigurer in fe/lib, as 4.1.7 does. On an
    # image without them the FE container exits here, before the FE starts.
    # -proc:none keeps annotation processors that ship in fe/lib from running.
    _fe_trust_spec["entrypoint"] = {
        "script": (
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            "_classes=$(mktemp -d)\n"
            '"$JAVA_HOME/bin/javac" -proc:none --release 17'
            " -cp '/opt/starrocks/fe/lib/*'"
            ' -d "$_classes"'
            f" {ICEBERG_TLS_SOURCE_MOUNT_PATH}/{ICEBERG_TLS_SOURCE_FILE}\n"
            f'"$JAVA_HOME/bin/jar" cf {ICEBERG_TLS_JAR} -C "$_classes" .\n'
            'rm -rf "$_classes"\n'
            'exec /opt/starrocks/fe_entrypoint.sh "$FE_SERVICE_NAME"\n'
        )
    }

if starrocks_config.get_bool("use_be"):
    # Shared-nothing configuration
    be_config = starrocks_config.get_object("be_config") or {}
    starrocks_values["starrocksBeSpec"] = {
        "replicas": be_config.get("replicas", 3),
        "imagePullPolicy": "IfNotPresent",
        "image": {"tag": STARROCKS_VERSION},
        "serviceAccount": "starrocks",
        "runAsNonRoot": True,
        "affinity": _starrocks_pod_anti_affinity("be", required=True),
        "resources": {
            "requests": {
                # StarRocks recommends 16 CPU cores and 64 GB RAM per BE node.
                # 32Gi is used as a practical minimum; increase for large datasets.
                # Ref: https://docs.starrocks.io/docs/deployment/plan_cluster/
                "cpu": be_config.get("cpu_request", "16000m"),
                "memory": be_config.get("memory_request", "32Gi"),
            },
            "limits": {
                "cpu": be_config.get(
                    "cpu_limit", be_config.get("cpu_request", "16000m")
                ),
                "memory": be_config.get("memory_limit", "32Gi"),
            },
        },
        "storageSpec": {
            "name": f"{stack_info.env_prefix}-be-storage",
            "storageClassName": starrocks_data_storage_class,
            "storageSize": be_config.get("storage", "1Ti"),
            "logStorageSize": be_config.get("log_storage", "100Gi"),
        },
        **(
            {"beEnvVars": [{"name": "JAVA_TOOL_OPTIONS", "value": irsa_jvm_opts}]}
            if irsa_jvm_opts is not None
            else {}
        ),
    }
    if use_io_optimized_nodes:
        starrocks_be_spec = cast(dict[str, Any], starrocks_values["starrocksBeSpec"])
        starrocks_be_spec["nodeSelector"] = io_optimized_node_selector
        starrocks_be_spec["tolerations"] = io_optimized_tolerations
        # Merge, not overwrite: podAntiAffinity (spread replicas across hosts)
        # and nodeAffinity (require io-optimized hosts) are independent keys.
        starrocks_be_spec["affinity"] = {
            **starrocks_be_spec["affinity"],
            **io_optimized_node_affinity,
        }

# starrocksCnSpec.config from the chart's values.yaml (5 lines in 1.11.8).
STARROCKS_CHART_CN_CONF = (
    "sys_log_level = INFO",
    "thrift_port = 9060",
    "webserver_port = 8040",
    "heartbeat_service_port = 9050",
    "brpc_port = 8060",
)
# The CPU limit sits above the request, so one heavy query can push average
# utilization past target on its own. New CNs do not help a query already
# running and start with a cold cache, so only scale out on load sustained
# across the window.
CN_SCALE_UP_STABILIZATION_SECONDS = 300
CN_CPU_TARGET_UTILIZATION_PERCENT = 80

if starrocks_config.get_bool("use_cn"):
    # shared storage configuration
    cn_config = starrocks_config.get_object("cn_config") or {}
    # Lines appended to the chart's cn.conf. Setting starrocksCnSpec.config
    # replaces the chart's file, so it is only set when there is something to
    # add.
    cn_conf_extra: list[str] = []
    if cn_config.get("dedicated_nodepool", False):
        # The starrocks-cn Karpenter NodePool (substructure/aws/eks, config
        # starrocks:cn_nodepool) is on-demand, tainted, and puts the node's
        # instance-store NVMe under its ephemeral storage. One CN per node:
        # the pod is sized to fill the node, and the required anti-affinity
        # keeps a node loss to one CN. The emptyDirs move datacache (under
        # storage_root_path) and spill off the container layer and onto that
        # NVMe.
        cn_scheduling: dict[str, Any] = {
            "nodeSelector": {"ol.mit.edu/starrocks_cn": "true"},
            "tolerations": [
                {
                    "key": "ol.mit.edu/starrocks_cn",
                    "operator": "Equal",
                    "value": "true",
                    "effect": "NoSchedule",
                }
            ],
            "affinity": _starrocks_pod_anti_affinity("cn", required=True),
            "emptyDirs": [
                {"name": "cn-storage", "mountPath": "/opt/starrocks/cn/storage"},
                {"name": "cn-spill", "mountPath": "/opt/starrocks/cn/spill"},
            ],
        }
        # The local disk quotas. Both are fractions of the NVMe filesystem,
        # which the cache and spill directories share, and they sum to 0.8 so
        # kubelet's 10% nodefs.available eviction threshold is never reached.
        # Auto-adjust is off so the cache keeps a fixed share instead of
        # filling the disk and shrinking only once usage reaches
        # disk_high_level (90%).
        cn_conf_extra.extend(
            (
                "enable_datacache_disk_auto_adjust = false",
                f"datacache_disk_size = {cn_config['datacache_disk_size']}",
                f"spill_max_dir_bytes_ratio = {cn_config['spill_max_dir_bytes_ratio']}",
            )
        )
    else:
        cn_scheduling = {
            # Incident 2026-10-09 (prod): with no node constraint, both CN pods
            # landed on core nodes, and cn-1 took 16Gi on the only core node in
            # fe-0's EBS zone. fe-0 sat Pending for days. CN is stateless, so
            # keep it on the Karpenter fleet and leave core capacity for FE.
            "affinity": {
                **_starrocks_pod_anti_affinity("cn", required=False),
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "ol.mit.edu/core_node",
                                        "operator": "NotIn",
                                        "values": ["true"],
                                    }
                                ]
                            }
                        ]
                    }
                },
            },
        }
    # The operator's preStop runs `stop_cn.sh -g`, and on SIGTERM the CN waits
    # for its running fragments for loop_count_wait_fragments_finish x 10 s
    # (default 2, so 20 s) before it exits, whatever the pod's grace period.
    # Raising terminationGracePeriodSeconds alone does not let a batch query
    # finish (ExecEnv::_wait_for_fragments_finish, StarRocks 4.1.7).
    # graceful_exit_wait_for_frontend_heartbeat keeps the CN up until the FE
    # has seen it shutting down, so the FE stops planning new fragments onto
    # it. The grace period adds a minute for the rest of the shutdown.
    cn_graceful_exit_seconds = cn_config.get("graceful_exit_seconds")
    if cn_graceful_exit_seconds:
        cn_conf_extra.extend(
            (
                "loop_count_wait_fragments_finish = "
                f"{math.ceil(cn_graceful_exit_seconds / 10)}",
                "graceful_exit_wait_for_frontend_heartbeat = true",
            )
        )
    # A KEDA ScaledObject (below) scales the CN when cn_config sets keda. Its
    # HPA and the operator's would fight over the same scale subresource, so
    # the operator's autoScalingPolicy is left out. The values leave out
    # replicas either way: the HPA writes spec.starRocksCnSpec.replicas, and a
    # field absent from both the old and the new release manifest is not
    # touched by Helm's upgrade patch.
    cn_keda_config = cn_config.get("keda")
    starrocks_values["starrocksCnSpec"] = {
        "imagePullPolicy": "IfNotPresent",
        "image": {"tag": STARROCKS_VERSION},
        "serviceAccount": "starrocks",
        "runAsNonRoot": True,
        **cn_scheduling,
        **(
            {"config": "\n".join((*STARROCKS_CHART_CN_CONF, *cn_conf_extra))}
            if cn_conf_extra
            else {}
        ),
        **(
            {"terminationGracePeriodSeconds": cn_graceful_exit_seconds + 60}
            if cn_graceful_exit_seconds
            else {}
        ),
        "resources": {
            "requests": {
                # StarRocks recommends 16 CPU cores and 64 GB RAM per CN node.
                # 32Gi is the default; stacks set their own size from measured usage.
                # Ref: https://docs.starrocks.io/docs/deployment/plan_cluster/
                "cpu": cn_config.get("cpu_request", "16000m"),
                "memory": cn_config.get("memory_request", "32Gi"),
            },
            "limits": {
                "cpu": cn_config.get(
                    "cpu_limit", cn_config.get("cpu_request", "16000m")
                ),
                "memory": cn_config.get("memory_limit", "32Gi"),
            },
        },
        **(
            {}
            if cn_keda_config
            else {
                "autoScalingPolicy": {
                    "minReplicas": cn_config.get("min_replicas", 1),
                    "maxReplicas": cn_config.get("max_replicas", 10),
                    "hpaPolicy": {
                        "behavior": {
                            "scaleUp": {
                                "stabilizationWindowSeconds": cn_config.get(
                                    "scale_up_stabilization_seconds",
                                    CN_SCALE_UP_STABILIZATION_SECONDS,
                                ),
                            },
                        },
                        "metrics": [
                            {
                                "type": "Resource",
                                "resource": {
                                    "name": "cpu",
                                    "target": {
                                        "type": "Utilization",
                                        "averageUtilization": cn_config.get(
                                            "cpu_target_utilization_percentage",
                                            CN_CPU_TARGET_UTILIZATION_PERCENT,
                                        ),
                                    },
                                },
                            },
                        ],
                    },
                }
            }
        ),
        # CN registration requires the starmgr to have a stable leader after FE
        # recovery. With extended FE downtime, starmgr journal replay takes time,
        # during which ADD COMPUTE NODE commands fail. 7200s gives CN enough
        # time to succeed once the starmgr settles. Configurable via
        # cn_config:startup_probe_failure_seconds.
        "startupProbeFailureSeconds": cn_config.get(
            "startup_probe_failure_seconds", 7200
        ),
        **(
            {"cnEnvVars": [{"name": "JAVA_TOOL_OPTIONS", "value": irsa_jvm_opts}]}
            if irsa_jvm_opts is not None
            else {}
        ),
    }

# When SSL or CN shared-data mode is active we must supply a complete fe.conf
# because setting starrocksFESpec.config replaces the chart's default fe.conf
# entirely.  The base config below is sourced from the starrocks Helm chart
# defaults and must be reviewed whenever STARROCKS_CHART_VERSION is bumped.
# Ref: starrocks/values.yaml starrocksFESpec.config in the operator Helm chart.
# Reviewed for 1.11.6: the only diff from 1.11.5 is an unrelated
# externalTrafficPolicy service field; the fe.conf config block is unchanged.
# Reviewed for 1.11.7: the only diff from 1.11.6 is unrelated csiVolumes
# support (CSI ephemeral inline volumes); the fe.conf config block is
# byte-identical.
# Reviewed for 1.11.8: the starrocks subchart changed only its Chart.yaml
# version; values.yaml and the fe.conf config block are unchanged.
# STARROCKS_CHART_CN_CONF above copies starrocksCnSpec.config from the same
# values.yaml, so review it on a chart bump too. The cn.conf built from it sets
# neither storage_root_path nor spill_local_storage_dir: the CN defaults
# them to ${STARROCKS_HOME}/storage and /spill, which a running CN reports as
# /opt/starrocks/cn/storage and /opt/starrocks/cn/spill, the emptyDir mounts.
#
# fe.conf is rendered into a ConfigMap, which the shared cluster readonly role
# can read, so no secret value goes into it. The FE's config loader
# (ConfigBase.replacedByEnv) replaces ${NAME} in any property value with the
# environment variable of that name and refuses to start when it is unset, so
# the keystore password and the OAuth2 client secret are written as references
# to the env vars below, which feEnvVars fills from Kubernetes Secrets.
FE_ENV_KEYSTORE_CREDENTIAL = "FE_SSL_KEYSTORE_PASSWORD"
FE_ENV_OAUTH2_CREDENTIAL = "FE_OAUTH2_CLIENT_SECRET"
if (
    ssl_enabled
    or starrocks_config.get_bool("use_cn")
    or starrocks_config.get_bool("use_be")
) and (STARROCKS_CHART_VERSION not in ("1.11.6", "1.11.7", "1.11.8")):
    msg = (
        f"_FE_CONFIG_BASE and the dedicated-nodepool cn.conf were sourced from"
        f" chart 1.11.6-1.11.8; review defaults"
        f" for {STARROCKS_CHART_VERSION} before deploying with SSL, CN, or BE"
        f" enabled"
    )
    raise ValueError(msg)
# Set JVM heap to 87.5 % of the container memory limit to leave headroom for
# off-heap allocations (metaspace, code cache, direct buffers, GC overhead).
# Configurable via starrocks:fe_config:jvm_heap_mb so operators can tune it
# when the container memory limit is changed in the stack YAML.
_fe_memory_limit_gi = int(str(fe_config.get("memory_limit", "16Gi")).rstrip("Gi"))
# Target 75% of the container memory limit for the JVM heap.  The FE process
# uses ~1.5-2 GiB of non-heap memory (JVM metaspace, direct buffers, native
# threads) on top of the heap.  87.5% left only ~2 GiB headroom, causing OOM
# kills when GC pressure pushed total RSS above the container limit.
# Ref: https://docs.starrocks.io/docs/faq/fe_mem_faq/
fe_jvm_heap_mb: int = fe_config.get(
    "jvm_heap_mb", int(_fe_memory_limit_gi * 1024 * 0.75)
)
# background_refresh_metadata_enable instructs the FE to continuously sync
# all external catalog (Iceberg/Glue) metadata in the background so that
# tables added or modified in Glue are visible to StarRocks without a manual
# REFRESH CATALOG command.  1 hour is acceptable for dbt workloads — dbt
# triggers explicit REFRESH CATALOG before model runs, so the background
# interval only matters for ad-hoc queries.  10 minutes was too aggressive:
# it causes periodic CPU spikes on the FE leader while the GC is also
# competing for CPU cores.  Configurable via
# starrocks:fe_config:background_refresh_metadata_interval_ms.
fe_background_refresh_interval_ms: int = fe_config.get(
    "background_refresh_metadata_interval_ms", 3_600_000
)
# tablet_create_timeout_second is the FE-to-CN/BE tablet creation RPC deadline.
# StarRocks default (10 s) can be exceeded when CN pods are cold-starting or
# under memory pressure.
# Configurable via starrocks:fe_config:tablet_create_timeout_second.
# 300s gives the CN task queue up to 5 minutes to process a tablet create
# task after FE-rolling-restart-induced queue saturation. The StarRocks default
# (10s) and our previous value (60s) were both too short — queue wait times
# reach 259s when a single CN has accumulated stale tasks from an FE restart.
fe_tablet_create_timeout_second: int = fe_config.get(
    "tablet_create_timeout_second", 300
)
FE_ENABLE_QUERY_QUEUE_V2 = False
_FE_CONFIG_BASE = (
    "LOG_DIR = ${STARROCKS_HOME}/log\n"
    'DATE = "$(date +%Y%m%d-%H%M%S)"\n'
    # ZGC is used instead of G1GC. G1GC runs long concurrent mark cycles that
    # compete with the FE application threads for CPU cores, which on an 8-core
    # pod can saturate all cores and make the FE's HTTP server miss the 1s
    # liveness probe timeout. ZGC performs essentially all GC work concurrently
    # with sub-millisecond stop-the-world pauses (independent of heap size),
    # keeping CPU available for query planning and Thrift RPC handling.
    # -Xms=Xmx pre-allocates heap at startup to avoid resize churn during init.
    f'JAVA_OPTS="-Dlog4j2.formatMsgNoLookups=true'
    f" -Xms{fe_jvm_heap_mb}m -Xmx{fe_jvm_heap_mb}m"
    ' -XX:+UseZGC -Xlog:gc*:${LOG_DIR}/fe.gc.log.$DATE:time"\n'
    "http_port = 8030\n"
    "rpc_port = 9020\n"
    "query_port = 9030\n"
    "edit_log_port = 9010\n"
    "mysql_service_nio_enabled = true\n"
    "sys_log_level = INFO\n"
    "min_graceful_exit_time_second = 25\n"
    f"max_graceful_exit_time_second = {fe_graceful_exit_seconds}\n"
    f"tablet_create_timeout_second = {fe_tablet_create_timeout_second}\n"
    "background_refresh_metadata_enable = true\n"
    "background_refresh_metadata_interval_millis"
    f" = {fe_background_refresh_interval_ms}\n"
    # The claim a login name is compared with. These FE-level values are what a
    # user created with an explicit auth plugin is checked against (it skips the
    # security integrations), so they have to name the same claim the
    # integrations do. StarRocks user names are the starrocks_username claim
    # (the Keycloak user id); with preferred_username here, which is an email address in
    # this realm, `CREATE USER 'tmacey' IDENTIFIED WITH authentication_jwt` was
    # refused with "Login name tmacey is not matched to user tmacey@mit.edu".
    "oauth2_principal_field = starrocks_username\n"
    "jwt_principal_field = starrocks_username\n"
    # Query queue v1. 4.1 defaults to v2, whose SlotSelectionStrategyV2 admits
    # every group from one cluster-wide slot pool, so a queue there holds
    # interactive queries behind batch ones. v1 (DefaultSlotSelectionStrategy)
    # queues each resource group against its own concurrency_limit, which is
    # what substructure/starrocks configures. The setting is read once when the
    # FE builds its SlotTracker and is not mutable (ADMIN SET FRONTEND CONFIG
    # refuses it), so it lives here and takes an FE restart.
    f"enable_query_queue_v2 = {str(FE_ENABLE_QUERY_QUEUE_V2).lower()}\n"
)


def _build_fe_config(  # noqa: PLR0913
    ssl: bool,  # noqa: FBT001
    force_str: str,
    bucket_name: str | None,
    oidc_issuer_url: str | None = None,
    oidc_client_id: str | None = None,
    oidc_redirect_url: str | None = None,
) -> str:
    """Assemble a complete fe.conf from optional SSL, shared-data, and OIDC sections.

    Both sections are optional and can be combined.  When neither is active the
    caller should not set starrocksFESpec.config at all (chart defaults apply).

    run_mode is always set explicitly:
      - shared_data  when use_cn=true  (CN nodes, S3-backed tablet storage)
      - shared_nothing when use_be=true (BE nodes, local disk storage)
    This prevents silent run_mode mismatches if existing FE meta was created
    under a different mode — StarRocks aborts on startup when run_mode in
    fe.conf disagrees with the mode recorded in its BDB metadata.

    The SSL keystore password and the OAuth2 client secret are written as
    ${ENV_VAR} references, never as values; see FE_ENV_KEYSTORE_CREDENTIAL.

    When oidc_issuer_url is provided, the full set of oauth2_* FE params is
    written. These are not redundant with the security integration's copies:
    OAuth2SecurityIntegration resolves every setting as
    `propertyMap.getOrDefault(<property>, Config.oauth2_<property>)`, so the
    integration's value wins where it sets one and these globals are the
    fallback where it does not. Our integration omits `required_audience`,
    which makes `oauth2_required_audience` here the live audience check for
    authentication_chain logins. They do not add an "OAuth2 Login" button to
    the FE web dashboard, which has no OIDC entry point (StarRocks#75370).
    """
    conf = _FE_CONFIG_BASE

    if oidc_issuer_url is not None:
        _oidc_base = f"{oidc_issuer_url}/protocol/openid-connect"
        conf += (
            # oauth2_* -- both the globals read for a user created with an
            # explicit authentication_oauth2 plugin AND the per-property
            # fallback for the security integration, which resolves each
            # setting as getOrDefault(<property>, Config.oauth2_<property>).
            # The integration sets principal_field to the same claim as the
            # default above; it omits
            # required_audience, so the value below is what actually validates
            # the audience on authentication_chain logins. Do not drop
            # oauth2_required_audience without replacing it in the integration.
            # StarRocks FE exchanges the authorization code server-side using
            # these credentials; the id_token is stored on the connection context
            # and forwarded to Iceberg REST catalogs when security = JWT.
            f"oauth2_auth_server_url = {_oidc_base}/auth\n"
            f"oauth2_token_server_url = {_oidc_base}/token\n"
            f"oauth2_client_id = {oidc_client_id}\n"
            f"oauth2_client_secret = ${{{FE_ENV_OAUTH2_CREDENTIAL}}}\n"
            f"oauth2_redirect_url = {oidc_redirect_url}\n"
            f"oauth2_jwks_url = {_oidc_base}/certs\n"
            f"oauth2_required_issuer = {oidc_issuer_url}\n"
            f"oauth2_required_audience = {oidc_client_id}\n"
            # jwt_* — mysql CLI client-plugin flow (authentication_jwt).
            # The client pre-fetches an id_token (e.g. via starrocks-auth PKCE)
            # and sends it over the MySQL wire using the
            # authentication_openid_connect_client plugin (MySQL 9.2+).
            # No client_secret needed; the server verifies the JWT signature
            # against the JWKS and maps starrocks_username to the SR identity.
            f"jwt_jwks_url = {_oidc_base}/certs\n"
            f"jwt_required_issuer = {oidc_issuer_url}\n"
            # authentication_chain must be in fe.conf — ADMIN SET FRONTEND CONFIG
            # does NOT persist this setting across pod restarts (it is not
            # replayed from BDB on startup the way catalog objects are).
            "authentication_chain = keycloak_oauth2,keycloak_jwt,native\n"
        )

    if bucket_name is not None:
        # shared_data (CN) mode: FE manages all tablet storage in S3.
        # run_mode must be set before SSL so StarRocks reads it early.
        # aws_s3_use_instance_profile=true works for both EC2 instance profiles
        # and EKS IRSA — StarRocks uses the AWS SDK default credential chain.
        # enable_load_volume_from_conf defaults to false in StarRocks >= 3.4.1
        # and must be set explicitly so FE bootstraps the built-in storage volume
        # from these fe.conf settings on first startup.
        conf += (
            "run_mode = shared_data\n"
            "cloud_native_meta_port = 6090\n"
            "cloud_native_storage_type = S3\n"
            f"aws_s3_path = {bucket_name}\n"
            f"aws_s3_region = {aws_region}\n"
            # aws_s3_use_aws_sdk_default_behavior=true tells StarRocks to use
            # the full AWS SDK credential chain rather than a specific provider.
            # In EKS the chain resolves to IRSA via the injected env vars
            # (AWS_ROLE_ARN + AWS_WEB_IDENTITY_TOKEN_FILE); it also enforces
            # SigV4 and virtual-hosted-style S3 addressing by default, which is
            # required for SSE-KMS buckets.  The alternative
            # (aws_s3_use_instance_profile=true) sets use_instance_profile=true
            # in the storage volume and use_aws_sdk_default_behavior=false,
            # causing the C++ storage layer to sign with Signature V2 and fail:
            # "Requests specifying Server Side Encryption with AWS KMS managed
            # keys require AWS Signature Version 4."
            "aws_s3_use_aws_sdk_default_behavior = true\n"
            "enable_load_volume_from_conf = true\n"
        )
    else:
        # shared_nothing (BE) mode: explicit to prevent ambiguity and guard
        # against accidental run_mode migration if use_cn is ever toggled.
        conf += "run_mode = shared_nothing\n"

    if ssl:
        conf += (
            "ssl_keystore_location = /etc/starrocks/ssl/keystore.p12\n"
            f"ssl_keystore_password = ${{{FE_ENV_KEYSTORE_CREDENTIAL}}}\n"
            f"ssl_key_password = ${{{FE_ENV_KEYSTORE_CREDENTIAL}}}\n"
            f"ssl_force_secure_transport = {force_str}\n"
        )

    return conf


_needs_fe_config = (
    ssl_enabled
    or starrocks_config.get_bool("use_cn")
    or starrocks_config.get_bool("use_be")
)
if _needs_fe_config:
    _force_str = "TRUE" if ssl_force_secure_transport else "FALSE"
    fe_spec = cast(dict[str, Any], starrocks_values["starrocksFESpec"])
    _domain = starrocks_config.require("domain")

    # Pull OIDC client credentials from Vault when OIDC is enabled so the
    # oauth2_* keys can go into fe.conf. They are read on two paths: directly
    # by a user created with an explicit auth plugin (which skips the security
    # integration, the same rule by which oidc_users' `authentication_jwt`
    # accounts read the jwt_* keys below), and as the integration's
    # per-property fallback for anything it omits. The second is the one that
    # matters operationally, because the integration omits required_audience.
    #
    # No CREATE USER statement in this repo uses authentication_oauth2, and
    # none should: such an account is accepted on the FE HTTP port under Basic
    # auth with any password. See the OAuth2 security integration block in
    # substructure/starrocks for the measurement and StarRocks#67702.
    # They do NOT put an "OAuth2 Login" button on the FE web dashboard: it
    # answers with `WWW-Authenticate: Basic` unconditionally and has no OIDC
    # entry point at all (StarRocks#75370). The browser redirect belongs to the
    # JDBC driver's authorization-code flow, which returns to /api/oauth2.
    _oidc_vault_data: Output | None = None
    if starrocks_config.get_bool("oidc_enabled"):
        _oidc_vault_data = pulumi_vault.generic.get_secret_output(
            path="secret-operations/sso/starrocks",
            with_lease_start_time=False,
            opts=InvokeOptions(provider=_vault_provider),
        ).data

    _fe_secret_env_vars: list[dict[str, Any]] = []
    if ssl_enabled:
        fe_spec["secrets"] = [
            {"name": starrocks_tls_secret_name, "mountPath": "/etc/starrocks/ssl"}
        ]
        _fe_secret_env_vars.append(
            {
                "name": FE_ENV_KEYSTORE_CREDENTIAL,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": ssl_keystore_password_secret_name,
                        "key": "password",
                    }
                },
            }
        )
    if _oidc_vault_data is not None:
        # The Vault-synced Secret names the FE StatefulSet as its restart
        # target. Not confirmed: that the restart survives the operator's
        # reconcile. After rotating the client secret, check that the FEs rolled.
        _fe_secret_env_vars.append(
            {
                "name": FE_ENV_OAUTH2_CREDENTIAL,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": oidc_config_secret_name,
                        "key": "OIDC_CLIENT_SECRET",
                    }
                },
            }
        )
        fe_spec["config"] = _oidc_vault_data.apply(
            lambda oidc: _build_fe_config(
                ssl_enabled,
                _force_str,
                shared_data_bucket_name,
                oidc_issuer_url=oidc["url"],
                oidc_client_id=oidc["client_id"],
                oidc_redirect_url=f"https://{_domain}/api/oauth2",
            )
        )
    else:
        fe_spec["config"] = _build_fe_config(
            ssl_enabled, _force_str, shared_data_bucket_name
        )
    if _fe_secret_env_vars:
        fe_spec["feEnvVars"] = [*fe_spec.get("feEnvVars", []), *_fe_secret_env_vars]

# AuditLoader (lib/starrocks_audit_loader.py), installed by substructure/starrocks.
# The zip's plugin.conf holds the loader user's password, so it is a Secret. It
# is mounted on every FE because each FE extracts the plugin from this path on
# every start. Its md5 is a pod annotation, so a changed zip rolls the FEs and
# each one loads the new copy: StarRocks checks no checksum on a local zip, and
# a running pod sees a changed Secret only when its kubelet syncs it.
audit_loader_secrets: list[kubernetes.core.v1.Secret] = []
if starrocks_config.get_bool("audit_loader_enabled"):
    _audit_loader_password = starrocks_config.require_secret("audit_loader_password")
    _audit_loader_zip = _audit_loader_password.apply(
        lambda password: build_plugin_zip(UPSTREAM_ZIP.read_bytes(), password)
    )
    _audit_loader_secret_name = f"{stack_info.env_prefix}-starrocks-audit-loader"
    audit_loader_secrets.append(
        kubernetes.core.v1.Secret(
            f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-audit-loader-secret",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=_audit_loader_secret_name,
                namespace=namespace,
                labels=k8s_app_labels.model_dump(),
            ),
            data={
                PLUGIN_ZIP_NAME: _audit_loader_zip.apply(
                    lambda zip_bytes: base64.b64encode(zip_bytes).decode()
                )
            },
        )
    )
    _fe_audit_spec = cast(dict[str, Any], starrocks_values["starrocksFESpec"])
    _fe_audit_spec["secrets"] = [
        *_fe_audit_spec.get("secrets", []),
        {"name": _audit_loader_secret_name, "mountPath": PLUGIN_MOUNT_DIR},
    ]
    # Not a secret: a digest of a 20 KB zip gives the password away no more
    # than the zip's size does, and a secret value would hide the Helm diff.
    _audit_loader_md5 = Output.unsecret(
        _audit_loader_zip.apply(
            lambda zip_bytes: hashlib.md5(zip_bytes, usedforsecurity=False).hexdigest()
        )
    )
    _fe_audit_spec["annotations"] = {
        **_fe_audit_spec.get("annotations", {}),
        "ol.mit.edu/audit-loader-zip-md5": _audit_loader_md5,
    }
    # substructure/starrocks resets the loader's password when the md5 changes.
    export(
        "audit_loader",
        {"zip_md5": _audit_loader_md5, "password": _audit_loader_password},
    )

# Incident 2026-12-18 (prod): a core node-group rollout replaced every core
# node, and fe-1 sat Pending for 90 minutes because the only core node in its
# volumes' zone had 22.4 GB free against its 24Gi request, filled first by
# Dagster code servers, Superset, APISIX and the like ("No preemption victims
# found": everything there ran at priority 0, as FE did). With this class FE
# outranks those pods, so the scheduler evicts enough of them to fit it.
#
# The operator can't set it (see the note at core_node_selector), so a
# MutatingAdmissionPolicy stamps it onto FE pods as the StatefulSet creates
# them. It has to set `priority` to the class value too: the Priority admission
# plugin checks the pod after the policy and refuses one whose priority isn't the
# value its class computes (checked on a k3s v1.37.1 cluster: naming only the
# class failed with "the integer value of priority (0) must not be provided").
# failurePolicy Ignore keeps FE schedulable at priority 0, today's behavior, if
# the policy can't be evaluated. It does not cover a missing class: while the
# policy names a class that doesn't exist, or stamps a priority that differs
# from the class value, the Priority plugin refuses every FE pod. Changing
# FE_PRIORITY replaces the class (its value is immutable) and renaming it does
# the same, so do either only while no FE pod needs recreating.
#
# The policy reads the class name and the binding the policy name, so Pulumi
# creates class, policy, binding in that order, and starrocks_release depends on
# the binding so a fresh stack's first FE pods are admitted with the class.
# Running FE pods keep priority 0 until they are next recreated; applying this
# restarts nothing. The value sits above every ordinary workload class here
# (jupyterhub 0, dagster-run -100) and below the guardduty-high and system
# classes. The ClickHouse replicas on the core nodes also pin zonal volumes and
# also run at 0, so FE can preempt one of them; giving them a class of their own
# is a separate change.
FE_PRIORITY = 100_000
fe_priority_class = kubernetes.scheduling.v1.PriorityClass(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-fe-priority-class",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=f"{stack_info.env_prefix}-starrocks-fe",
        labels=k8s_app_labels.model_dump(),
    ),
    value=FE_PRIORITY,
    preemption_policy="PreemptLowerPriority",
    global_default=False,
    description=(
        "StarRocks FE: pinned to a core node in its volumes' zone, so it "
        "preempts ordinary pods there rather than wait for room."
    ),
)
fe_priority_policy = kubernetes.admissionregistration.v1.MutatingAdmissionPolicy(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-fe-priority-policy",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=f"{stack_info.env_prefix}-starrocks-fe-priority",
        labels=k8s_app_labels.model_dump(),
    ),
    spec=kubernetes.admissionregistration.v1.MutatingAdmissionPolicySpecArgs(
        failure_policy="Ignore",
        reinvocation_policy="Never",
        match_constraints=kubernetes.admissionregistration.v1.MatchResourcesArgs(
            resource_rules=[
                kubernetes.admissionregistration.v1.NamedRuleWithOperationsArgs(
                    api_groups=[""],
                    api_versions=["v1"],
                    operations=["CREATE"],
                    resources=["pods"],
                )
            ],
            namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={"kubernetes.io/metadata.name": namespace},
            ),
            object_selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={
                    "app.kubernetes.io/component": "fe",
                    "app.starrocks.ownerreference/name": (
                        f"{stack_info.env_prefix}-starrocks-fe"
                    ),
                },
            ),
        ),
        mutations=[
            kubernetes.admissionregistration.v1.MutationArgs(
                patch_type="ApplyConfiguration",
                apply_configuration=kubernetes.admissionregistration.v1.ApplyConfigurationArgs(
                    expression=fe_priority_class.metadata.name.apply(
                        lambda class_name: (
                            "Object{spec: Object.spec{"
                            f"priorityClassName: {json.dumps(class_name)}, "
                            f"priority: {FE_PRIORITY}}}}}"
                        )
                    ),
                ),
            )
        ],
    ),
)
fe_class_binding = kubernetes.admissionregistration.v1.MutatingAdmissionPolicyBinding(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-fe-priority-binding",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=f"{stack_info.env_prefix}-starrocks-fe-priority",
        labels=k8s_app_labels.model_dump(),
    ),
    spec=kubernetes.admissionregistration.v1.MutatingAdmissionPolicyBindingSpecArgs(
        policy_name=fe_priority_policy.metadata.name,
    ),
)

starrocks_release = kubernetes.helm.v3.Release(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-helm-release",
    kubernetes.helm.v3.ReleaseArgs(
        name=f"{stack_info.env_prefix}-starrocks",
        chart="starrocks",
        version=STARROCKS_CHART_VERSION,
        namespace=namespace,
        cleanup_on_fail=True,
        max_history=10,
        skip_await=True,
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://starrocks.github.io/starrocks-kubernetes-operator",
        ),
        values=starrocks_values,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        # The FE reads its keystore password from this Secret through feEnvVars
        # and sits in CreateContainerConfigError until it exists. The OIDC config
        # Secret is already covered as a descendant of starrocks_auth_binding.
        depends_on=[
            starrocks_root_password_secret,
            starrocks_auth_binding,
            *([ssl_keystore_password_secret] if ssl_keystore_password_secret else []),
            *gravitino_fe_configmaps,
            *audit_loader_secrets,
            fe_class_binding,
        ],
    ),
)

############################################################
# CN autoscaling with KEDA (cn_config:keda)
#
# CPU does not see the batch failure mode: QA's dbt builds failed on memory
# while CN CPU peaked near 1.3 cores, and the CPU-only HPA scaled QA's CNs
# 4 -> 1 mid-build on 2026-11-23, failing the run with "No alive backend or
# compute node". The ScaledObject takes the replica count from the larger of:
#   cron        a floor of build_window.replicas through the scheduled build
#               window, started early enough for Karpenter to add nodes. A
#               stack with no recurring StarRocks build leaves build_window
#               out and scales on the other two.
#   prometheus  the batch resource group's memory across the CNs, per CN, for
#               builds outside the window (dev builds, OpenMetadata, the
#               mit-learn pull)
#   prometheus  optionally (spill_bytes_per_cn), the CNs' local spill in use,
#               per CN. A new CN cannot take spill off a query already
#               running, whose fragments were placed at plan time, but it
#               spreads the queries that start after it
#   cpu         the backstop the operator's HPA used to be
#   prometheus  a hold: the CN StatefulSet's current replica count while the
#               batch resource group has a query running on any CN, else 0
# Scale-down waits out scale_down_stabilization_seconds of lower demand and
# then sheds one CN per 5 minutes, so a lull between models does not drop
# CNs a build is still using.
#
# The hold is what keeps scale-in from failing long queries outside the build
# window. A query's fragments are placed when it starts, so a CN leaving fails
# every query with fragments on it that outlasts graceful_exit_seconds
# (2026-12-18 04:07Z in production: KEDA dropped cn-5 an hour into a
# studentmodule rebuild chunk whose batch memory had dipped, and the query died
# at the end of cn-5's 31-minute drain). The stabilization window takes the
# largest recommendation in it, so one 60-second sample that sees a running
# batch query blocks scale-in for the whole window, and a CN leaves only after
# scale_down_stabilization_seconds with no batch query seen. What remains is a
# batch query that starts in the minute or two between the last sample Grafana
# Cloud has and the scale-in, and outlasts the drain. The dbt build, its
# REFRESH MATERIALIZED VIEW (ol-data-platform sets the b2b MVs'
# resource_group to batch) and the batch_readonly jobs all run in batch; root
# sessions in default_wg and interactive SELECTs do not hold. The count comes
# from the StatefulSet's spec, not from the CNs reporting metrics, because a
# draining CN keeps reporting for up to graceful_exit_seconds and counting it
# would scale straight back up.
# If the metric is missing the query returns nothing, which KEDA reads as 0:
# scaling then falls back to the triggers above.
#
# The KEDA webhook refuses a ScaledObject while another HPA targets the
# StarRocksCluster. The operator deletes its own HPA once the upgraded release
# drops autoScalingPolicy, so if the first `pulumi up` loses that race, run it
# again.
############################################################
if starrocks_config.get_bool("use_cn") and cn_keda_config:
    # Grafana Cloud serves every stack from the same Prometheus host and picks
    # the stack from the basic-auth user. secret-global/grafana holds each
    # environment's own stack credentials (vector/grafana.<env>.yaml), so the
    # query reads this environment's metrics.
    cn_trigger_auth, cn_trigger_auth_name = create_webapp_prometheus_trigger_auth(
        application_name="starrocks",
        env_name=stack_info.env_prefix,
        namespace=namespace,
        k8s_global_labels=k8s_app_labels.model_dump(),
        stack_info=stack_info,
        vault_k8s_resources=starrocks_auth_binding.vault_k8s_resources,
    )
    cn_batch_running_hold_query = (
        f'max(kube_statefulset_replicas{{cluster="{starrocks_env}",'
        f'namespace="{namespace}",statefulset="{starrocks_cluster_name}-cn"}})'
        " * (sum(starrocks_be_resource_group_running_queries"
        f'{{cluster="{starrocks_env}",namespace="{namespace}",'
        'container="cn",name="batch"}) > bool 0)'
    )
    cn_build_window = cn_keda_config.get("build_window")
    cn_cron_triggers = (
        [
            {
                "type": "cron",
                "metadata": {
                    "timezone": "Etc/UTC",
                    "start": cn_build_window["start"],
                    "end": cn_build_window["end"],
                    "desiredReplicas": str(cn_build_window["replicas"]),
                },
            }
        ]
        if cn_build_window
        else []
    )
    # starrocks_be_resource_group_mem_inuse_bytes is per CN, so the sum is the
    # batch group's total. A Prometheus trigger's default AverageValue target
    # divides it by the replica count, which makes the threshold per CN. Batch
    # memory moves query by query: on QA it stayed above 4 GiB for 2-5
    # scattered minutes a day, and the scale-up stabilization takes the lowest
    # recommendation over its window, so the raw sum would never hold long
    # enough to add a CN. The 10-minute max holds a peak past that window.
    cn_batch_memory_query = (
        "max_over_time(sum(starrocks_be_resource_group_mem_inuse_bytes"
        f'{{cluster="{starrocks_env}",namespace="{namespace}",'
        'container="cn",name="batch"})[10m:1m])'
    )
    # Spill is freed when its query ends, so the sum is the spill of the
    # queries running now. The same 10-minute max holds a peak past the
    # scale-up stabilization. Only the CNs' local disks count: spill to object
    # storage (storage_type="remote") takes no CN disk.
    cn_spill_bytes_per_cn = cn_keda_config.get("spill_bytes_per_cn")
    cn_spill_triggers = (
        [
            {
                "type": "prometheus",
                "metadata": {
                    "serverAddress": PROMETHEUS_SERVER,
                    "query": (
                        "max_over_time(sum(starrocks_be_spill_disk_bytes_used"
                        f'{{cluster="{starrocks_env}",namespace="{namespace}",'
                        'container="cn",storage_type="local"})[10m:1m])'
                    ),
                    "threshold": str(cn_spill_bytes_per_cn),
                    "authModes": "basic",
                },
                "authenticationRef": {"name": cn_trigger_auth_name},
            }
        ]
        if cn_spill_bytes_per_cn
        else []
    )
    kubernetes.apiextensions.CustomResource(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-cn-scaledobject",
        api_version="keda.sh/v1alpha1",
        kind="ScaledObject",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{starrocks_cluster_name}-cn",
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        spec={
            # The CRD's scale subresource maps to spec.starRocksCnSpec.replicas,
            # which the operator copies to the CN StatefulSet.
            "scaleTargetRef": {
                "apiVersion": "starrocks.com/v1",
                "kind": "StarRocksCluster",
                "name": starrocks_cluster_name,
            },
            "minReplicaCount": cn_config["min_replicas"],
            "maxReplicaCount": cn_config["max_replicas"],
            # The metrics are scraped every 60 s.
            "pollingInterval": 60,
            "advanced": {
                "horizontalPodAutoscalerConfig": {
                    "behavior": {
                        "scaleUp": {
                            "stabilizationWindowSeconds": cn_config.get(
                                "scale_up_stabilization_seconds",
                                CN_SCALE_UP_STABILIZATION_SECONDS,
                            ),
                        },
                        "scaleDown": {
                            "stabilizationWindowSeconds": cn_keda_config[
                                "scale_down_stabilization_seconds"
                            ],
                            "policies": [
                                {"type": "Pods", "value": 1, "periodSeconds": 300}
                            ],
                        },
                    }
                }
            },
            "triggers": [
                *cn_cron_triggers,
                {
                    "type": "prometheus",
                    "metadata": {
                        "serverAddress": PROMETHEUS_SERVER,
                        "query": cn_batch_memory_query,
                        "threshold": str(cn_keda_config["batch_memory_per_cn_bytes"]),
                        "authModes": "basic",
                    },
                    "authenticationRef": {"name": cn_trigger_auth_name},
                },
                *cn_spill_triggers,
                {
                    "type": "prometheus",
                    "metadata": {
                        "serverAddress": PROMETHEUS_SERVER,
                        "query": cn_batch_running_hold_query,
                        # Per CN under the default AverageValue target, so the
                        # recommendation is the query's value: the current count.
                        "threshold": "1",
                        "authModes": "basic",
                    },
                    "authenticationRef": {"name": cn_trigger_auth_name},
                },
                {
                    "type": "cpu",
                    "metricType": "Utilization",
                    "metadata": {
                        "value": str(
                            cn_config.get(
                                "cpu_target_utilization_percentage",
                                CN_CPU_TARGET_UTILIZATION_PERCENT,
                            )
                        ),
                        "containerName": "cn",
                    },
                },
            ],
        },
        opts=ResourceOptions(depends_on=[starrocks_release, cn_trigger_auth]),
    )

############################################################
# Monitoring — ServiceMonitors for FE and CN
#
# Alloy's prometheusOperatorObjects ships every ServiceMonitor to Grafana Cloud
# unfiltered, and StarRocks emits ~700 series per FE and ~2,350 per CN (a third
# of the CN's are per-RPC-method brpc bvars). Unfiltered, prod would be ~49k
# series with CN at its HPA max of 20, so each endpoint keeps only the families
# the StarRocks dashboards and alerts use (~84 per FE, ~181 per CN, measured
# against prod /metrics on 2026-10-14 with 2 CNs; FE's tablet_num adds one
# series per CN). CN CPU comes from cadvisor: starrocks_be_cpu is whole-node
# /proc/stat, not the container. A family missing here is dropped at
# scrape time: add it to the list before building a panel or rule on it.
#
# The chart's own ServiceMonitors (metrics.serviceMonitor) stay disabled: its
# template has no metricRelabelings hook.
############################################################
STARROCKS_FE_KEEP_METRICS = [
    "jvm_(heap|non_heap)_size_bytes",
    "jvm_thread",
    "node_info",
    "starrocks_fe_query_(total|success|err|err_rate|internal_err|analysis_err|timeout)",
    "starrocks_fe_query_latency_ms(_sum|_count)?",
    # Iceberg query latency only shows up per catalog; the query_latency_ms
    # family above reads ~1ms on prod while Iceberg p75 is ~1.6s.
    "starrocks_fe_catalog_query_(total|success|err|internal_err|analysis_err)",
    "starrocks_fe_catalog_query_latency_ms(_sum|_count)?",
    "starrocks_fe_query_queue_(pending|total|timeout|slot_pending|slot_running)",
    "starrocks_fe_(connection_total|qps|rps|slow_query)",
    "starrocks_fe_(max_journal_id|max_journal_replay_lag|meta_replay_lag_second)",
    "starrocks_fe_(editlog_stacked_num|safe_mode)",
    "starrocks_fe_lake_compaction_(failed|running|running_tasks|success)",
    "starrocks_fe_max_tablet_compaction_score",
    "starrocks_fe_txn_(begin|success|failed|reject|running)",
    "starrocks_fe_(tablet_num|total_data_size_bytes)",
    "starrocks_fe_thrift_server_rejected_connections_total",
    "starrocks_fe_mv_global_refresh_(failed_jobs_total|jobs_total)",
    "starrocks_fe_cluster_snapshot_(consecutive_failures|last_finished_time)",
]
STARROCKS_CN_KEEP_METRICS = [
    "starrocks_be_(process|query|load|compaction|metadata)_mem_bytes",
    "starrocks_be_memory_pool_bytes_total",
    "starrocks_be_process_(fd_num_used|fd_num_limit_soft|thread_num)",
    "starrocks_be_datacache_(disk|mem)_(quota|used)_bytes",
    "starrocks_be_block_cache_(hit|miss)_(bytes|count)",
    "starrocks_be_query_scan_(bytes|rows)",
    "starrocks_be_(fragment_requests_total|pip_query_ctx_cnt)",
    "starrocks_be_pipe_(driver_queue_len|scan_pending_tasks)",
    "starrocks_be_query_spill_bytes_(read|write)_total",
    "starrocks_be_spill_disk_bytes_used",
    "starrocks_be_resource_group_(cpu_use_ratio|inuse_cpu_cores|mem_inuse_bytes)",
    # The CN ScaledObject's scale-in hold reads the batch group's count.
    "starrocks_be_resource_group_running_queries",
    "starrocks_be_tablet_(base|cumulative|update)_max_compaction_score",
    "lake_aggregate_compaction_(failed|total)_tasks",
    "lake_(aggregate_)?publish_version_failed_tasks",
    "lake_vacuum_del_file_fails",
    "fslib_s3_(single|multi)_upload_latency(_bucket|_sum|_count)?",
    "fslib_(read|write)_io_latency(_bucket|_sum|_count)?",
    "fslib_(read|write)_io_size_(sum|count)",
    "fslib_s3_(single|multi)_upload_size_(sum|count)",
    "fslib_qps_limit_error",
    "fslib_file_replicate(_fail)?_count",
    "starlet_get_shard_info_rpc(_fail)?_count",
    "threadpool_task_exception_total",
    "starrocks_be_engine_requests_total",
    "starrocks_be_network_(receive|send)_bytes",
]

for component, port, keep_metrics in (
    ("fe", "http", STARROCKS_FE_KEEP_METRICS),
    ("cn", "webserver", STARROCKS_CN_KEEP_METRICS),
):
    kubernetes.apiextensions.CustomResource(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-{component}-service-monitor",
        api_version="monitoring.coreos.com/v1",
        kind="ServiceMonitor",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{starrocks_cluster_name}-{component}",
            namespace=namespace,
            labels={**k8s_app_labels.model_dump(), "release": "prometheus"},
        ),
        spec={
            # The headless -search Services carry the same labels but not the
            # metrics port, so selecting on the port name keeps one target per
            # pod.
            "selector": {
                "matchLabels": {
                    "app.starrocks.ownerreference/name": starrocks_cluster_name,
                    "app.kubernetes.io/component": component,
                },
            },
            "namespaceSelector": {"matchNames": [namespace]},
            "endpoints": [
                {
                    "port": port,
                    "path": "/metrics",
                    "scheme": "http",
                    "interval": "60s",
                    "scrapeTimeout": "10s",
                    "relabelings": [
                        {
                            "targetLabel": "job",
                            "replacement": f"starrocks-{component}",
                        },
                        {
                            "sourceLabels": ["__meta_kubernetes_pod_name"],
                            "targetLabel": "pod",
                        },
                        {
                            "sourceLabels": ["__meta_kubernetes_namespace"],
                            "targetLabel": "namespace",
                        },
                    ],
                    "metricRelabelings": [
                        {
                            "sourceLabels": ["__name__"],
                            "regex": "|".join(keep_metrics),
                            "action": "keep",
                        },
                    ],
                }
            ],
        },
        opts=ResourceOptions(depends_on=[starrocks_release]),
    )

if fe_config.get("replicas", 3) > 1:
    # Backstop for any voluntary-eviction path other than Karpenter (e.g. a
    # manual `kubectl drain`, an EKS-managed node group upgrade) that respects
    # PDBs but not the karpenter.sh/do-not-disrupt annotation set above.
    # max_unavailable=1 preserves FE's 2-of-3 quorum requirement while still
    # allowing one replica at a time to be evicted when genuinely necessary.
    # QA runs the same three-FE quorum, so it gets the same budget. CI's single
    # FE does not: a budget there would block every drain of its node.
    starrocks_fe_pdb = kubernetes.policy.v1.PodDisruptionBudget(
        f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-fe-pdb",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{stack_info.env_prefix}-starrocks-fe-pdb",
            namespace=namespace,
            labels=k8s_app_labels.model_dump(),
        ),
        spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
            max_unavailable=1,
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={
                    "app.kubernetes.io/component": "fe",
                    "app.starrocks.ownerreference/name": (
                        f"{stack_info.env_prefix}-starrocks-fe"
                    ),
                },
            ),
        ),
        opts=ResourceOptions(depends_on=[starrocks_release]),
    )

# Stable name for the FE MySQL endpoint, published by external-dns from the
# annotation on the NLB Service below.  Consumers outside this stack need a name
# they can put in configuration, and the NLB's own AWS hostname is not that:
# it is regenerated whenever the Service is recreated, which would silently
# cut off every client still holding the old one.
#
# A stack reference would be the usual way to share this, but it is not
# available here -- this stack already references applications.mit_learn for
# the NLB's security group, so mit_learn referencing it back would close a
# cycle.
fe_mysql_domain = f"mysql.{starrocks_config.require('domain')}"

# The FE serves this certificate on the MySQL port, so it names fe_mysql_domain
# too: a client dialing the NLB can then verify the hostname, not only the
# chain. The FE reads its keystore once at startup, so a reissued certificate
# is served only after the FE pods restart.
cert_manager_certificate = OLCertManagerCert(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-tls-cert",
    cert_config=OLCertManagerCertConfig(
        application_name=f"{stack_info.env_prefix}-starrocks",
        k8s_namespace=namespace,
        k8s_labels=k8s_app_labels.model_dump(),
        create_apisixtls_resource=True,
        dest_secret_name=starrocks_tls_secret_name,
        dns_names=[starrocks_config.require("domain"), fe_mysql_domain],
        pkcs12_keystore_password_secret_name=ssl_keystore_password_secret_name,
    ),
    opts=ResourceOptions(
        depends_on=[ssl_keystore_password_secret]
        if ssl_keystore_password_secret
        else []
    ),
)

# The OAuth2 callback below referenced no plugin config at all, so it emitted
# no prometheus series and no OTLP span -- the one internet-facing path of a
# query engine, invisible on every dashboard.
#
# enable_cors=False: the only client is a JDBC driver completing a token
# exchange, not a browser making a cross-origin call, so referencing this config
# for prometheus/opentelemetry/gzip must not also hand the host a wildcard
# origin grant.
starrocks_shared_plugins = OLApisixSharedPlugins(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-ol-shared-plugins",
    plugin_config=OLApisixSharedPluginsConfig(
        application_name=f"{stack_info.env_prefix}-starrocks",
        resource_suffix="ol-shared-plugins",
        render_only=True,
        k8s_namespace=namespace,
        k8s_labels=k8s_app_labels.model_dump(),
        enable_cors=False,
    ),
)

starrocks_apisix_httproute = OLApisixHTTPRoute(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-apisix-httproute",
    route_configs=[
        OLApisixHTTPRouteConfig(
            route_name=f"{stack_info.env_prefix}-starrocks",
            shared_plugins=starrocks_shared_plugins,
            hosts=[starrocks_config.require("domain")],
            # Publish ONLY the OAuth2 callback. The JDBC OAuth2 flow completes
            # its token exchange at this path, and nothing else on the FE's HTTP
            # port is meant to be reachable from the internet.
            #
            # This used to be ["/*"], which exposed the whole FE HTTP surface.
            # StarRocks gates those endpoints on Config.enable_http_auth, which
            # upstream defaults to false, so they answered anonymously. Measured
            # against QA on 2026-08-28: /api/show_data returned the cluster's
            # total data size and /api/show_runtime_info returned FE JVM memory
            # and thread counts, both with no credentials.
            #
            # Do NOT "fix" that by setting enable_http_auth = true instead. The
            # operator wires the FE's startup, liveness AND readiness probes to
            # an unauthenticated HTTPGet on /api/health (fe_pod.go:72-74,
            # HEALTH_API_PATH), and HealthAction.needAuth() returns that same
            # flag -- so enabling it 401s all three probes and crashloops every
            # FE pod. The @ConfField comment in Config.java claiming health
            # probes are "always exempt" does not hold for the FE.
            #
            # The FE web dashboard is no longer reachable over this domain. It
            # only ever accepted native Basic Auth (OIDC users cannot log into
            # it at all -- StarRocks#75370), so its audience was operators
            # holding native credentials, who can port-forward instead.
            paths=["/api/oauth2"],
            path_match_type="Exact",
            backend_service_name=fe_service_name,
            backend_service_port=8030,
            plugins=[],
        ),
    ],
    k8s_namespace=namespace,
    k8s_labels=k8s_app_labels.model_dump(),
)

# Internal NLB exposing the StarRocks FE MySQL port (9030) to the data VPC so that
# Vault — running on EC2 in the operations VPC, which is peered with the data VPC —
# can reach StarRocks to manage dynamic database credentials. Also admits MIT
# Learn (applications VPC) and Concourse workers (operations VPC, which run the
# Vault DB-role SQL setup Command resources in substructure/starrocks) as
# explicit sources — supplying this SG via the LBC annotation below means it
# becomes the sole authority on the NLB's ingress, so every legitimate caller
# must be listed here.
#
# MIT Learn's pod SG alone does not match its traffic. The applications cluster
# runs security groups for pods in "standard" enforcing mode with in-node SNAT,
# so a pod's connection to a peered VPC leaves from its node's primary ENI and
# carries the node group SG instead. With only the pod SG listed, the NLB's
# SecurityGroupBlockedFlowCount_Inbound_TCP metric recorded a burst of dropped
# flows at every failed MIT Learn warehouse sync. Listing the node group SG
# means any pod on those nodes can reach this port; StarRocks authentication is
# what gates access. MITx Online runs on those nodes too, so it is admitted by
# the same entry and needs none of its own. Karpenter nodes, GPU ones included,
# launch with this SG too; only the managed gpu-worker-xlarge node group has its
# own SG and is not admitted.
#
# Consumers on the data cluster (OpenMetadata, Superset, ol-analytics-api,
# JupyterHub, Marimo) do not use this NLB. They dial the operator's in-cluster
# FE Service, exported below as fe_mysql_internal_host. That path needs no SG
# entry: no NetworkPolicy selects the FE pods, so the VPC CNI's standard mode
# admits all traffic to them, and they carry no pod security group.
FE_MYSQL_PORT = 9030

fe_mysql_nlb_security_group = ec2.SecurityGroup(
    f"starrocks-{stack_info.env_suffix}-fe-mysql-nlb-security-group",
    name=f"starrocks-{stack_info.env_suffix}-fe-mysql-nlb",
    description="Access control for the StarRocks FE MySQL protocol NLB",
    vpc_id=data_vpc["id"],
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=Output.all(
                vault_stack.require_output("vault_server")["security_group"],
                mit_learn_stack.require_output("mit_learn")["app_security_group_id"],
                applications_cluster_stack.require_output(
                    "node_group_security_group_ids"
                )["worker-xlarge"],
                concourse_stack.require_output("worker_security_group"),
                # Isolated worker pools (e.g. dbt-ci, which builds PRs on CI
                # StarRocks) have security groups of their own. get_output:
                # a concourse stack exports this from its first apply after
                # https://github.com/mitodl/ol-infrastructure/pull/7358.
                concourse_stack.get_output("isolated_worker_security_groups"),
            ).apply(
                lambda security_groups: [
                    *security_groups[:-1],
                    *(security_groups[-1] or {}).values(),
                ]
            ),
            protocol="tcp",
            from_port=FE_MYSQL_PORT,
            to_port=FE_MYSQL_PORT,
            description=(
                "Allow Vault, MIT Learn, applications cluster nodes, and "
                "Concourse workers to reach the StarRocks FE MySQL protocol port."
            ),
        ),
    ],
    # Pulumi (via the Terraform-bridged AWS provider) strips AWS's default
    # allow-all egress rule for any aws.ec2.SecurityGroup that specifies its
    # own rules — an explicit egress rule is required or the NLB can't reach
    # the StarRocks pod targets (target-type "ip") for forwarding or health
    # checks, even though ingress is otherwise correctly scoped.
    egress=[
        ec2.SecurityGroupEgressArgs(
            cidr_blocks=data_vpc["k8s_pod_subnet_cidrs"].apply(lambda cidrs: [*cidrs]),
            protocol="tcp",
            from_port=FE_MYSQL_PORT,
            to_port=FE_MYSQL_PORT,
            description="Allow the NLB to forward to StarRocks FE pod targets.",
        ),
    ],
    tags=aws_config.tags,
)
fe_mysql_nlb_service = kubernetes.core.v1.Service(
    f"starrocks-{stack_info.env_prefix}-{stack_info.env_suffix}-fe-mysql-nlb",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=f"{stack_info.env_prefix}-starrocks-fe-mysql",
        namespace=namespace,
        labels=k8s_app_labels.model_dump(),
        annotations={
            "service.beta.kubernetes.io/aws-load-balancer-type": "external",
            "service.beta.kubernetes.io/aws-load-balancer-nlb-target-type": "ip",
            "service.beta.kubernetes.io/aws-load-balancer-scheme": "internal",
            "service.beta.kubernetes.io/aws-load-balancer-cross-zone-load-balancing-enabled": "true",  # noqa: E501
            "service.beta.kubernetes.io/aws-load-balancer-security-groups": (
                fe_mysql_nlb_security_group.id
            ),
            # external-dns runs with sources including "service" and a domain
            # filter covering ol.mit.edu on every cluster, so this annotation
            # is all that is needed to publish the record.  The NLB is
            # internal, so the record resolves to VPC-private addresses; it is
            # reachable only from the peered VPCs the security group above
            # admits.
            "external-dns.kubernetes.io/hostname": fe_mysql_domain,
        },
    ),
    spec=kubernetes.core.v1.ServiceSpecArgs(
        type="LoadBalancer",
        selector={
            "app.kubernetes.io/component": "fe",
            "app.starrocks.ownerreference/name": (
                f"{stack_info.env_prefix}-starrocks-fe"
            ),
        },
        ports=[
            kubernetes.core.v1.ServicePortArgs(
                name="mysql",
                port=FE_MYSQL_PORT,
                target_port=FE_MYSQL_PORT,
                protocol="TCP",
            ),
        ],
    ),
    opts=ResourceOptions(depends_on=[starrocks_release]),
)

# The NLB above does not admit laptops, so developers reach the FE with
# `kubectl port-forward` (ol-data-platform bin/starrocks-auth --port-forward),
# which the EKS view policy does not allow. Only the data.Production EKS stack puts
# anyone in "developer" (developer_role_kubernetes_groups), so CI and QA bind nobody;
# their developers already have AmazonEKSAdminPolicy.
developer_port_forward_role = kubernetes.rbac.v1.Role(
    f"starrocks-{stack_info.env_suffix}-developer-port-forward-role",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="developer-port-forward",
        namespace=namespace,
        labels=k8s_app_labels.model_dump(),
    ),
    rules=[
        kubernetes.rbac.v1.PolicyRuleArgs(
            # get is the websocket upgrade, create the SPDY one.
            api_groups=[""],
            resources=["pods/portforward"],
            verbs=["get", "create"],
            # FE pods only, not the CNs or the operator in this namespace.
            resource_names=[
                f"{starrocks_cluster_name}-fe-{ordinal}"
                for ordinal in range(fe_config.get("replicas", 3))
            ],
        )
    ],
)
kubernetes.rbac.v1.RoleBinding(
    f"starrocks-{stack_info.env_suffix}-developer-port-forward-role-binding",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="developer-port-forward",
        namespace=namespace,
        labels=k8s_app_labels.model_dump(),
    ),
    role_ref=kubernetes.rbac.v1.RoleRefArgs(
        api_group="rbac.authorization.k8s.io",
        kind="Role",
        name=developer_port_forward_role.metadata.name,
    ),
    subjects=[
        kubernetes.rbac.v1.SubjectArgs(
            api_group="rbac.authorization.k8s.io", kind="Group", name="developer"
        )
    ],
)

export("fe_mysql_domain", fe_mysql_domain)

# In-cluster endpoint for consumers on the data cluster. The FE certificate is
# issued for starrocks:domain and fe_mysql_domain, not for the Service name, so
# a client that verifies TLS needs both values. CI runs with ssl_enabled false,
# so no CI client can use TLS whatever this says.
export("fe_mysql_internal_host", f"{fe_service_name}.{namespace}.svc.cluster.local")
export("fe_tls_server_name", starrocks_config.require("domain"))

# For substructure/starrocks to set on the Gravitino catalog. The Helm release
# does not wait for the FE roll, and the class is on an FE's classpath only after
# that FE restarts, so check every FE has rolled before applying the substructure.
if gravitino_catalog_enabled:
    export(
        "gravitino_catalog_tls",
        {
            "configurer_impl": ICEBERG_TLS_CONFIGURER,
            "ca_file": f"{GRAVITINO_CA_MOUNT_PATH}/ca.crt",
        },
    )

export(
    "fe_mysql_host",
    fe_mysql_nlb_service.status.apply(
        lambda s: (
            s.load_balancer.ingress[0].hostname
            if s and s.load_balancer and s.load_balancer.ingress
            else ""
        )
    ),
)

# Export the root password as a secret so the substructure/starrocks stack can
# reference it via StackReference to prime the Vault database connection.
export("root_password_secret", starrocks_config.require_secret("root_password"))

# substructure/starrocks turns the query queues on only when this is false, so it
# cannot be applied before this stack. The Helm release does not wait for the FE
# roll, so this says what fe.conf asks for, not what the running FEs use: check
# every FE has rolled before applying the substructure. Without
# _needs_fe_config the chart's own fe.conf applies, which leaves v2 on.
export(
    "fe_enable_query_queue_v2",
    FE_ENABLE_QUERY_QUEUE_V2 if _needs_fe_config else True,
)

if shared_data_bucket is not None:
    export(
        "shared_data_bucket_name",
        shared_data_bucket.bucket_v2.bucket,
    )
if spill_bucket is not None:
    export("spill_bucket_name", spill_bucket.bucket_v2.bucket)
