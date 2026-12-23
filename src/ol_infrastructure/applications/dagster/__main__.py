"""Pulumi project for deploying Dagster to Kubernetes using Helm.

This deployment uses:
- The official Dagster Helm chart for the control plane (webserver, daemon)
- Individual Dagster code location images for user code deployments
- The data EKS cluster
- Existing RDS PostgreSQL instance for Dagster's metadata storage
- S3 for compute logs and I/O manager storage
- Vault for secrets management
- APISix ingress with OpenID Connect for authentication
"""

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import (
    ROOT_STACK_RESOURCE,
    Alias,
    Config,
    Output,
    Resource,
    ResourceOptions,
    StackReference,
    export,
)
from pulumi.config import get_config
from pulumi_aws import ec2, get_caller_identity, iam, s3

from bridge.lib.magic_numbers import DEFAULT_POSTGRES_PORT
from bridge.lib.versions import (
    DAGSTER_CHART_VERSION,
    PGBOUNCER_EXPORTER_VERSION,
    PGBOUNCER_VERSION,
    SQL_EXPORTER_VERSION,
)
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.applications.dagster.openmetadata_gateway import (
    OPENMETADATA_CONSUMER_NAME,
    OPENMETADATA_GRAPHQL_PATH,
    openmetadata_route_plugins,
)
from ol_infrastructure.components.applications.eks import (
    OLEKSAuthBinding,
    OLEKSAuthBindingConfig,
)
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.eks import OLEKSTrustRole, OLEKSTrustRoleConfig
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
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SDynamicSecretConfig,
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
    OLVaultPostgresDatabaseConfig,
)
from ol_infrastructure.lib import k8s_egress
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    ecr_image_uri,
    irsa_service_account_annotations,
    setup_k8s_provider,
)
from ol_infrastructure.lib.aws.iam_helper import (
    IAM_POLICY_VERSION,
    cross_environment_glue_denial,
    data_lake_glue_resources,
    lint_iam_policy,
)
from ol_infrastructure.lib.aws.rds_helper import postgres_max_connections
from ol_infrastructure.lib.azure_workload_identity import (
    azure_identity_env,
    azure_identity_token_mount,
    azure_identity_token_volume,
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
from ol_infrastructure.lib.opik import (
    OPIK_APP_ENVIRONMENTS,
    opik_api_url,
    opik_keycloak_vault_env,
)
from ol_infrastructure.lib.otel import (
    DEFAULT_TRACE_SAMPLING_RATE,
    OTLP_ENDPOINT,
    ships_telemetry,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.stack_defaults import defaults
from ol_infrastructure.lib.vault import setup_vault_provider

stack_info = parse_stack()
setup_vault_provider(stack_info)

# Config
dagster_config = Config("dagster")
vault_config = Config("vault")


# Stack references
dns_stack = make_stack_reference(projects.DNS, "default")
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
cluster_stack = make_stack_reference(projects.EKS, f"data.{stack_info.name}")
# Owns the Sentry project and client key whose DSN this stack writes to Vault.
# Single-stack (default) because there is one Sentry org, and one Dagster
# project within it shared by every environment.
sentry_stack = make_stack_reference(projects.SENTRY, "default")
# The application databases data_loading's dlt sources read, as
# (<NAME>_DB_HOST variable, application project, the stack export holding its
# RDS hosts). The variable is the ol_dlt source's env prefix plus _HOST. The
# Dev Dagster stack goes without these hosts, so those sources stay unavailable
# there. Each application stack's database admits the data VPC's pod subnets
# (the shared OLAppDatabase component, or the stack's own security group).
# Loading the QA applications is what lets the QA lake validate identity-bearing
# features such as the B2B dashboard (RFC 12711).
DATA_LOADING_DB_SOURCES = (
    ("KEYCLOAK_DB_HOST", projects.KEYCLOAK_APP, "keycloak"),
    ("MITXONLINE_APP_DB_HOST", projects.MITXONLINE, "mitxonline"),
    ("XPRO_APP_DB_HOST", projects.XPRO, "xpro"),
    ("MITLEARN_APP_DB_HOST", projects.MIT_LEARN, "mit_learn"),
    ("LEARN_AI_APP_DB_HOST", projects.LEARN_AI, "learn_ai"),
    ("OCW_STUDIO_APP_DB_HOST", projects.OCW_STUDIO, "ocw_studio"),
    ("MICROMASTERS_APP_DB_HOST", projects.MICROMASTERS, "micromasters"),
    ("OVS_APP_DB_HOST", projects.ODL_VIDEO_SERVICE, "odl_video_service"),
)
data_loading_db_stacks = (
    [
        (env_var, make_stack_reference(project, stack_info.name), output_name)
        for env_var, project, output_name in DATA_LOADING_DB_SOURCES
    ]
    if stack_info.env_suffix in ("ci", "qa", "production")
    else []
)
# The Open edX deployments whose edxapp MariaDB the edxapp dlt source reads, as
# (<NAME>_DB_HOST variable, edxapp stack deployment). The edxapp stacks export
# their hosts differently from the application stacks above; see
# data_loading_edxapp_db_host.
DATA_LOADING_EDXAPP_SOURCES = (
    ("MITX_EDXAPP_DB_HOST", "mitx"),
    ("XPRO_EDXAPP_DB_HOST", "xpro"),
    ("MITXONLINE_EDXAPP_DB_HOST", "mitxonline"),
)
data_loading_edxapp_stacks = (
    [
        (
            env_var,
            make_stack_reference(projects.EDXAPP, f"{deployment}.{stack_info.name}"),
        )
        for env_var, deployment in DATA_LOADING_EDXAPP_SOURCES
    ]
    if stack_info.env_suffix in ("ci", "qa", "production")
    else []
)
# Superset's metadata database, which the superset_app dlt source reads for usage
# monitoring. It has no read replica in any environment (#6129), so the source
# reads the primary, incrementally and off-peak. The stack exports the host as
# superset["db_host"].
data_loading_superset_stack = (
    make_stack_reference(projects.SUPERSET, stack_info.name)
    if stack_info.env_suffix in ("ci", "qa", "production")
    else None
)


def data_loading_db_host(app_stack: StackReference, output_name: str) -> Output[str]:
    """Pick the database host a data_loading dlt source reads.

    Production reads the application's read replica so bulk extracts never load
    the primary. The replica only exists where stack_defaults gives one
    (production), so other environments read the primary. A production app stack
    that stops exporting ``rds_replica_host`` fails this lookup rather than
    silently sending the loader back to the primary.

    :param app_stack: The application's stack reference.
    :param output_name: The application stack's export holding its RDS hosts.

    :returns: The host for the matching ``<NAME>_DB_HOST`` variable.
    :rtype: Output[str]
    """
    host_key = (
        "rds_replica_host" if stack_info.env_suffix == "production" else "rds_host"
    )
    return app_stack.require_output(output_name)[host_key]


def data_loading_edxapp_db_host(edxapp_stack: StackReference) -> Output[str]:
    """Pick the edxapp MariaDB host the edxapp dlt source reads.

    Same rule as data_loading_db_host, for the edxapp stack's exports: the read
    replica (``edxapp_read_replica``) in production, the primary
    (``edxapp["mariadb"]``) elsewhere.

    :param edxapp_stack: The edxapp deployment's stack reference.

    :returns: The host for the deployment's ``<NAME>_EDXAPP_DB_HOST`` variable.
    :rtype: Output[str]
    """
    if stack_info.env_suffix == "production":
        return edxapp_stack.require_output("edxapp_read_replica")
    return edxapp_stack.require_output("edxapp")["mariadb"]


# The ml code location traces its LLM calls to the Production Opik from every
# environment dagster-ml has an Opik client in (lib/opik.py); on the Dev stack
# OPIK_URL_OVERRIDE stays unset and the ml code's tracing is a no-op.
opik_enabled = stack_info.env_suffix in OPIK_APP_ENVIRONMENTS["dagster-ml"]
# Azure OpenAI for the ml code location, federated to the data cluster's OIDC issuer
# by infrastructure/azure/openai. Off unless a stack opts in: that project has no Dev
# stack, and the StackReference only resolves once it has deployed the environment.
azure_openai_stack = (
    make_stack_reference(projects.AZURE_OPENAI, stack_info.name)
    if dagster_config.get_bool("enable_azure_openai")
    else None
)
# The ml code location calls Gemini through Vertex AI in mitol01, and
# data_loading reads the GA4 and Search Console exports there, both
# authenticating by Workload Identity Federation from the data cluster (see the
# GCP stack's README and GCP_CODE_LOCATION_ACCOUNTS below). The GCP stack only
# federates the CI/QA/Production data clusters.
gcp_stack = (
    make_stack_reference(projects.GCP, "Production")
    if stack_info.env_suffix in ("ci", "qa", "production")
    else None
)

# VPC and network configuration
mitodl_zone_id = dns_stack.require_output("odl_zone_id")
data_vpc = network_stack.require_output("data_vpc")
operations_vpc = network_stack.require_output("operations_vpc")
k8s_pod_subnet_cidrs = data_vpc["k8s_pod_subnet_cidrs"]

# Setup Kubernetes provider
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

# Environment and tags
dagster_environment = f"data-{stack_info.env_suffix}"
aws_config = AWSBase(
    tags={"OU": "data", "Environment": dagster_environment},
)

# Kubernetes labels
k8s_global_labels = K8sAppLabels(
    application=Application.dagster,
    product=Product.data,
    service=Services.dagster,
    source_repository="https://github.com/dagster-io/dagster",
    ou=BusinessUnit.data,
    stack=stack_info,
)

# Selector labels for pgbouncer and sql-exporter, deliberately narrower than the
# labels those resources carry. The ol.mit.edu set is still growing -- alert_tier
# and component are being added across the estate so alert routing can read a
# workload's paging eligibility off the workload -- and a selector derived from it
# breaks in two ways as it grows.
#
# A Deployment's spec.selector is immutable, so every added label becomes a
# delete-and-recreate of the workload carrying it. A Service's selector is mutable
# but must agree with the pod labels, and Pulumi has no reason to patch the Service
# after the Deployment finishes rolling -- for the window in between, a widened
# selector matches no pods and the Service has no endpoints. pgbouncer fronts every
# database connection the data platform makes.
#
# Frozen to the four keys the live selectors already carry. Do not add to this
# tuple: a Deployment selector can only be widened by replacing the Deployment.
DAGSTER_SELECTOR_LABEL_KEYS = (
    "ol.mit.edu/ou",
    "ol.mit.edu/service",
    "ol.mit.edu/stack",
    "ol.mit.edu/environment",
)
dagster_selector_labels = {
    key: value
    for key, value in k8s_global_labels.model_dump().items()
    if key in DAGSTER_SELECTOR_LABEL_KEYS
}


def dagster_workload_labels(component: Component) -> dict[str, str]:
    """Label one Dagster workload with its role and alert tier.

    For workload metadata and pod templates only, never a selector (see
    DAGSTER_SELECTOR_LABEL_KEYS above).

    Every workload in this stack is tier notify. Dagster retries and backfills,
    so a degraded control plane or a dead run worker costs freshness and is
    worked in business hours, the same call the Rootly stack already makes for
    Dagster's database alarms and Pingdom check.

    :param component: The workload's functional role.
    :returns: The stack's ol.mit.edu labels plus component and alert_tier.
    """
    return k8s_global_labels.model_copy(
        update={"component": component, "alert_tier": AlertTier.notify}
    ).model_dump()


aws_account = get_caller_identity()
dagster_namespace = "dagster"

# Verify namespace exists in the cluster
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(dagster_namespace, ns)
)

dagster_bucket_name = f"dagster-{dagster_environment}"
s3_tracking_logs_buckets = [
    f"{edxapp_deployment}-{stack_info.env_suffix}-edxapp-tracking"
    for edxapp_deployment in ("mitxonline", "mitx", "mitx-staging", "xpro")
]
mitlearn_env_suffix = {"ci": "ci", "qa": "rc", "production": "production"}[
    stack_info.env_suffix
]
mitlearn_app_buckets = [f"ol-mitlearn-app-storage-{mitlearn_env_suffix}"]
b2b_export_buckets = [f"ol-b2b-partners-storage-{stack_info.env_suffix}"]
irx_export_bucket_name = f"ol-irx-partners-storage-{stack_info.env_suffix}"
dagster_pipeline_buckets = (
    s3_tracking_logs_buckets
    + mitlearn_app_buckets
    + b2b_export_buckets
    + [irx_export_bucket_name]
)
dagster_s3_permissions: list[dict[str, str | list[str]]] = [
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
            # Every statement that grants PutObject grants this too.
            # ol-orchestrate's FileObjectIOManager writes through an fsspec
            # transaction, so s3fs uses a multipart upload for every file and
            # aborts it when a copy fails, and when it commits an empty file
            # (mitodl/ol-data-platform#3736).
            "s3:AbortMultipartUpload",
            "s3:DeleteObject*",
        ],
        "Resource": [
            f"arn:aws:s3:::{dagster_bucket_name}",
            f"arn:aws:s3:::{dagster_bucket_name}/*",
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:ListBucket*",
            "s3:GetObject",
            "s3:PutObject",
            "s3:AbortMultipartUpload",
            "s3:DeleteObject*",
        ],
        "Resource": ["arn:aws:s3:::mitx-etl*", "arn:aws:s3:::mitx-etl*/*"],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:ListBucket*",
            "s3:GetObject",
            "s3:PutObject",
            "s3:AbortMultipartUpload",
            "s3:DeleteObject*",
            # Lets Dagster (and operational scripts running as this role) restore
            # objects that have aged into S3 Intelligent-Tiering's archive access
            # tiers, since GetObject on an archived object raises InvalidObjectState
            # until it is explicitly restored.
            "s3:RestoreObject",
        ],
        "Resource": [
            f"arn:aws:s3:::ol-data-lake-*-{stack_info.env_suffix}",
            f"arn:aws:s3:::ol-data-lake-*-{stack_info.env_suffix}/*",
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:GetBucketLocation",
            "s3:GetObject",
            "s3:ListBucket",
            "s3:PutObject",
            "s3:AbortMultipartUpload",
        ],
        "Resource": [
            f"arn:aws:s3:::ol-warehouse-results-{stack_info.env_suffix}",
            f"arn:aws:s3:::ol-warehouse-results-{stack_info.env_suffix}/*",
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:GetBucketLocation",
            "s3:GetObject",
            "s3:ListBucket",
            "s3:PutObject",
            "s3:AbortMultipartUpload",
            "s3:DeleteObject",
        ],
        "Resource": [
            f"arn:aws:s3:::*-{stack_info.env_suffix}-edxapp-courses",
            f"arn:aws:s3:::*-{stack_info.env_suffix}-edxapp-courses/*",
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:GetBucketLocation",
            "s3:GetObject*",
            "s3:ListBucket",
            "s3:PutObject",
            "s3:AbortMultipartUpload",
        ],
        "Resource": [
            f"arn:aws:s3:::{bucket_name}" for bucket_name in dagster_pipeline_buckets
        ]
        + [f"arn:aws:s3:::{bucket_name}/*" for bucket_name in dagster_pipeline_buckets],
    },
    {
        # A re-run of an IRx drop removes the drop's manifest before rewriting
        # any file, so IRx never sees a manifest next to a partial drop. Only
        # the manifest: the files themselves are overwritten in place.
        "Effect": "Allow",
        "Action": ["s3:DeleteObject"],
        "Resource": [f"arn:aws:s3:::{irx_export_bucket_name}/*/_MANIFEST.json"],
    },
]

athena_permissions: list[dict[str, str | list[str]]] = [
    {
        "Effect": "Allow",
        "Action": [
            "glue:TagResource",
            "glue:UnTagResource",
        ],
        "Resource": ["*"],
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
        "Resource": data_lake_glue_resources(stack_info.env_suffix),
    },
    *cross_environment_glue_denial(stack_info.env_suffix),
]


edxorg_program_credentials_role_assumption = {
    "Effect": "Allow",
    "Action": ["sts:AssumeRole"],
    "Resource": "arn:aws:iam::708756755355:role/mit-s3-edx-program-reports-access",
}

# ml's LLMClientFactory (client_class="bedrock", production only -- see
# dg_projects/ml/ml/resources/llm.py) needs IAM/IRSA auth to Bedrock, the
# same as gwarek's LLM_BACKEND=bedrock path. Deliberately the classic
# bedrock:InvokeModel* API, not Bedrock Mantle (bedrock-mantle:*, a
# newer/separate AWS service) -- Mantle currently lacks Guardrails,
# cross-Region inference, and intelligent prompt routing, and AWS's own
# guidance is to default new work to bedrock-runtime.
#
# Not scoped to Anthropic (contrast gwarek's identical statement, which
# is anthropic.*-only): SUMMARY_MODEL_VERSION is an env var ml's summarize.py
# reads at runtime, so switching model vendor for this asset is meant to be
# a config change, not an infra one. Mirrors learn_ai's identical
# unscoped-by-vendor foundation-model/inference-profile grant
# (learn_ai/__main__.py) for the same reason.
#
# Claude Sonnet 5 (and other newer models) can't be invoked by bare
# foundation-model ID on on-demand throughput -- Bedrock requires a
# cross-Region inference profile ID/ARN instead. Per AWS's own docs,
# granting an inference-profile resource ARN additionally requires
# granting the underlying foundation-model ARN in *every* Region the
# profile can route to -- a region wildcard covers that without
# hardcoding any model's current destination list, which AWS can change.
#
# Only ml's own role (dagster_ml_trust_role below) gets this.
#
# No aws-marketplace actions: Bedrock subscribes the account to a third-party
# model the first time anyone invokes it, and a run pod shouldn't be able to take
# out subscriptions. Moving ml to a model this account has never used takes one
# invocation by a person with those permissions first.
dagster_bedrock_permissions = [
    {
        "Effect": "Allow",
        "Action": [
            "bedrock:InvokeModel",
            "bedrock:InvokeModelWithResponseStream",
        ],
        "Resource": [
            "arn:aws:bedrock:*::foundation-model/*",
            f"arn:aws:bedrock:*:{aws_account.account_id}:inference-profile/*",
        ],
    },
]

# Combine all IAM permissions for Kubernetes IRSA role
dagster_iam_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        *dagster_s3_permissions,
        *athena_permissions,
        edxorg_program_credentials_role_assumption,
    ],
}
dagster_ml_iam_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        *dagster_s3_permissions,
        *athena_permissions,
        *dagster_bedrock_permissions,
    ],
}

parliament_config = {
    "RESOURCE_EFFECTIVELY_STAR": {"ignore_locations": []},
    "CREDENTIALS_EXPOSURE": {"ignore_locations": [{"actions": "sts:assumeRole"}]},
    # Parliament's RESOURCE_MISMATCH flags bedrock:InvokeModel* for not also
    # covering every ARN type the action supports (e.g. custom-model-deployment,
    # provisioned-model) -- those don't apply here; foundation-model and
    # inference-profile are the only two actually invoked (see
    # dagster_bedrock_permissions above). Mirrors gwarek's identical
    # suppression for the same reason.
    "RESOURCE_MISMATCH": {},
}

# Keep existing S3 buckets (they already exist and store important data)
# Migrated to OLBucket component for standardized management
dagster_runtime_bucket_config = S3BucketConfig(
    bucket_name=dagster_bucket_name,
    versioning_enabled=True,
    server_side_encryption_enabled=True,
    tags=aws_config.tags,
)
dagster_runtime_bucket = OLBucket(
    "dagster-runtime",
    config=dagster_runtime_bucket_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=f"dagster-{dagster_environment}",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="dagster-runtime-bucket-ownership-controls",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="dagster-runtime-bucket-versioning",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="dagster-runtime-bucket-server-side-encryption",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)

# Bucket to store gcs import of edxorg course tarballs
# Migrated to OLBucket component for standardized management
edxorg_courses_bucket_name = f"edxorg-{stack_info.env_suffix}-edxapp-courses"
edxorg_courses_bucket_config = S3BucketConfig(
    bucket_name=edxorg_courses_bucket_name,
    versioning_enabled=True,
    server_side_encryption_enabled=True,
    # edX.org course tarballs are cold archive data: safe for archive tiers.
    intelligent_tiering_archive_access_days=90,
    intelligent_tiering_deep_archive_access_days=180,
    tags=aws_config.tags,
)
edxorg_courses_bucket = OLBucket(
    "edxorg-courses",
    config=edxorg_courses_bucket_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=edxorg_courses_bucket_name,
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="edxorg-courses-bucket-ownership-controls",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="edxorg-courses-bucket-versioning",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="edxorg-courses-bucket-server-side-encryption",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)

# Nightly drop for MIT Institutional Research (IRx), replacing the three legacy
# mitx-etl-* buckets, laid out as {deployment}/{YYYYMMDD}/. Every night is a full
# re-export, so drops expire instead of accumulating the way they do in the
# legacy buckets, none of which expires anything (54-87 TB each as of 2026-08-30).
#
# Course tarballs are not part of a drop. Each exported version is copied once
# to courses/{deployment}/{course_id}/{sha256}.xml.tar.gz and every night's
# manifest points at the newest one, so they must outlive the drops. A lifecycle
# filter can't exclude a prefix, hence one expiry rule per deployment prefix.
IRX_EXPORT_DEPLOYMENTS = ("mitx", "mitxonline", "xpro")
irx_export_bucket = OLBucket(
    "irx-export",
    config=S3BucketConfig(
        bucket_name=irx_export_bucket_name,
        versioning_enabled=False,
        server_side_encryption_enabled=True,
        # Drops expire at 90 days, which is when tiering would first move them.
        # courses/ tiers through its own rule below.
        intelligent_tiering_enabled=False,
        lifecycle_rules=[
            *(
                s3.BucketLifecycleConfigurationRuleArgs(
                    id=f"expire-{deployment}-nightly-drops",
                    status="Enabled",
                    filter=s3.BucketLifecycleConfigurationRuleFilterArgs(
                        prefix=f"{deployment}/"
                    ),
                    expiration=s3.BucketLifecycleConfigurationRuleExpirationArgs(
                        days=90
                    ),
                )
                for deployment in IRX_EXPORT_DEPLOYMENTS
            ),
            # Only the newest version of a course is in a manifest, so older
            # copies go cold. Same 90 days as the landing zone they're copied from.
            s3.BucketLifecycleConfigurationRuleArgs(
                id="tier-course-exports",
                status="Enabled",
                filter=s3.BucketLifecycleConfigurationRuleFilterArgs(prefix="courses/"),
                transitions=[
                    s3.BucketLifecycleConfigurationRuleTransitionArgs(
                        days=90,
                        storage_class="INTELLIGENT_TIERING",
                    )
                ],
            ),
        ],
        tags=aws_config.tags,
    ),
)

# Lifecycle rules for the three legacy mitx-etl-* export buckets. None of them
# is created by Pulumi -- they predate this repo and no project declares them --
# but BucketLifecycleConfiguration is keyed on the bucket name, so the policy can
# be managed here without adopting the buckets themselves. They live alongside
# irx_export_bucket because this stack already owns the IRx delivery path and the
# mitx-etl-* grants below; when the facade's parallel run passes and the legacy
# drop is retired, these go with it.
#
# All three were 100% STANDARD with no lifecycle configuration at all as of
# 2026-09-24: 78.0 TB, 5.5 TB and 441 GB, ~$1,932/mo combined.
#
# Deliberately not INTELLIGENT_TIERING: the access pattern here is known (a drop
# is read by the ETL shortly after it lands and then never again), so paying
# $0.0025 per 1,000 objects/mo to have S3 rediscover that is waste.
LEGACY_ETL_EXPORT_BUCKETS = {
    # Still written nightly -- 20260923/ landed the day before this was added.
    # A drop is ~103 GB, dominated by a single studentmodule_query.csv, and every
    # night is a full re-export, so the bucket only grows.
    #
    # GLACIER_IR rather than GLACIER or DEEP_ARCHIVE: those two make an object
    # unreadable until an asynchronous restore completes (3-5h and 12-48h
    # respectively), which would turn any IRx backfill into a multi-day job.
    # GLACIER_IR keeps GetObject working at millisecond latency for 6x less than
    # STANDARD, and the retrieval fee only applies if something actually re-reads
    # the cold window.
    "mitx-etl-residential-live-mitx-production": [
        s3.BucketLifecycleConfigurationRuleArgs(
            id="tier-cold-export-drops",
            status="Enabled",
            # Course tarballs in here run 2-64 KB, and IA and GLACIER_IR bill a
            # 128 KB minimum per object -- tiering those would cost more than
            # leaving them in STANDARD. S3 already refuses to transition objects
            # under 128 KB to these classes; saying so explicitly keeps the rule
            # honest about what it does and does not touch.
            filter=s3.BucketLifecycleConfigurationRuleFilterArgs(
                object_size_greater_than=131071,
            ),
            transitions=[
                s3.BucketLifecycleConfigurationRuleTransitionArgs(
                    days=30,
                    storage_class="STANDARD_IA",
                ),
                s3.BucketLifecycleConfigurationRuleTransitionArgs(
                    days=90,
                    storage_class="GLACIER_IR",
                ),
            ],
        ),
        # The nightly studentmodule export is a 61 GB multipart upload. There are
        # no orphaned parts today, but without this rule a single failed night
        # would bill at STANDARD forever and never appear in a LIST.
        s3.BucketLifecycleConfigurationRuleArgs(
            id="abort-incomplete-multipart-uploads",
            status="Enabled",
            abort_incomplete_multipart_upload=s3.BucketLifecycleConfigurationRuleAbortIncompleteMultipartUploadArgs(
                days_after_initiation=7,
            ),
        ),
    ],
    # Dead: last drop 2025-10-31.
    "mitx-etl-xpro-qa-mitxpro-qa": [
        s3.BucketLifecycleConfigurationRuleArgs(
            id="archive-dead-qa-exports",
            status="Enabled",
            # New S3 lifecycle configurations skip objects under 128 KiB for
            # every storage class by default, including DEEP_ARCHIVE. Keep the
            # cutoff explicit because these 2-64 KiB course tarballs are 68% of
            # this bucket's objects but only 0.01% of its bytes; archiving them
            # would add 40 KiB of billable metadata and transition charges.
            filter=s3.BucketLifecycleConfigurationRuleFilterArgs(
                object_size_greater_than=131072,
            ),
            transitions=[
                s3.BucketLifecycleConfigurationRuleTransitionArgs(
                    days=0,
                    storage_class="DEEP_ARCHIVE",
                ),
            ],
        ),
    ],
    # Dead: last drop 2023-10-25.
    "mitx-etl-current-residential-live-mitx-qa": [
        s3.BucketLifecycleConfigurationRuleArgs(
            id="archive-dead-qa-exports",
            status="Enabled",
            # New S3 lifecycle configurations skip objects under 128 KiB for
            # every storage class by default, including DEEP_ARCHIVE. Keep the
            # cutoff explicit to prevent small course tarballs from incurring
            # 40 KiB of billable metadata and transition charges if the default
            # behavior changes.
            filter=s3.BucketLifecycleConfigurationRuleFilterArgs(
                object_size_greater_than=131072,
            ),
            transitions=[
                s3.BucketLifecycleConfigurationRuleTransitionArgs(
                    days=0,
                    storage_class="DEEP_ARCHIVE",
                ),
            ],
        ),
    ],
}

# Bucket names are globally unique and every dagster stack points at the same AWS
# account, so only one stack may declare these.
if stack_info.env_suffix == "production":
    for legacy_bucket_name, legacy_bucket_rules in LEGACY_ETL_EXPORT_BUCKETS.items():
        s3.BucketLifecycleConfiguration(
            f"{legacy_bucket_name}-lifecycle",
            bucket=legacy_bucket_name,
            rules=legacy_bucket_rules,
        )


# IRx reads with the static key of an IAM user created by hand in 2022, which is
# what Simeon is configured with. Its read policy and attachment were made in the
# console too and were adopted into this stack by import (#5822). The user itself
# stays unmanaged. The mitx-etl-* grants cover the legacy_openedx drop, which is
# the only delivery path to IRx until the facade's parallel run passes.
if stack_info.env_suffix == "production":
    irx_user_name = "institutional-research-edx-data-exports-access"
    irx_read_policy = iam.Policy(
        "irx-edx-data-extracts-read-only",
        name="edx-data-extracts-read-only",
        path="/",
        policy=json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Sid": "VisualEditor0",
                        "Effect": "Allow",
                        "Action": [
                            "s3:GetObjectAcl",
                            "s3:GetObject",
                            "s3:GetObjectVersionTagging",
                            "s3:GetObjectVersionAcl",
                            "s3:GetObjectTagging",
                            "s3:GetObjectVersion",
                        ],
                        "Resource": [
                            "arn:aws:s3:::mitx-etl-*/*",
                            "arn:aws:s3:::*production-edxapp-tracking/*",
                            f"arn:aws:s3:::{irx_export_bucket_name}/*",
                        ],
                    },
                    {
                        "Sid": "VisualEditor1",
                        "Effect": "Allow",
                        "Action": ["s3:ListBucketVersions", "s3:ListBucket"],
                        "Resource": [
                            "arn:aws:s3:::mitx-etl-*",
                            "arn:aws:s3:::*production-edxapp-tracking",
                            f"arn:aws:s3:::{irx_export_bucket_name}",
                        ],
                    },
                ],
            }
        ),
        opts=ResourceOptions(protect=True),
    )
    iam.UserPolicyAttachment(
        "irx-edx-data-extracts-read-only-attachment",
        user=irx_user_name,
        policy_arn=irx_read_policy.arn,
        opts=ResourceOptions(protect=True),
    )


# Security group for RDS database - updated to allow Kubernetes pod access
dagster_db_security_group = ec2.SecurityGroup(
    f"dagster-db-access-{stack_info.env_suffix}",
    name=f"ol-etl-db-access-{stack_info.env_suffix}",
    description="Access from the data VPC to the Dagster database",
    ingress=[
        ec2.SecurityGroupIngressArgs(
            security_groups=[
                vault_stack.require_output("vault_server")["security_group"],
            ],
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Access from Vault for database backend",
        ),
        ec2.SecurityGroupIngressArgs(
            cidr_blocks=k8s_pod_subnet_cidrs,
            protocol="tcp",
            from_port=DEFAULT_POSTGRES_PORT,
            to_port=DEFAULT_POSTGRES_PORT,
            description="Access from Kubernetes pods in data cluster",
        ),
    ],
    tags=aws_config.tags,
    vpc_id=data_vpc["id"],
)

# Keep existing RDS database (Dagster metadata storage)
rds_defaults = defaults(stack_info)["rds"]
# This stack used to opt out of all three of the house RDS monitoring defaults
# (monitoring_profile_name, enhanced_monitoring_interval=60,
# performance_insights_enabled=True). Only the Enhanced Monitoring opt-out is left; see
# below for why it stays.
#
# The CloudWatch alarm profile is back on the house default, which resolves per
# environment in lib/stack_defaults.py -- "production" here, "qa" on QA, "ci" (actions
# disabled) on CI. 19 live production databases already carry it and this one did not,
# so until now the Dagster metadata DB had no host-level alarms at all. (21 alarm sets
# exist; two of them, bootcamps-db-applications-production and devlake-db-production,
# have no matching RDS instance and sit in INSUFFICIENT_DATA -- alarms that outlived
# their databases, tracked separately.)
#
# The threshold review this was waiting on is done, against 30 days spanning both the
# ol-data-platform retry storm and the 2026-08-10 exhaustion. Enabling it is worth
# doing with clear eyes, because most of the profile does nothing on this instance --
# five of the six alarms never fire across that window, including at its worst moments:
#
#   CPUUtilization    >90% for 6 consecutive 5-min periods. Peak 5-min average 97.1%
#                     on 08-11, but the longest consecutive run above 90% is 3. No fire.
#   WriteLatency      >100ms for 6 consecutive. Only 5 breaching datapoints in the
#                     worst 10-hour window, never 6 in a row. No fire.
#   ReadLatency       >20ms for 2 consecutive. One datapoint at 27.5ms; the next
#                     highest is 15.7ms. Missed by a single datapoint -- the tightest
#                     of the six, and the one most likely to start firing if read
#                     latency degrades at all.
#   FreeStorageSpace  <5 GB. Minimum over 30 days is 37.6 GB. A genuine last-resort
#                     backstop rather than dead weight, but note storage autoscaling
#                     (max_allocated_storage 1000) is the real protection: this can
#                     only fire once autoscaling has hit that ceiling.
#   EBSIOBalance%     GONE. It was in the profile when this list was written, pinned
#                     at 99 against a threshold of 75 because it is a burst-bucket
#                     metric and every RDS instance here is gp3, which has no burst
#                     bucket. Removed from the production profile in
#                     components/aws/database.py, so this stack no longer creates it
#                     and neither do the 19 peers that did.
#   DiskQueueDepth    >10 for 2 consecutive. The one that works, and the reason this
#                     is on: 84 of 120 5-min datapoints breached during 2026-08-08/09,
#                     roughly 40 hours ahead of the connection exhaustion.
#
# DiskQueueDepth is also the noisy one, and that is accepted rather than overlooked. In
# the current healthy regime it breaches on isolated ~hourly IO spikes, with one
# adjacent pair in the five days sampled -- so expect it to fire and self-clear around
# once a week. That matches a peer: the same alarm on ol-mitlearn-db-production logged
# 10 state transitions in 30 days, while on edxapp-db-mitx-production it logged none.
# Sizing it per instance needs a threshold-override hook that OLPostgresDBConfig does
# not have; the profile is chosen wholesale by name.
#
# Alarms do auto-resolve. OLCloudWatchAlarmSimpleRDS sets ok_actions=alarm_actions
# (components/aws/cloudwatch.py:212), so the ALARM->OK transition reaches the same SNS
# topic and Rootly closes the incident. An earlier draft of this comment claimed
# otherwise and was wrong.
#
# Not covered by the profile at all: FreeableMemory, which has no alarm in any house
# profile. Observed floor here is 29.8 GB of 64 GB, so nothing urgent.
#
# Enhanced Monitoring stays off. Unlike Performance Insights it is not free -- the OS
# metric stream bills as CloudWatch Logs ingestion at a 60s interval -- and it answers a
# question we are not asking. The gap here was never host-level CPU/disk; it was which
# queries and wait events were on the database, which is exactly what PI covers.
rds_defaults["enhanced_monitoring_interval"] = 0
# Performance Insights, back on -- production only.
#
# The PgBouncer exporter added in #5426 gives the pool's view of connections; it cannot
# say what those connections were *doing*. With PI off there was no way to attribute the
# 2026-08-10 event -- 4989 connections held for 88 minutes -- to a query, a lock, or a
# checkpoint, and no way to tell a slow-query pileup from a leak the next time it
# happens. PI's DBLoad-by-wait-event is the database-side counterpart to PgBouncer's
# maxwait, which is the signal the pool alerts turn on.
#
# Free, and no reboot. Performance Insights includes 7 days of history and 1M API
# requests/month at no charge, and retention comes from the house production default at
# exactly that 7 days -- raising it, or switching Database Insights from Standard to
# Advanced mode (which forces 15-month retention), is what starts costing money.
# Toggling PI on an instance does not require a reboot, so this applies in place.
#
# Gated on the environment because the surrounding rds_defaults edits are unconditional
# and QA and CI are live stacks with real instances -- ol-etl-db-qa and ol-etl-db-ci
# would both pick this up otherwise. Both support PI and previewed clean, so this is a
# scope choice rather than a compatibility one: the incident being instrumented is on
# production, and the QA/CI instances can be turned on deliberately when something
# actually needs them.
if stack_info.env_suffix == "production":
    rds_defaults["performance_insights_enabled"] = True
rds_defaults["use_blue_green"] = False
rds_defaults["read_replica"] = None
rds_defaults["instance_size"] = (
    dagster_config.get("db_instance_type") or rds_defaults["instance_size"]
)
dagster_db_config = OLPostgresDBConfig(
    db_name="dagster",
    instance_name=f"ol-etl-db-{stack_info.env_suffix}",
    max_storage=1000,
    password=get_config("dagster:db_password"),
    security_groups=[dagster_db_security_group],
    subnet_group_name=data_vpc["rds_subnet"],
    tags=aws_config.tags,
    **rds_defaults,
)
dagster_db = OLAmazonDB(dagster_db_config)

# Keep existing Vault database backend
dagster_db_vault_backend_config = OLVaultPostgresDatabaseConfig(
    db_name=dagster_db_config.db_name,
    mount_point=f"{dagster_db_config.engine}-dagster",
    db_admin_username=dagster_db_config.username,
    db_admin_password=get_config("dagster:db_password"),
    db_host=dagster_db.db_instance.address,
)
dagster_db_vault_backend = OLVaultDatabaseBackend(dagster_db_vault_backend_config)


# ============================================================================
# Kubernetes Deployment using Helm
# ============================================================================

# The user-deployments chart runs every code location in a release, and the runs
# they launch, as one service account, so a location that needs an identity of its
# own gets a release of its own. The release and the service account share a name.
DEFAULT_USER_CODE_RELEASE = "dagster-user-code"
# Bedrock, Vertex AI and Azure OpenAI
ML_USER_CODE_RELEASE = "dagster-ml"
# k8s_job_executor: the run worker creates a Job per step. No other location
# touches the Kubernetes API; run pods are created by the daemon, as "dagster".
LAKEHOUSE_USER_CODE_RELEASE = "dagster-lakehouse"
# BigQuery and the Google Analytics and Search Console APIs
DATA_LOADING_USER_CODE_RELEASE = "dagster-data-loading"
USER_CODE_RELEASE_BY_LOCATION = {
    "ml": ML_USER_CODE_RELEASE,
    "lakehouse": LAKEHOUSE_USER_CODE_RELEASE,
    "data_loading": DATA_LOADING_USER_CODE_RELEASE,
}
USER_CODE_RELEASES = [
    DEFAULT_USER_CODE_RELEASE,
    ML_USER_CODE_RELEASE,
    LAKEHOUSE_USER_CODE_RELEASE,
    DATA_LOADING_USER_CODE_RELEASE,
]

# Dagster pipelines can run for several hours (e.g. bulk edxorg S3 loads).
# The AWS default of 1 hour causes ExpiredToken errors mid-pipeline.
# 12 hours (the AWS maximum) gives ample headroom for all workloads.
DAGSTER_IRSA_SESSION_SECONDS = 43200

# OLEKSAuthBinding for IRSA and Vault K8s auth
dagster_auth_binding = OLEKSAuthBinding(
    OLEKSAuthBindingConfig(
        application_name="dagster",
        namespace=dagster_namespace,
        stack_info=stack_info,
        aws_config=aws_config,
        iam_policy_document=dagster_iam_policy_document,
        vault_policy_path=Path(__file__).parent.joinpath("dagster_server_policy.hcl"),
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        irsa_service_account_name=[
            "dagster",
            DEFAULT_USER_CODE_RELEASE,
            LAKEHOUSE_USER_CODE_RELEASE,
            DATA_LOADING_USER_CODE_RELEASE,
        ],
        vault_sync_service_account_names=[
            "dagster",
            "dagster-vault",
            *USER_CODE_RELEASES,
        ],
        k8s_labels=k8s_global_labels,
        parliament_config=parliament_config,
        irsa_max_session_duration=DAGSTER_IRSA_SESSION_SECONDS,
    )
)

# The code locations' own Vault role, so that their logins can have a shorter TTL
# than the Vault Secrets Operator's, which stays on the "dagster" role above:
# Dagster's Postgres login is revoked when the operator's Vault login ends. A
# step's database logins end with its Vault login too, so this TTL has to outlast
# the longest run, which run_monitoring.max_runtime_seconds in
# dagster_instance.yaml caps at two days. The accounts stay bound to "dagster"
# until no running pod still asks for it.
DAGSTER_CODE_VAULT_TOKEN_TTL_SECONDS = 3 * 24 * 60 * 60
dagster_code_vault_role = vault.kubernetes.AuthBackendRole(
    f"dagster-code-k8s-vault-auth-backend-role-{stack_info.env_suffix}",
    role_name="dagster-code",
    backend=cluster_stack.require_output("vault_auth_endpoint"),
    bound_service_account_names=USER_CODE_RELEASES,
    bound_service_account_namespaces=[dagster_namespace],
    token_policies=[dagster_auth_binding.vault_policy.name],
    token_ttl=DAGSTER_CODE_VAULT_TOKEN_TTL_SECONDS,
    token_max_ttl=DAGSTER_CODE_VAULT_TOKEN_TTL_SECONDS,
)

dagster_ml_iam_policy = iam.Policy(
    f"dagster-ml-policy-{stack_info.env_suffix}",
    name=f"dagster-ml-policy-{stack_info.env_suffix}",
    path=f"/ol-data/dagster-ml-policy-{stack_info.env_suffix}/",
    policy=lint_iam_policy(
        dagster_ml_iam_policy_document,
        stringify=True,
        parliament_config=parliament_config,
    ),
    description="AWS access for the Dagster ml code location, including Bedrock",
    tags=aws_config.tags,
)
dagster_ml_trust_role = OLEKSTrustRole(
    f"dagster-ml-irsa-trust-role-{stack_info.env_suffix}",
    role_config=OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        description="Trust role for the Dagster ml code location",
        policy_operator="StringEquals",
        role_name=ML_USER_CODE_RELEASE,
        service_account_name=ML_USER_CODE_RELEASE,
        service_account_namespace=dagster_namespace,
        max_session_duration=DAGSTER_IRSA_SESSION_SECONDS,
        tags=aws_config.tags,
    ),
)
dagster_ml_iam_policy_attachment = iam.RolePolicyAttachment(
    f"dagster-ml-irsa-policy-attach-{stack_info.env_suffix}",
    policy_arn=dagster_ml_iam_policy.arn,
    role=dagster_ml_trust_role.role.name,
)
user_code_role_arns = {
    DEFAULT_USER_CODE_RELEASE: dagster_auth_binding.irsa_role.arn,
    LAKEHOUSE_USER_CODE_RELEASE: dagster_auth_binding.irsa_role.arn,
    DATA_LOADING_USER_CODE_RELEASE: dagster_auth_binding.irsa_role.arn,
    ML_USER_CODE_RELEASE: dagster_ml_trust_role.role.arn,
}

if dagster_auth_binding.iam_policy is None:
    msg = "Dagster's auth binding must create an IAM policy for the Vault AWS role"
    raise ValueError(msg)
dagster_vault_iam_role = vault.aws.SecretBackendRole(
    f"ol-mitopen-iam-permissions-vault-policy-{stack_info.env_suffix}",
    name="dagster",
    backend="aws-mitx",
    credential_type="iam_user",
    iam_tags={"OU": "data", "vault_managed": "True"},
    policy_arns=[dagster_auth_binding.iam_policy.arn],
)


# Create Vault secrets for Dagster configuration
dagster_dbt_secrets = OLVaultK8SSecret(
    f"dagster-k8s-dbt-secrets-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        dest_secret_labels=k8s_global_labels.model_dump(),
        dest_secret_name="dagster-dbt-secrets",  # pragma: allowlist secret  # noqa: S106
        exclude_raw=True,
        excludes=[".*"],
        labels=k8s_global_labels.model_dump(),
        mount="secret-data",
        mount_type="kv-v1",
        name="dagster-dbt-secrets",
        namespace=dagster_namespace,
        path="dagster-dbt-creds",
        refresh_after="1m",
        templates={
            "DBT_TRINO_USERNAME": '{{ get .Secrets "username" }}',
            "DBT_TRINO_PASSWORD": '{{ get .Secrets "password" }}',
        },
        vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(depends_on=[dagster_auth_binding]),
)

# The DSN is created by the ol-infrastructure-sentry stack, which owns the
# Sentry project and its client key, so Pulumi manages the value end to end and
# nobody has to hand-write it into Vault. secret-data is a pre-existing kv-v1
# mount shared by the other Dagster secrets, so only the secret itself is
# declared here, not the mount.
dagster_sentry_vault_secret = vault.generic.Secret(
    f"dagster-sentry-dsn-{stack_info.env_suffix}",
    path="secret-data/dagster/sentry",
    data_json=sentry_stack.require_output("dagster_sentry_dsn").apply(
        lambda dsn: json.dumps({"dsn": dsn})
    ),
    opts=ResourceOptions(delete_before_replace=True),
)

# The ol-data-platform GitHub App, which ol_orchestrate's GithubApiClientFactory
# authenticates as. Production only: the App writes to real repositories (it
# commits access-forge's user list to main without review), and every Dagster
# asset that uses it is registered in all environments with only its schedule
# gated to production. Leaving the key out of QA and CI is what stops a hand-run
# materialization there from writing to GitHub. Only what the resource reads is
# written; client_id is for OAuth flows it does not use.
if stack_info.env_suffix == "production":
    dagster_github_app_secrets = read_yaml_secrets(Path("ol_data/global.yaml"))[
        "github"
    ]
    vault.generic.Secret(
        f"dagster-github-app-{stack_info.env_suffix}",
        path="secret-data/pipelines/github-app",
        data_json=json.dumps(
            {
                key: dagster_github_app_secrets[key]
                for key in ("app_id", "installation_id", "private_key")
            }
        ),
        opts=ResourceOptions(delete_before_replace=True),
    )

# MIT Learn's YouTube Data API key, for the data_loading YouTube dlt source. The
# source reads it from Vault in the qa and production dlt profiles only, so the
# other stacks don't get it. Copied out of the mitlearn SOPS file rather than
# granting this policy MIT Learn's own mount, so the two share one key (and its
# daily quota) without dagster being able to read the rest of Learn's secrets.
#
# Production also gets the credentials the source reads caption tracks with:
# the OAuth client made by hand in mitol01 and a refresh token per channel, a
# mapping of a label to a token (see the gcp stack's README, "YouTube captions
# for the data platform"). Production only, because the captions quota is the
# client's project's for the day and a QA run would spend it too. Without them
# the source loads no transcripts.
if stack_info.env_suffix in ("qa", "production"):
    youtube_secrets = {
        "developer_key": read_yaml_secrets(
            Path(f"mitlearn/secrets.{stack_info.env_suffix}.yaml")
        )["youtube_developer_key"]
    }
    if stack_info.env_suffix == "production":
        youtube_captions = read_yaml_secrets(
            Path("ol_data/youtube_captions.production.yaml")
        )
        youtube_secrets.update(
            {
                key: youtube_captions[key]
                for key in (
                    "captions_client_id",
                    "captions_client_secret",
                    "captions_refresh_tokens",
                )
            }
        )
    vault.generic.Secret(
        f"dagster-youtube-{stack_info.env_suffix}",
        path="secret-data/pipelines/youtube",
        data_json=json.dumps(youtube_secrets),
        opts=ResourceOptions(delete_before_replace=True),
    )

# The Google Ads API credentials for the data_loading Google Ads dlt source.
# Copied from the google_ads_optimization Concourse pipeline's secret so the
# source pulls from the same manager account (the service account's access to it
# is granted in Google Ads, not GCP). Production only: that pipeline uses this
# credential to apply bid changes, so it can write to the live ad accounts, and
# QA Vault is readable by every QA code location and by QA Concourse. Same
# reasoning as the GitHub App above.
if stack_info.env_suffix == "production":
    google_ads_secrets = read_yaml_secrets(
        Path("concourse/operations.production.yaml")
    )["pipelines"]["main/google_ads_optimization"]
    vault.generic.Secret(
        f"dagster-google-ads-{stack_info.env_suffix}",
        path="secret-data/pipelines/google_ads",
        data_json=json.dumps(
            {
                key: google_ads_secrets[key]
                for key in (
                    "google_ads_json",
                    "google_developer_token",
                    "google_manager_account",
                )
            }
        ),
        opts=ResourceOptions(delete_before_replace=True),
    )

# A private app token per HubSpot portal, for the data_loading HubSpot
# dlt source (ol_dlt.sources.hubspot reads <deployment>_private_app_token).
# Production only: both portals are the production CRMs, and their inventory
# units omit QA, so a QA load would copy real contacts into the QA lake.
if stack_info.env_suffix == "production":
    hubspot_secrets = read_yaml_secrets(Path("ol_data/hubspot.production.yaml"))
    vault.generic.Secret(
        f"dagster-hubspot-{stack_info.env_suffix}",
        path="secret-data/pipelines/hubspot",
        data_json=json.dumps(
            {
                f"{deployment}_private_app_token": hubspot_secrets[
                    f"{deployment}_private_app_token"
                ]
                for deployment in ("mitxonline", "xpro")
            }
        ),
        opts=ResourceOptions(delete_before_replace=True),
    )

# The Zendesk OAuth client (client_credentials grant) for the data_loading
# Zendesk dlt source, which reads id, secret and token_url from this path in its
# qa and production profiles. Production only: the token acts as the Zendesk
# admin who created the client and reads every ticket, comment and user, and QA
# Vault is readable by every QA code location and by QA Concourse. The unit is
# `qa: mirror`, so QA has no load that needs it.
if stack_info.env_suffix == "production":
    zendesk_oauth_client = read_yaml_secrets(Path("ol_data/zendesk.production.yaml"))
    vault.generic.Secret(
        f"dagster-zendesk-{stack_info.env_suffix}",
        path="secret-data/pipelines/zendesk",
        data_json=json.dumps(
            {
                "id": zendesk_oauth_client["client_id"],
                "secret": zendesk_oauth_client["client_secret"],
                "token_url": zendesk_oauth_client["token_url"],
            }
        ),
        opts=ResourceOptions(delete_before_replace=True),
    )

# Sentry DSN for the code locations and run workers. Its own secret because an
# OLVaultK8SSecret reads a single Vault path, and the DSN is owned by the sentry
# stack.
dagster_sentry_secrets = OLVaultK8SSecret(
    f"dagster-k8s-sentry-secrets-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        dest_secret_labels=k8s_global_labels.model_dump(),
        dest_secret_name="dagster-sentry-secrets",  # pragma: allowlist secret  # noqa: S106
        exclude_raw=True,
        excludes=[".*"],
        labels=k8s_global_labels.model_dump(),
        mount="secret-data",
        mount_type="kv-v1",
        name="dagster-sentry-secrets",
        namespace=dagster_namespace,
        path="dagster/sentry",
        refresh_after="1m",
        templates={
            "SENTRY_DSN": '{{ get .Secrets "dsn" }}',
        },
        vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        depends_on=[dagster_auth_binding, dagster_sentry_vault_secret]
    ),
)

# Create Vault dynamic secret for database credentials
dagster_db_secret = OLVaultK8SSecret(
    f"dagster-k8s-db-secret-{stack_info.env_suffix}",
    resource_config=OLVaultK8SDynamicSecretConfig(
        dest_secret_labels=k8s_global_labels.model_dump(),
        dest_secret_name="dagster-postgresql-secret",  # pragma: allowlist secret  # noqa: S106
        labels=k8s_global_labels.model_dump(),
        mount="postgres-dagster",
        name="dagster-postgresql-secret",
        namespace=dagster_namespace,
        path="creds/app",
        refresh_after="1h",
        # Restart PgBouncer when credentials rotate so the init container
        # re-renders pgbouncer.ini with fresh credentials.
        restart_target_kind="Deployment",
        restart_target_name="dagster-pgbouncer",
        # The Vault role is the last path segment (creds/app); revoke the
        # lease on delete so credentials don't outlive this resource.
        revoke_on_delete=True,
        vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
        # Map Vault's fields to both Dagster Helm chart format and environment variables
        templates={
            "postgresql-password": "{{ .Secrets.password }}",
            "DAGSTER_PG_PASSWORD": "{{ .Secrets.password }}",
            "DAGSTER_PG_USER": "{{ .Secrets.username }}",
        },
    ),
    opts=ResourceOptions(depends_on=[dagster_auth_binding]),
)

# ============================================================================
# Standalone PgBouncer for RDS connection pooling
# ============================================================================
# Uses ghcr.io/cloudnative-pg/pgbouncer which reads /etc/pgbouncer/pgbouncer.ini.
# An init container renders the config template by substituting credentials from the
# Vault-managed dagster-postgresql-secret before PgBouncer starts.
#
# auth_type=any: PgBouncer accepts all inbound connections without client auth.
# This is safe because the Service is ClusterIP (namespace-internal only) and
# real scram-sha-256 auth is enforced on the backend connection to RDS via the
# user/password embedded in the [databases] DSN.

# Replica count is needed here to size the per-pod connection cap below, so it is
# resolved before the ConfigMap rather than next to the Deployment that consumes it.
#
# Production's 6 is not load-derived and the exporter now says so: over seven days the
# busiest replica peaked at 0.09 CPU cores and 35 active clients. PgBouncer is
# single-threaded, which is the usual reason to run several, but nothing here is close
# to needing the parallelism.
#
# The count is not free either. It divides the aggregate budget into per-pod caps, so at
# 6 replicas one pod saturates at 708 while 3540 connections sit unused on the other
# five -- and the binding limit is whichever pod saturates first, not the aggregate.
# That gap is real on QA, which measured 221 active servers on one replica against 4 on
# the other. Production was checked for the same skew before this re-tune and does not
# show it: instantaneous load spreads evenly (1-18 active per pod), so fewer/larger
# replicas is a live option rather than an urgent fix.
#
# Production took that option on 2026-08-25, 6 -> 4, and it is the first replica count
# on this stack derived from measurement rather than assumed. The binding constraint
# turned out to be max_client_conn rather than backends: maxSurge is 0 below, so a
# rollout runs on N-1 pods, and the peak client-socket count has to fit in
# (N-1) x max_client_conn. Backend demand does not bind at any plausible N -- six days
# of post-transaction-mode samples peaked at 13 concurrent in-flight backends across
# the whole fleet. Full derivation in Pulumi.Production.yaml.
pgbouncer_replica_count = dagster_config.get_int("pgbouncer_replica_count") or 2

# Cap the connections PgBouncer can open against RDS, in aggregate across every replica.
#
# Without this, nothing bounds the total. In session pool mode each client pins a server
# connection for its whole session, so the per-pod bound was
# min(max_client_conn, default_pool_size + reserve_pool_size) = 1500 -- which at 6
# replicas is 9000 possible backends against a hard max_connections of 5000. On
# 2026-08-10 the pool reached that limit and held it for 88 consecutive minutes
# (DatabaseConnections pinned at 4989 = 5000 - 5 reserved - 6 rdsadmin sessions), during
# which every new Dagster connection was refused and the daemon sat Pending behind 178
# run workers. PgBouncer was configured such that it could exhaust the database it
# exists to protect.
#
# Deriving from the instance class rather than hardcoding 5000 matters because
# max_connections tracks instance memory -- QA's db.m7g.large allows ~900, so a
# hardcoded production number would leave QA overcommitted by the same 1.8x.
# The headroom leaves room for superuser_reserved_connections, reserved_connections,
# RDS's own rdsadmin sessions, Vault credential rotation logins, ad-hoc psql, any
# future direct-to-RDS consumer such as a metrics exporter, and -- on instance classes
# below the 5000 cap -- the difference between total instance memory and the smaller
# DBInstanceClassMemory that RDS actually divides (see postgres_max_connections).
#
# That last term is the reason 0.85 is not as generous as it looks on the QA stack.
# postgres_max_connections computes 901 there but the instance really allows 832, so
# the resulting 764 aggregate leaves 68 connections rather than the ~135 the factor
# implies -- still comfortably clear of the ~11 reserved and administrative
# connections, but worth knowing before anyone raises this factor. Production is
# unaffected: the 5000 cap binds, so its figure is exact.
#
# Dividing by pgbouncer_replica_count makes the aggregate ceiling depend on the running
# pod count, which is why the Deployment below pins max_surge to 0.
DB_CONNECTION_HEADROOM_FACTOR = 0.85
pgbouncer_max_db_connections = int(
    postgres_max_connections(rds_defaults["instance_size"])
    * DB_CONNECTION_HEADROOM_FACTOR
    // pgbouncer_replica_count
)

# ConfigMap containing the pgbouncer.ini template; ${PGUSER} and ${PGPASSWORD}
# placeholders are substituted at pod start time by the init container.
pgbouncer_ini_template = dagster_db.db_instance.address.apply(
    lambda addr: "\n".join(
        [
            "[databases]",
            f"dagster = host={addr} port={DEFAULT_POSTGRES_PORT}"
            " dbname=dagster user=${PGUSER} password=${PGPASSWORD}",
            "",
            "[pgbouncer]",
            "listen_addr = 0.0.0.0",
            "listen_port = 5432",
            "auth_type = any",
            # Was session mode with no recorded rationale. Measured on QA,
            # 2026-08-19 ~16:26Z: 782 client connections against 759 backends, a
            # 1.03:1 ratio -- session mode was pinning one backend per client for
            # the life of the client's connection, so PgBouncer was doing no
            # multiplexing at all. It was a proxy with a connection limit, not a
            # pool.
            #
            # The pinning is worse than "one client, one backend" here because
            # Dagster's storages (event_log/run/schedule, see
            # dagster_instance.yaml) each hold their own SQLAlchemy QueuePool of
            # up to pool_size+max_overflow connections per process, and under
            # session mode every one of those client-side pooled connections that
            # QueuePool keeps idle-but-open stays pinned to a live RDS backend too
            # -- 16 long-lived processes (1 daemon, 2 webservers, 13 code
            # locations) times dozens of QueuePool connections each is most of
            # the 1:1 ratio above, before a single run worker is counted.
            #
            # The standard objection -- that Dagster's Postgres event-log watcher
            # needs LISTEN/NOTIFY, which transaction mode breaks -- does not
            # apply to the pinned version. Checked in the deployed venv:
            # dagster_postgres/event_log/event_log.py uses SqlPollingEventWatcher
            # (polling, not LISTEN/NOTIFY) and ol_orchestrate's
            # PooledPostgresEventLogStorage does not override watch(). store_event
            # still emits NOTIFY for version-skew compatibility with old readers,
            # but nothing LISTENs any more, and a bare NOTIFY is a single
            # statement that is harmless inside a pooled transaction.
            #
            # Two things transaction mode needs from Dagster's side, both already
            # true: isolation_level="AUTOCOMMIT" on every storage means each
            # statement is its own transaction, so a backend is never held idle
            # mid-transaction; and max_prepared_statements = 0 below means a
            # driver that tried server-side prepared statements would fail loudly
            # at prepare time rather than silently misbehave (psycopg2-binary,
            # the pinned driver, does not use them by default, so this is a
            # guard rail rather than a live constraint).
            #
            # Not yet addressed, tracked as follow-up rather than blocking this:
            # PooledPostgresEventLogStorage.optimize_for_webserver() SETs
            # statement_timeout on SQLAlchemy's "connect" event, which fires once
            # per QueuePool connection rather than once per PgBouncer transaction
            # -- in transaction mode that SET lands on whichever backend serves
            # the first transaction and is silently absent from every other
            # backend QueuePool's later checkouts get routed to, since
            # server_reset_query is empty (see below).
            #
            # max_db_connections stays the pool's single binding ceiling
            # regardless of pool_mode -- DagsterPgBouncerConnectionHeadroom
            # alerts on server connections as a fraction of it, and that
            # denominator relationship doesn't depend on how backends get
            # reused, only on there being one number that bounds them.
            "pool_mode = transaction",
            # Clients are cheap -- an accepted client that is waiting for a backend
            # costs a socket, not a connection to RDS -- and this number has to stay
            # well above max_db_connections or a saturated pool refuses clients
            # instead of queueing them. Observed peak is 35 on the busiest replica,
            # so 1500 is not a number the data argues about; it is deliberately far
            # larger than demand.
            "max_client_conn = 1500",
            # One binding ceiling, not three.
            #
            # These were 800 / 150 / 2000, all set before there was any feedback
            # signal. Seven days of 1-minute exporter samples (the exporter landed in
            # #5426) say what they are actually worth:
            #
            #   held server connections   flat 900, every sample, all week
            #   peak server_active        122 aggregate
            #   peak client_active        129 aggregate, 35 on one replica
            #   maxwait                   0 at every sample
            #   clients waiting           peaked at 1
            #
            # 900 was not demand. It is min_pool_size x 6 replicas -- a configured
            # constant, which is exactly what made CloudWatch DatabaseConnections
            # useless as a signal. Nine hundred backends were parked permanently to
            # serve a peak of 122, a 7:1 idle ratio, and the pool never once grew
            # past its own floor.
            #
            # min_pool_size 150 -> 40 keeps the whole measured per-replica peak (35)
            # warm, so nothing in normal operation waits on a connect, and drops the
            # parked total from 900 to 240.
            #
            # 40 -> 20, re-measured under transaction mode over 14 days ending
            # 2026-09-18 (clean history only; the event_logs autovacuum bug inflated
            # query time until 2026-09-03):
            #
            #   peak server_active, busiest replica   8 production, 12 QA
            #   held servers per replica              40 at every sample, both envs
            #   maxwait                               0 at every sample, both envs
            #
            # Neither pool grew past its floor once, so how fast a pool grows from
            # cold is still unmeasured. 20 does not depend on it: the floor only
            # costs connect latency when a replica needs more backends than it
            # holds, and 20 is still above every per-replica peak either
            # environment recorded. Cold growth is paid only for demand above
            # anything observed.
            #
            # default_pool_size and reserve_pool_size were dead numbers: 800 + 2000
            # per pod against a derived cap of 708 means max_db_connections already
            # bound first, so neither value could take effect on production. Rather
            # than pick new guesses, tie default_pool_size to the cap and disable the
            # reserve. With a single database and a single user the two settings act
            # on the same axis, so this makes the derived cap the only ceiling
            # instead of the smallest of three.
            #
            # That property is load-bearing beyond tidiness:
            # DagsterPgBouncerConnectionHeadroom alerts on server connections as a
            # fraction of pgbouncer_databases_max_connections. Any pool number set
            # below the cap would become the real ceiling while the alert kept
            # measuring against the old denominator, and the alert would go quietly
            # dead -- saturation would surface only as clients queueing, which is the
            # symptom the headroom rule exists to get ahead of.
            f"default_pool_size = {pgbouncer_max_db_connections}",
            "min_pool_size = 20",
            "reserve_pool_size = 0",
            # The aggregate ceiling. See the derivation above; this is the
            # only setting here that bounds total backends across replicas,
            # and it converts "exhaust RDS" into "queue inside PgBouncer",
            # which is the failure mode query_wait_timeout below is set high
            # enough to ride out.
            f"max_db_connections = {pgbouncer_max_db_connections}",
            "max_prepared_statements = 0",
            "server_connect_timeout = 15",
            # Dagster's storages run with AUTOCOMMIT isolation (see
            # dagster_instance.yaml) -- no multi-statement transaction is ever
            # left open, so there is no leftover transaction state for DISCARD
            # ALL to clean up, and skipping it avoids the latency and
            # disconnect-race window it would otherwise add on every reset.
            #
            # This does NOT cover connect-time session state: the webserver's
            # PooledPostgresEventLogStorage.optimize_for_webserver() SETs
            # statement_timeout via a SQLAlchemy "connect" event, which under
            # session mode landed once on a backend pinned to that client for
            # good, but under transaction mode only applies to whichever
            # backend served that QueuePool connection's first transaction --
            # every later transaction on the same client socket can land on a
            # different, unSET backend, and an empty reset query does nothing
            # to fix that because there is nothing PgBouncer knows to reset.
            # Tracked as follow-up rather than blocking this change.
            "server_reset_query =",
            # PgBouncer 1.25 defaults server_check_query to empty (disabled).
            # Re-enable it so PgBouncer verifies server connections are alive
            # before assigning them to clients. server_check_delay=30 means
            # any connection idle >30s is health-checked before use. Note:
            # server_check_delay=0 DISABLES checks (PgBouncer behavior since
            # v1.7 when the default was changed from 0 to 30).
            "server_check_query = ;",
            "server_check_delay = 30",
            # Proactively recycle backend connections every 30 min to prevent
            # stale connections accumulating.
            "server_lifetime = 1800",
            # Release idle backend connections after 2 min. This is
            # intentionally shorter than RDS's tcp_keepalives_idle (300s) so
            # PgBouncer always closes idle connections before RDS silently
            # terminates them, preventing zombie connections from being
            # assigned to clients.
            "server_idle_timeout = 120",
            # Raised well above the 120s default, but NOT disabled.
            #
            # The default was too short: during heavy RDS checkpoint I/O,
            # queries slow from milliseconds to seconds and the pool backs up,
            # and at 120s clients that can't immediately get a server
            # connection are disconnected with "server closed the connection
            # unexpectedly" in psycopg2. That pressure clears within 1-2
            # minutes, so the fix was to wait it out.
            #
            # This was previously 0, which disables the timeout entirely, and
            # that turned out to be a different failure rather than the absence
            # of one. A timeout is the only thing that breaks a pool deadlock:
            # when every server connection is held by a client that is itself
            # blocked waiting for a server connection, nothing is released
            # until something gives up. With 0, nothing ever gives up. QA sat
            # in exactly that state for days on 2026-08-17 -- all 764 backends
            # pinned, sv_idle 0, the oldest client queued 2.4 days, the daemon
            # frozen mid-backfill-cancellation -- and it could only be cleared
            # by deleting run workers by hand.
            #
            # 600s keeps the original intent with a large margin (5x the 1-2
            # minutes checkpoint pressure actually lasts) while restoring the
            # property that a wedged pool eventually unwedges itself. A client
            # that waits ten minutes for a connection is not going to be
            # rescued by waiting longer; it needs to fail so the pool can drain
            # and Dagster's own retry logic can take over.
            "query_wait_timeout = 600",
            # Dagster uses NullPool, so it opens a fresh connection per query
            # and every connection logs with age=0s. Measured on one production
            # pod: 27,738 lines in 3 minutes, ~154 lines/s per replica and
            # ~925/s across six, all of it shipped to Loki. The one line that
            # carries signal -- the per-minute `stats:` aggregate -- was 1 in
            # ~9,000. The pgbouncer_exporter sidecar now collects the same
            # connection counts as metrics, so these logs are pure cost.
            "log_connections = 0",
            "log_disconnections = 0",
            # Required by pgbouncer_exporter: its PostgreSQL driver sends
            # extra_float_digits on connect, and PgBouncer rejects unknown
            # startup parameters unless they are listed here.
            "ignore_startup_parameters = extra_float_digits",
            "application_name_add_host = 1",
            "",
        ]
    )
)

pgbouncer_config = kubernetes.core.v1.ConfigMap(
    f"dagster-pgbouncer-config-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-pgbouncer-config",
        namespace=dagster_namespace,
        labels=k8s_global_labels.model_dump(),
    ),
    data={"pgbouncer.ini.template": pgbouncer_ini_template},
    # The provider replaces this ConfigMap on any data change, and its name is fixed,
    # so the replacement can only be delete-then-create. Make that ordering explicit
    # rather than letting the default create-before-delete attempt fail on
    # "configmaps ... already exists" and recover on the retry.
    opts=ResourceOptions(depends_on=[dagster_db_secret], delete_before_replace=True),
)

# An init container renders the template above into pgbouncer.ini at pod start, so
# PgBouncer only ever reads this config once, when its pod boots. Updating the
# ConfigMap therefore changes nothing about a running pool -- and because the
# Deployment's pod template does not otherwise reference the ConfigMap's content,
# nothing rolls the pods either. A config edit deploys clean, reports success, and
# silently never takes effect.
#
# That is not hypothetical: it has now happened twice. max_db_connections (#5426)
# only became live because someone manually restarted the deployment, and
# query_wait_timeout = 600 (#5454) sat inert in production and QA -- ConfigMaps
# showing 600, all eight running pods still on 0 -- until the pods were restarted
# by hand after the fact. The deadlock protection that change exists to provide was
# absent for as long as nobody thought to check SHOW CONFIG.
#
# Injecting the rendered template's hash into the pod template makes a config edit
# roll the pods the same way an image change would. This mirrors
# dagster_instance_checksum_annotation further down, which exists for exactly this
# reason on the other ConfigMap mounted into these pods (#5373).
#
# The hash is stable across deploys that change nothing: the template embeds
# ${PGUSER}/${PGPASSWORD} as literal placeholders rather than resolved credentials,
# so Vault rotation does not perturb it, and the only inputs that move it are the
# RDS address and the pool settings themselves.
pgbouncer_config_checksum_annotation = {
    "checksum/ol-pgbouncer-config": pgbouncer_ini_template.apply(
        lambda template: hashlib.sha256(template.encode()).hexdigest()
    ),
}

# PgBouncer Deployment; replica count (default 2, for HA) is resolved above.
pgbouncer_deployment = kubernetes.apps.v1.Deployment(
    f"dagster-pgbouncer-deployment-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-pgbouncer",
        namespace=dagster_namespace,
        labels=dagster_workload_labels(Component.pgbouncer),
        annotations={
            "pulumi.com/patchForce": "true",
        },
    ),
    spec=kubernetes.apps.v1.DeploymentSpecArgs(
        replicas=pgbouncer_replica_count,
        # max_db_connections above is sized as budget / pgbouncer_replica_count, so the
        # aggregate ceiling only holds while the running pod count stays at or below the
        # desired replica count. Kubernetes' default 25% maxSurge would allow 8 pods in
        # production and 3 in QA during a rollout -- 5664 and 1146 backends, both past
        # the database limit the cap exists to respect, and reached precisely while
        # rolling out a change to this Deployment. Surge to zero and replace in place.
        strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
            type="RollingUpdate",
            rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                max_surge=0,
                max_unavailable=1,
            ),
        ),
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={
                "component": "pgbouncer",
                **dagster_selector_labels,
            },
        ),
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels={
                    "component": "pgbouncer",
                    **dagster_workload_labels(Component.pgbouncer),
                },
                # Rolls these pods when the pgbouncer ConfigMap changes; without it a
                # config edit never reaches the running processes. See the annotation's
                # definition above.
                annotations=pgbouncer_config_checksum_annotation,
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                init_containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="render-config",
                        image=f"ghcr.io/cloudnative-pg/pgbouncer:{PGBOUNCER_VERSION}",
                        command=[
                            "/bin/sh",
                            "-c",
                            "sed"
                            ' -e "s/\\${PGUSER}/$PGUSER/g"'
                            ' -e "s/\\${PGPASSWORD}/$PGPASSWORD/g"'
                            " /config-template/pgbouncer.ini.template"
                            " > /config-out/pgbouncer.ini",
                        ],
                        env=[
                            kubernetes.core.v1.EnvVarArgs(
                                name="PGUSER",
                                value_from=kubernetes.core.v1.EnvVarSourceArgs(
                                    secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                                        name="dagster-postgresql-secret",
                                        key="DAGSTER_PG_USER",
                                    ),
                                ),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="PGPASSWORD",
                                value_from=kubernetes.core.v1.EnvVarSourceArgs(
                                    secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                                        name="dagster-postgresql-secret",
                                        key="DAGSTER_PG_PASSWORD",
                                    ),
                                ),
                            ),
                        ],
                        volume_mounts=[
                            kubernetes.core.v1.VolumeMountArgs(
                                name="config-template",
                                mount_path="/config-template",
                                read_only=True,
                            ),
                            kubernetes.core.v1.VolumeMountArgs(
                                name="config-out",
                                mount_path="/config-out",
                            ),
                        ],
                    ),
                ],
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="pgbouncer",
                        image=f"ghcr.io/cloudnative-pg/pgbouncer:{PGBOUNCER_VERSION}",
                        ports=[
                            kubernetes.core.v1.ContainerPortArgs(
                                name="pgbouncer",
                                container_port=5432,
                                protocol="TCP",
                            ),
                        ],
                        volume_mounts=[
                            kubernetes.core.v1.VolumeMountArgs(
                                name="config-out",
                                mount_path="/etc/pgbouncer",
                            ),
                        ],
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={
                                "cpu": "100m",
                                "memory": "128Mi",
                            },
                            limits={
                                "memory": "256Mi",
                            },
                        ),
                        liveness_probe=kubernetes.core.v1.ProbeArgs(
                            tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(
                                port=5432,
                            ),
                            initial_delay_seconds=10,
                            period_seconds=10,
                        ),
                        readiness_probe=kubernetes.core.v1.ProbeArgs(
                            tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(
                                port=5432,
                            ),
                            initial_delay_seconds=5,
                            period_seconds=5,
                        ),
                    ),
                    # Sidecar exporting PgBouncer's admin console as Prometheus
                    # metrics. It polls SHOW LISTS/STATS/POOLS/DATABASES over
                    # localhost and serves /metrics on 9127.
                    #
                    # No password and no PgBouncer auth config are needed: under
                    # auth_type = any the console database admits any user as admin.
                    # Verified against a production pod -- this exact DSN returns
                    # SHOW POOLS. Reaching the console still requires being inside
                    # the pod's network namespace, and the Service is ClusterIP.
                    kubernetes.core.v1.ContainerArgs(
                        name="pgbouncer-exporter",
                        image=(
                            "quay.io/prometheuscommunity/pgbouncer-exporter:"
                            f"{PGBOUNCER_EXPORTER_VERSION}"
                        ),
                        env=[
                            kubernetes.core.v1.EnvVarArgs(
                                name="PGBOUNCER_EXPORTER_CONNECTION_STRING",
                                value=(
                                    "postgres://exporter@127.0.0.1:5432"
                                    "/pgbouncer?sslmode=disable"
                                ),
                            ),
                        ],
                        ports=[
                            kubernetes.core.v1.ContainerPortArgs(
                                name="metrics",
                                container_port=9127,
                                protocol="TCP",
                            ),
                        ],
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={
                                "cpu": "10m",
                                "memory": "32Mi",
                            },
                            limits={
                                "memory": "64Mi",
                            },
                        ),
                        # The exporter is not in the data path -- a failing scrape
                        # must never take PgBouncer's endpoint out of the Service and
                        # sever Dagster's connection to the database. So it gets a
                        # liveness probe to restart itself if it wedges, and
                        # deliberately no readiness probe.
                        liveness_probe=kubernetes.core.v1.ProbeArgs(
                            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                path="/metrics",
                                port=9127,
                            ),
                            initial_delay_seconds=10,
                            period_seconds=30,
                            failure_threshold=3,
                        ),
                    ),
                ],
                volumes=[
                    kubernetes.core.v1.VolumeArgs(
                        name="config-template",
                        config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                            name="dagster-pgbouncer-config",
                        ),
                    ),
                    kubernetes.core.v1.VolumeArgs(
                        name="config-out",
                        empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
                    ),
                ],
            ),
        ),
    ),
    opts=ResourceOptions(depends_on=[dagster_db_secret, pgbouncer_config]),
)

# PgBouncer Service
pgbouncer_service = kubernetes.core.v1.Service(
    f"dagster-pgbouncer-service-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-pgbouncer",
        namespace=dagster_namespace,
        # component=pgbouncer is on the Service itself, not just the pod selector,
        # so the ServiceMonitor below can select this Service without also matching
        # the other Services in the namespace that share the global labels.
        labels={
            "component": "pgbouncer",
            **k8s_global_labels.model_dump(),
        },
    ),
    spec=kubernetes.core.v1.ServiceSpecArgs(
        type="ClusterIP",
        selector={
            "component": "pgbouncer",
            **dagster_selector_labels,
        },
        ports=[
            kubernetes.core.v1.ServicePortArgs(
                name="pgbouncer",
                port=5432,
                target_port=5432,
                protocol="TCP",
            ),
            kubernetes.core.v1.ServicePortArgs(
                name="metrics",
                port=9127,
                target_port=9127,
                protocol="TCP",
            ),
        ],
    ),
    opts=ResourceOptions(depends_on=[pgbouncer_deployment]),
)

# ServiceMonitor so Prometheus scrapes the exporter sidecar on every replica.
#
# The cluster's k8s-monitoring collector has prometheusOperatorObjects enabled and
# remote-writes to Grafana Cloud, so no pipeline work is needed -- this CR is the
# whole integration. Pattern (including the "release": "prometheus" discovery label)
# follows applications/clickhouse/__main__.py.
#
# These are the metrics the pool-sizing questions turn on. The first pass of answers
# is what the numbers above were re-tuned from; keep watching them, because the
# settings are now supposed to track demand rather than sit above it:
#   pgbouncer_pools_server_active_connections   -- real demand (peak 122 aggregate)
#   pgbouncer_pools_server_idle_connections     -- what min_pool_size parks (was 900)
#   pgbouncer_pools_client_active_connections   -- client demand (peak 129 / 35 a pod)
#   pgbouncer_pools_client_waiting_connections  -- is max_db_connections too tight?
#   pgbouncer_pools_client_maxwait_seconds      -- the number pool tuning turns on,
#                                                  unobtainable from the stats log
#   sum of the above vs. max_connections        -- the 2026-08-10 headroom alert
# Per-pod, not just aggregate: max_db_connections is derived as budget / replica
# count, so a skewed pod saturates while the aggregate still looks calm.
pgbouncer_service_monitor = kubernetes.apiextensions.CustomResource(
    f"dagster-pgbouncer-service-monitor-{stack_info.env_suffix}",
    api_version="monitoring.coreos.com/v1",
    kind="ServiceMonitor",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-pgbouncer",
        namespace=dagster_namespace,
        labels={
            **k8s_global_labels.model_dump(),
            # Label required for Prometheus Operator to discover this ServiceMonitor
            "release": "prometheus",
        },
    ),
    spec={
        "selector": {
            "matchLabels": {
                "component": "pgbouncer",
                **dagster_selector_labels,
            },
        },
        "namespaceSelector": {"matchNames": [dagster_namespace]},
        "endpoints": [
            {
                "port": "metrics",
                "path": "/metrics",
                "scheme": "http",
                "interval": "60s",
                "scrapeTimeout": "10s",
                "relabelings": [
                    {
                        "sourceLabels": ["__meta_kubernetes_pod_name"],
                        "targetLabel": "pod",
                    },
                    {
                        "sourceLabels": ["__meta_kubernetes_namespace"],
                        "targetLabel": "namespace",
                    },
                ],
            }
        ],
    },
    opts=ResourceOptions(depends_on=[pgbouncer_service]),
)

# ============================================================================
# SQL exporter against the Dagster metadata database
# ============================================================================
# Dagster OSS exposes no /metrics endpoint and ships no OTel instrumentation, so
# the metadata Postgres is the only place Dagster-domain signal exists at all.
# Everything the cluster knows today is about containers: kube_job_* says a run
# worker exited, never that a run waited nine minutes to start, that the queue is
# 400 deep, or that the sensor daemon stopped heartbeating -- which is precisely
# what nobody could see on 2026-08-10, when the daemon sat 25 minutes behind 178
# run workers and the only visible number was a connection count.
#
# Two properties are load-bearing, not incidental:
#
# 1. It connects DIRECTLY to RDS, not through PgBouncer. The pool's own metrics
#    are the other half of this project, and an exporter polling through the pool
#    would add its connections to the very counts being used to size it.
#
# 2. Every window is bounded by time. How that is made cheap differs per metric,
#    and the rule is that a cost bound may never cut across the dimension the
#    metric is defined on.
#
#    The original pass got this wrong twice over. The windows shipped id-only,
#    sized off an assumed ~53k runs/day. Measured from kube-state-metrics over the
#    seven days to 2026-08-18:
#
#      quiet day        ~143 runs/hour        (3.4k/day)
#      seven-day mean   ~484 runs/hour        (11.6k/day)
#      busiest hour    ~1990 runs
#      busiest 6h      ~7416 runs
#
#    A 14x swing, so a fixed 20000-id window covered anything from ~10 hours to
#    ~6 days depending on when you looked, and `dagster_recent_runs` reported a
#    six-day trailing count while calling itself recent.
#
#    CORRECTION, 2026-08-24: those seven days were an ol-data-platform retry storm
#    (a level-triggered execution_failed() re-requesting a permanently failing
#    edxorg partition on every tick, fixed by ol-data-platform #2564), so every
#    figure above is inflated. Steady state measured over the six clean days since:
#
#      08-19  1012    08-22   564
#      08-20   674    08-23   521
#      08-21   616    08-24   528
#
#    ~520-670 runs/day, a 17x collapse from the 11.6k/day the caps were sized
#    against.
#
#    SIZING RULE, settled 2026-08-24: an id cap is sized against the PEAK, never
#    against a quiet week. Its failure mode is silent truncation, and it can only
#    truncate under load, so a cap tuned to steady state is guaranteed to bind
#    exactly when the metric it guards is worth reading. Over-provisioning costs a
#    wider index scan and nothing else. The two directions are not symmetric and
#    should not be traded off as though they were.
#
#    That rule is what settles the two caps, and it settles them differently. The
#    full 30-day series, sum(increase(kube_job_status_succeeded{namespace=
#    "dagster"}[6h])) at 6h resolution, 2026-07-25 to 2026-08-24:
#
#      quiet          96-230 runs per 6h, both before the storm and since
#      storm          1200-3500 per 6h sustained, peaking at 7416
#
#    So the peak is 7416 runs per 6h and the quiet floor is ~150 -- a 50x swing on
#    the same workload, which is the whole argument for sizing off the top of it.
#    RUN_WINDOW stays 20000 (2.7x over that peak). Cutting it to the ~2000 that a
#    quiet week suggests would have truncated 30 of the 42 six-hour buckets in
#    that stretch, and dagster_run_wait_to_start_seconds is a queue-depth metric:
#    a storm is the only time anyone reads it.
#
#    TICK_WINDOW is the one that genuinely overshoots, and it overshoots against
#    its own peak rather than against a quiet week, so the rule does not protect
#    it. Ticks are cadence-bound, not demand-bound -- the daemon evaluates every
#    sensor on a ~30s schedule whether or not it yields a run -- so tick rate
#    tracks how many sensors exist, not how much work they find. Measured hourly
#    from dagster_recent_job_ticks since #5495: Production 230-651, stepping to a
#    flat 605-651 at 2026-08-22 21:29Z when the sensor set changed; QA a flat
#    455-462 since 2026-08-19. Peak 651/hour against a 1h lookback made 40000 a
#    61x cap. 8000 is 12x, and still holds the invariant if the tick rate
#    octuples.
#
#    A third correction while re-reading the series: the storm did not start on
#    2026-08-11. Run creation steps from ~120 to ~2136 per 6h in the bucket
#    covering 2026-08-07 17:12Z-23:12Z, four days before the window on record, and
#    falls back to ~112 by the bucket ending 2026-08-18 11:12Z, consistent with
#    the 03:30Z end already on record. The end date is right; the start was taken
#    from when the symptom was noticed. Any window opened on 08-11 to avoid the
#    storm still contains three days of it.
#
#    Adding a lookback fixed the span but introduced a subtler fault: id is
#    CREATION order, and the
#    completion-time metrics filter on update_timestamp, so any run created before
#    the cap but finishing inside the lookback was silently dropped -- long-running
#    and long-queued runs first, which are the ones most worth counting.
#
#    So the cost bound now depends on what the metric measures:
#
#    - Completion-time metrics (dagster_recent_runs, dagster_recent_retried_runs)
#      carry NO id cap. idx_run_range is (status, update_timestamp,
#      create_timestamp), so pairing the status predicate they already need with an
#      update_timestamp range turns them into index-only range scans whose cost
#      tracks rows-in-window rather than table size. This is the exception to "no
#      index on a bare timestamp": there is no such index, but there is a usable
#      composite one the moment status is pinned. Faster as well as correct --
#      0.3ms against 4.6ms for the id-capped version.
#
#    - Creation-ordered metrics keep the id cap, because it agrees with them.
#      dagster_run_wait_to_start_seconds is a cohort of recently CREATED runs
#      (start_time has no index, so it cannot be driven off an event-time index),
#      and job_ticks.id tracks tick timestamp. Cap and predicate move together, so
#      nothing falls between them.
#
#    dagster_id_window_span_seconds reports whether those remaining id caps are
#    truncating: span well above the lookback means the time predicate binds, span
#    at or below it means the cap does and wants raising. It covers only the two
#    id-capped windows, and says so -- a span metric that reported creation age for
#    a completion-time window would be the same mistake wearing a diagnostic hat.
#
# The connection budget is deliberately tiny -- 2 connections, and the DSN sets a
# 10s statement_timeout so no plan this exporter issues can pin a backend. That
# timeout is not decorative: it was confirmed to reach the server by setting it to
# 1ms and watching every query come back 57014.
# Applies only to the creation-ordered run metric (wait-to-start) and the span
# gauge. The completion-time run metrics range-scan idx_run_range instead and take
# no id cap at all -- see the note on dagster_recent_runs. Sized against the
# busiest 6h in 30 days, ~7416 creations, for 2.7x headroom. Quiet weeks hold
# ~150-250 per 6h, which makes this look like ~100x headroom and is not the number
# to size against -- see SIZING RULE above.
SQL_EXPORTER_RUN_WINDOW = 20000
# Ticks accrue far faster than runs -- the daemon evaluates every sensor on a ~30s
# cadence whether or not it yields a run -- so the same id count buys a much
# shorter span, and this gets a shorter lookback to match. The rate is now
# measured rather than assumed: 651 ticks/hour at Production's peak and a flat
# 459 on QA, against a 1h lookback. 8000 is 12x the higher of the two, and holds
# the span above the lookback even if the sensor set grows eightfold. Was 40000,
# a 61x cap sized before the rate was known.
SQL_EXPORTER_TICK_WINDOW = 8000
# Runs get 6h: long enough that a failure rate is built from thousands of runs at
# peak and hundreds when quiet, short enough that a sustained problem moves it
# within the hour. Ticks get 1h, because a sensor that starts erroring is an acute
# signal and averaging it over six hours only delays noticing.
SQL_EXPORTER_RUN_LOOKBACK = "6 hours"
SQL_EXPORTER_TICK_LOOKBACK = "1 hour"
SQL_EXPORTER_STATEMENT_TIMEOUT_MS = 10000
SQL_EXPORTER_PORT = 9399

# Note on time arithmetic: Dagster stores create_timestamp/timestamp as naive UTC.
# now() is timestamptz, and subtracting a naive timestamp from it silently converts
# using the *session* timezone -- correct only as long as nobody changes it. Every
# such expression below pins it with `now() AT TIME ZONE 'UTC'`. start_time is
# already epoch seconds, so it is compared against extract(epoch FROM ...) instead.
# The S608 suppression on the closing quote is because the only interpolations are
# the integer window constants defined directly above -- nothing user-supplied or
# config-supplied reaches these queries.
sql_exporter_config = f"""\
global:
  scrape_timeout_offset: 500ms
  # A floor on how often the collector may hit the database, independent of how
  # often Prometheus scrapes. The ServiceMonitor asks for 60s, so this only binds
  # if something else starts scraping too.
  min_interval: 30s
  max_connections: 2
  max_idle_connections: 2
  max_connection_lifetime: 10m

# No `target:` block on purpose. The DSN carries a Vault-issued credential, so it
# arrives as an environment variable rather than in this ConfigMap -- and
# SQLEXPORTER_TARGET_DSN is only consulted when the file declares no target at all.
# A target block with the DSN omitted does not fall back to the environment; it
# fails at startup with "missing data_source_name for target".
collectors:
  - collector_name: dagster
    metrics:
      - metric_name: dagster_runs_in_flight
        type: gauge
        help: "Runs that have not reached a terminal state, by status."
        key_labels: [status]
        values: [runs]
        # LEFT JOINed against a VALUES list so every status reports a number even
        # when it has no rows. A GROUP BY alone would drop the series entirely,
        # and "no QUEUED runs" and "the exporter stopped reporting" would look
        # identical to an alert.
        query: |
          SELECT s.status AS status, coalesce(r.n, 0) AS runs
          FROM (VALUES ('QUEUED'), ('NOT_STARTED'), ('STARTING'), ('STARTED'),
                       ('CANCELING')) AS s (status)
          LEFT JOIN (
              SELECT status, count(*) AS n
              FROM runs
              WHERE status IN ('QUEUED', 'NOT_STARTED', 'STARTING', 'STARTED',
                               'CANCELING')
              GROUP BY status
          ) AS r ON r.status = s.status

      - metric_name: dagster_oldest_queued_run_age_seconds
        type: gauge
        help: "Age of the oldest run still in QUEUED, in seconds. 0 when none."
        values: [seconds]
        # Queue depth alone cannot distinguish a healthy burst from a stuck
        # coordinator; this can. Reads only the QUEUED slice of idx_run_status.
        query: |
          SELECT coalesce(
              extract(epoch FROM ((now() AT TIME ZONE 'UTC')
                                  - min(create_timestamp))), 0) AS seconds
          FROM runs
          WHERE status = 'QUEUED'

      - metric_name: dagster_run_wait_to_start_seconds
        type: gauge
        help: >-
          Seconds from run creation to run start, over runs CREATED in the last
          {SQL_EXPORTER_RUN_LOOKBACK} that have started.
        value_label: quantile
        values: [p50, p95, max]
        query_ref: recent_run_waits

      # No _total suffix on any of the three window metrics below. They are gauges
      # over a sliding id window, so they fall as runs leave the window -- and _total
      # tells a consumer this is a monotonic counter, which invites rate() and makes
      # every ordinary decrease look like a counter reset.
      - metric_name: dagster_recent_runs
        type: gauge
        help: >-
          Runs reaching a terminal state in the last {SQL_EXPORTER_RUN_LOOKBACK},
          by status.
        key_labels: [status]
        values: [runs]
        # update_timestamp, not create_timestamp: dagster rewrites it on every
        # status change and sets it to the event time (sql_run_storage.py
        # handle_run_event), so for a terminal status it is when the run finished.
        # A failure rate wants runs that ended in the window, not runs that started
        # in it -- otherwise a long run straddling the boundary is counted before
        # anyone knows how it turned out.
        #
        # No id cap here, deliberately, and this is the one place the "no index on
        # a bare timestamp" rule does not apply. idx_run_range is
        # (status, update_timestamp, create_timestamp), so pairing the status
        # predicate these metrics already need with an update_timestamp range makes
        # update_timestamp the second index column and the whole thing an index-only
        # range scan. Cost then tracks rows-in-window rather than table size, which
        # is the property the id cap was there to provide.
        #
        # Capping by id as well would be actively wrong, not merely redundant: id is
        # creation order, so a run created before the cap but finishing inside the
        # lookback would be dropped. Long-running and long-queued runs are exactly
        # the ones that would go missing, and they are exactly the ones worth
        # counting. Measured on the schema fixture: index-only scan, 573 rows,
        # 0.3ms, against 4.6ms for the id-capped version it replaces. Even a
        # deliberately pathological 30-day lookback stays a range scan (48k rows,
        # 9.4ms) rather than degrading with the table.
        query: |
          SELECT s.status AS status, coalesce(r.n, 0) AS runs
          FROM (VALUES ('SUCCESS'), ('FAILURE'), ('CANCELED')) AS s (status)
          LEFT JOIN (
              SELECT status, count(*) AS n
              FROM runs
              WHERE status IN ('SUCCESS', 'FAILURE', 'CANCELED')
                AND update_timestamp > (now() AT TIME ZONE 'UTC')
                                       - interval '{SQL_EXPORTER_RUN_LOOKBACK}'
              GROUP BY status
          ) AS r ON r.status = s.status

      - metric_name: dagster_recent_retried_runs
        type: gauge
        help: >-
          Runs finishing in the last {SQL_EXPORTER_RUN_LOOKBACK} that carry a
          dagster/retry_number tag.
        values: [runs]
        # run_retries.max_retries = 3 means a job can fail repeatedly and still
        # report SUCCESS, so the run status alone hides chronic flakiness.
        #
        # Driven off idx_run_range the same way, and for the same reason: the cohort
        # has to match dagster_recent_runs exactly or the retry share is a ratio of
        # two different populations.
        query: |
          SELECT count(*) AS runs
          FROM runs AS r
          INNER JOIN run_tags AS rt ON rt.run_id = r.run_id
          WHERE r.status IN ('SUCCESS', 'FAILURE', 'CANCELED')
            AND r.update_timestamp > (now() AT TIME ZONE 'UTC')
                                     - interval '{SQL_EXPORTER_RUN_LOOKBACK}'
            AND rt.key = 'dagster/retry_number'

      - metric_name: dagster_recent_job_ticks
        type: gauge
        help: >-
          Sensor and schedule ticks in the last {SQL_EXPORTER_TICK_LOOKBACK}, by
          type and status.
        key_labels: [tick_type, status]
        values: [ticks]
        # A sensor that starts erroring stops launching runs and says nothing;
        # the only evidence is FAILURE ticks piling up in this table.
        #
        # STARTED is the fourth member of dagster's TickStatus enum and is
        # persisted like the rest. Leaving it out would drop exactly the ticks
        # that are in flight or wedged mid-evaluation -- the interesting ones --
        # from a metric that claims to break ticks down by status.
        query: |
          SELECT c.type AS tick_type, c.status AS status,
                 coalesce(x.n, 0) AS ticks
          FROM (
              SELECT t.type, s.status
              FROM (VALUES ('SENSOR'), ('SCHEDULE'),
                           ('AUTO_MATERIALIZE')) AS t (type)
              CROSS JOIN (VALUES ('SUCCESS'), ('FAILURE'), ('SKIPPED'),
                                 ('STARTED')) AS s (status)
          ) AS c
          LEFT JOIN (
              SELECT type, status, count(*) AS n
              FROM job_ticks
              WHERE id > (SELECT max(id) - {SQL_EXPORTER_TICK_WINDOW}
                          FROM job_ticks)
                AND timestamp > (now() AT TIME ZONE 'UTC')
                                - interval '{SQL_EXPORTER_TICK_LOOKBACK}'
              GROUP BY type, status
          ) AS x ON x.type = c.type AND x.status = c.status

      - metric_name: dagster_daemon_heartbeat_age_seconds
        type: gauge
        help: "Seconds since each Dagster daemon last wrote a heartbeat."
        key_labels: [daemon_type]
        values: [seconds]
        # The 2026-08-10 incident surfaced as a daemon falling 25 minutes behind.
        # This is that symptom, measured directly, off a table with five rows.
        query: |
          SELECT daemon_type,
                 extract(epoch FROM ((now() AT TIME ZONE 'UTC') - timestamp))
                     AS seconds
          FROM daemon_heartbeats

      - metric_name: dagster_id_window_span_seconds
        type: gauge
        help: >-
          Age of the oldest row in each id-capped window, in its own ordering
          dimension. Covers dagster_run_wait_to_start_seconds (runs) and
          dagster_recent_job_ticks (job_ticks) only.
        key_labels: [relation]
        values: [seconds]
        # Says whether an id cap is truncating a window before its lookback does.
        # Span well above the lookback means the time predicate is what binds and
        # the metric covers the period it claims; span at or below the lookback
        # means the cap is biting and wants raising.
        #
        # It can only speak for metrics whose cap and predicate share an ordering
        # dimension, which is now exactly two of them. runs is measured on
        # create_timestamp because the id cap is creation order and the metric it
        # guards, dagster_run_wait_to_start_seconds, is a creation cohort; job_ticks
        # is measured on timestamp, which tracks insertion order.
        #
        # It deliberately says NOTHING about dagster_recent_runs or
        # dagster_recent_retried_runs. Those have no id cap at all any more -- they
        # range-scan idx_run_range by update_timestamp, so there is no truncation to
        # detect. An earlier revision of this metric did claim to cover them, and
        # could not: it reported a creation span while they filtered on completion
        # time, so a healthy-looking span would have sat happily alongside a metric
        # dropping every long-running run. Reviewers caught that; it is the same
        # class of mistake as the one this metric exists to catch, one level up.
        #
        # Reads index ranges the other queries already touch, so it costs a min().
        query: |
          SELECT 'runs' AS relation,
                 coalesce(extract(epoch FROM ((now() AT TIME ZONE 'UTC')
                                              - min(create_timestamp))), 0) AS seconds
          FROM runs
          WHERE id > (SELECT max(id) - {SQL_EXPORTER_RUN_WINDOW} FROM runs)
          UNION ALL
          SELECT 'job_ticks' AS relation,
                 coalesce(extract(epoch FROM ((now() AT TIME ZONE 'UTC')
                                              - min(timestamp))), 0) AS seconds
          FROM job_ticks
          WHERE id > (SELECT max(id) - {SQL_EXPORTER_TICK_WINDOW} FROM job_ticks)

      - metric_name: dagster_relation_bytes
        type: gauge
        help: "On-disk size of the Dagster metadata tables, including indexes."
        key_labels: [relation]
        values: [bytes]
        query: |
          SELECT c.relname AS relation, pg_total_relation_size(c.oid) AS bytes
          FROM pg_class AS c
          INNER JOIN pg_namespace AS n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public'
            AND c.relkind = 'r'
            AND c.relname IN ('runs', 'run_tags', 'event_logs', 'job_ticks',
                              'asset_event_tags', 'asset_keys',
                              'concurrency_slots', 'bulk_actions')

    queries:
      - query_name: recent_run_waits
        # create_timestamp is naive UTC and start_time is epoch seconds, so the
        # difference is taken in epoch space rather than as an interval.
        #
        # This one is a CREATION cohort, and it has to be. There is no index on
        # start_time, so unlike the two metrics above it cannot be driven off an
        # event-time index -- it keeps the id cap. That makes the cap and the
        # predicate the same dimension, since id is creation order: every run the
        # cap admits, create_timestamp also admits, and vice versa. Filtering it by
        # start_time instead would reintroduce the mismatch, silently dropping any
        # run that queued long enough to fall outside the newest ids before starting
        # -- which is precisely the slow-start case this metric exists to measure.
        #
        # The cost is that a run created just before the window and starting just
        # inside it is not counted. That is a real limitation, stated in the help
        # text rather than papered over: this is the wait experienced by runs
        # created recently, not by every run that started recently.
        query: |
          WITH recent AS (
              SELECT start_time - extract(epoch FROM create_timestamp) AS wait
              FROM runs
              WHERE id > (SELECT max(id) - {SQL_EXPORTER_RUN_WINDOW} FROM runs)
                AND create_timestamp > (now() AT TIME ZONE 'UTC')
                                       - interval '{SQL_EXPORTER_RUN_LOOKBACK}'
                AND start_time IS NOT NULL
          )
          SELECT
              coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY wait), 0)
                  AS p50,
              coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY wait), 0)
                  AS p95,
              coalesce(max(wait), 0) AS max
          FROM recent
"""  # noqa: S608

# Read-only Vault credentials, on the same postgres-dagster mount the application
# uses. The readonly role grants SELECT and nothing else, which is all of these
# queries need -- including pg_total_relation_size, confirmed by running the whole
# collector against a role holding only SELECT.
#
# The role is selected by `path` alone. An earlier version of this also passed
# refresh_after, revoke_on_delete and role_name, copied from dagster_db_secret
# above -- all three are inert and were removed rather than left to imply a
# rotation and revocation policy that is not in effect:
#
#   refresh_after     is a real field on the config model, but OLVaultK8SSecret
#                     only renders spec.refreshAfter for STATIC secrets. Moot
#                     regardless: VSO documents the source lease duration as
#                     taking precedence whenever it is greater than 0, and this
#                     mount issues 3-month leases (OLVaultDatabaseConfig
#                     default_ttl = ONE_MONTH_SECONDS * 3).
#   revoke_on_delete  is not a field on the config model at all, so Pydantic
#                     drops it silently. VSO does support spec.revoke; the
#                     component never renders it, so deleting this resource
#                     leaves the lease valid for the rest of its TTL. That gap
#                     is repo-wide, not specific to this resource, and is worth
#                     fixing in OLVaultK8SSecret rather than here.
#   role_name         is not a field either, and VSO has no such concept -- the
#                     Vault role is the last path segment.
dagster_sql_exporter_db_secret = OLVaultK8SSecret(
    f"dagster-k8s-sql-exporter-db-secret-{stack_info.env_suffix}",
    resource_config=OLVaultK8SDynamicSecretConfig(
        dest_secret_labels=k8s_global_labels.model_dump(),
        dest_secret_name="dagster-sql-exporter-postgresql-secret",  # pragma: allowlist secret  # noqa: E501, S106
        labels=k8s_global_labels.model_dump(),
        mount="postgres-dagster",
        name="dagster-sql-exporter-postgresql-secret",
        namespace=dagster_namespace,
        path="creds/readonly",
        # The DSN is assembled from these at container start, so a new credential
        # only reaches the process when the pod restarts.
        restart_target_kind="Deployment",
        restart_target_name="dagster-sql-exporter",
        vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
        templates={
            "PGUSER": "{{ .Secrets.username }}",
            "PGPASSWORD": "{{ .Secrets.password }}",
        },
    ),
    opts=ResourceOptions(depends_on=[dagster_auth_binding]),
)

sql_exporter_config_map = kubernetes.core.v1.ConfigMap(
    f"dagster-sql-exporter-config-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-sql-exporter-config",
        namespace=dagster_namespace,
        labels=k8s_global_labels.model_dump(),
    ),
    data={"sql_exporter.yml": sql_exporter_config},
    opts=ResourceOptions(delete_before_replace=True),
)

# sql_exporter reads its config once, at process start. Same trap as pgbouncer.ini
# and dagster_instance.yaml before it: without this, editing a query deploys clean,
# reports success, and changes nothing about the running exporter. See the comment
# on pgbouncer_config_checksum_annotation for the two times that actually happened.
sql_exporter_config_checksum_annotation = {
    "checksum/ol-sql-exporter-config": hashlib.sha256(
        sql_exporter_config.encode()
    ).hexdigest(),
}

sql_exporter_deployment = kubernetes.apps.v1.Deployment(
    f"dagster-sql-exporter-deployment-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-sql-exporter",
        namespace=dagster_namespace,
        labels=dagster_workload_labels(Component.exporter),
    ),
    spec=kubernetes.apps.v1.DeploymentSpecArgs(
        # One replica, deliberately. A second would double every gauge's cardinality
        # by pod label while measuring the same database, and there is nothing here
        # to make highly available -- a gap in metrics is a gap in metrics.
        replicas=1,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={
                "component": "sql-exporter",
                **dagster_selector_labels,
            },
        ),
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels={
                    "component": "sql-exporter",
                    **dagster_workload_labels(Component.exporter),
                },
                annotations=sql_exporter_config_checksum_annotation,
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="sql-exporter",
                        image=(f"burningalchemist/sql_exporter:{SQL_EXPORTER_VERSION}"),
                        args=[
                            "-config.file=/etc/sql_exporter/sql_exporter.yml",
                        ],
                        env=[
                            kubernetes.core.v1.EnvVarArgs(
                                name="PGUSER",
                                value_from=kubernetes.core.v1.EnvVarSourceArgs(
                                    secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                                        name="dagster-sql-exporter-postgresql-secret",
                                        key="PGUSER",
                                    ),
                                ),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="PGPASSWORD",
                                value_from=kubernetes.core.v1.EnvVarSourceArgs(
                                    secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                                        name="dagster-sql-exporter-postgresql-secret",
                                        key="PGPASSWORD",
                                    ),
                                ),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="SQLEXPORTER_TARGET_NAME",
                                value="dagster",
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="SQLEXPORTER_TARGET_COLLECTORS",
                                value="dagster",
                            ),
                            # $(VAR) is expanded by Kubernetes from the two secret
                            # vars declared above it, so the credential never lands
                            # in the ConfigMap or in this repo.
                            #
                            # This is a URL, so the password has to be URL-safe.
                            # Vault's default database password generator emits
                            # [A-Za-z0-9-] only and no password_policy is set on this
                            # mount, so it is -- but that is an assumption worth
                            # knowing about if anyone ever sets one.
                            #
                            # options=--statement_timeout is the libpq --name=value
                            # form on purpose: the more common `-c name=value` form
                            # is mangled in transit and the server rejects it with
                            # "invalid command-line argument for server process: -c".
                            kubernetes.core.v1.EnvVarArgs(
                                name="SQLEXPORTER_TARGET_DSN",
                                value=dagster_db.db_instance.address.apply(
                                    lambda addr: (
                                        "postgres://$(PGUSER):$(PGPASSWORD)@"
                                        f"{addr}:{DEFAULT_POSTGRES_PORT}/dagster"
                                        "?sslmode=require&options=--statement_timeout"
                                        f"%3D{SQL_EXPORTER_STATEMENT_TIMEOUT_MS}"
                                    )
                                ),
                            ),
                        ],
                        ports=[
                            kubernetes.core.v1.ContainerPortArgs(
                                name="metrics",
                                container_port=SQL_EXPORTER_PORT,
                                protocol="TCP",
                            ),
                        ],
                        volume_mounts=[
                            kubernetes.core.v1.VolumeMountArgs(
                                name="config",
                                mount_path="/etc/sql_exporter",
                                read_only=True,
                            ),
                        ],
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={
                                "cpu": "10m",
                                "memory": "32Mi",
                            },
                            limits={
                                "memory": "128Mi",
                            },
                        ),
                        # /healthz, not /metrics. /metrics fails whenever the
                        # database is unreachable, which is exactly when this
                        # exporter should stay up and report up=0 rather than
                        # crash-loop and report nothing.
                        liveness_probe=kubernetes.core.v1.ProbeArgs(
                            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                path="/healthz",
                                port=SQL_EXPORTER_PORT,
                            ),
                            initial_delay_seconds=10,
                            period_seconds=30,
                            failure_threshold=3,
                        ),
                    ),
                ],
                volumes=[
                    kubernetes.core.v1.VolumeArgs(
                        name="config",
                        config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                            name="dagster-sql-exporter-config",
                        ),
                    ),
                ],
            ),
        ),
    ),
    opts=ResourceOptions(
        depends_on=[dagster_sql_exporter_db_secret, sql_exporter_config_map]
    ),
)

sql_exporter_service = kubernetes.core.v1.Service(
    f"dagster-sql-exporter-service-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-sql-exporter",
        namespace=dagster_namespace,
        labels={
            "component": "sql-exporter",
            **k8s_global_labels.model_dump(),
        },
    ),
    spec=kubernetes.core.v1.ServiceSpecArgs(
        type="ClusterIP",
        selector={
            "component": "sql-exporter",
            **dagster_selector_labels,
        },
        ports=[
            kubernetes.core.v1.ServicePortArgs(
                name="metrics",
                port=SQL_EXPORTER_PORT,
                target_port=SQL_EXPORTER_PORT,
                protocol="TCP",
            ),
        ],
    ),
    opts=ResourceOptions(depends_on=[sql_exporter_deployment]),
)

# 60s is the resolution these questions need -- a queue that is 400 deep for two
# minutes matters, a single scrape does not -- and it keeps the collector's
# min_interval of 30s from ever serving a cached result.
sql_exporter_service_monitor = kubernetes.apiextensions.CustomResource(
    f"dagster-sql-exporter-service-monitor-{stack_info.env_suffix}",
    api_version="monitoring.coreos.com/v1",
    kind="ServiceMonitor",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-sql-exporter",
        namespace=dagster_namespace,
        labels={
            **k8s_global_labels.model_dump(),
            # Label required for Prometheus Operator to discover this ServiceMonitor
            "release": "prometheus",
        },
    ),
    spec={
        "selector": {
            "matchLabels": {
                "component": "sql-exporter",
                **dagster_selector_labels,
            },
        },
        "namespaceSelector": {"matchNames": [dagster_namespace]},
        "endpoints": [
            {
                "port": "metrics",
                "path": "/metrics",
                "scheme": "http",
                "interval": "60s",
                "scrapeTimeout": "30s",
                "relabelings": [
                    {
                        "sourceLabels": ["__meta_kubernetes_pod_name"],
                        "targetLabel": "pod",
                    },
                    {
                        "sourceLabels": ["__meta_kubernetes_namespace"],
                        "targetLabel": "namespace",
                    },
                ],
            }
        ],
    },
    opts=ResourceOptions(depends_on=[sql_exporter_service]),
)

# APISix OIDC configuration for authentication
dagster_oidc_resources = OLApisixOIDCResources(
    f"dagster-k8s-apisix-oidc-{stack_info.env_suffix}",
    oidc_config=OLApisixOIDCConfig(
        application_name="dagster",
        k8s_labels=k8s_global_labels.model_dump(),
        k8s_namespace=dagster_namespace,
        oidc_logout_path="/logout/oidc",
        oidc_post_logout_redirect_uri=f"https://{dagster_config.require('domain')}/",
        oidc_session_absolute_timeout=60 * 20160,  # 14 days
        oidc_session_idling_timeout=0,
        oidc_session_rolling_timeout=0,
        oidc_use_session_secret=True,
        oidc_scope="openid profile email",
        credentials=OLApisixOIDCVaultCredentials(
            mount="secret-operations",
            mount_type="kv-v1",
            path="sso/dagster",
            vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
        ),
    ),
    opts=ResourceOptions(depends_on=[dagster_auth_binding]),
)


# Create ConfigMap for AWS profile configuration to handle cross-account access This
# allows the edxorg code location to assume a role in the edX.org AWS account For EKS
# with IRSA, the default profile specifies the IRSA role ARN and web identity token
# file. The edxorg profile then uses those credentials to assume the cross-account role.
def create_aws_config(irsa_role_arn: str) -> str:
    return f"""[default]
region = us-east-1
web_identity_token_file = /var/run/secrets/eks.amazonaws.com/serviceaccount/token
role_arn = {irsa_role_arn}

[profile edxorg]
role_arn = arn:aws:iam::708756755355:role/mit-s3-edx-program-reports-access
role_session_name = replicate-program-credentials-reports
source_profile = default
"""


aws_profile_configmap = kubernetes.core.v1.ConfigMap(
    f"dagster-aws-profile-config-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-aws-profile-config",
        namespace=dagster_namespace,
        labels=k8s_global_labels.model_dump(),
    ),
    data={
        "config": dagster_auth_binding.irsa_role.arn.apply(create_aws_config),
    },
)

# Workload Identity Federation for the code locations that call Google APIs in
# mitol01. The pod projects a Kubernetes token for the eks-workloads pool
# provider of this tier's data cluster and exchanges it for a token as
# <account>-<tier>@mitol01, so no Google key material exists anywhere. The
# credential document below is not a secret: it only says where the token file
# is and which account to become.
GCP_PROJECT = "mitol01"
GCP_TOKEN_DIR = "/var/run/secrets/gcp"  # noqa: S105 -- a mount path, not a secret
GCP_CREDENTIALS_DIR = "/etc/gcp"
# Code location -> the mitol01 account it federates to (less the tier suffix) and
# the tiers the GCP stack declares that account for. ml calls Gemini through
# Vertex AI. data_loading reads the GA4 and Search Console exports in BigQuery
# and the Search Analytics API; the GCP stack declares no CI account for it.
GCP_CODE_LOCATION_ACCOUNTS: dict[str, tuple[str, frozenset[str]]] = {
    "ml": ("dagster-ml", frozenset({"ci", "qa", "production"})),
    "data_loading": ("dagster-loading", frozenset({"qa", "production"})),
}


@dataclass
class GCPWorkloadCredential:
    """What a code location's deployment mounts to call Google as its account."""

    configmap: kubernetes.core.v1.ConfigMap
    env: list[dict[str, Any]]
    volumes: list[dict[str, Any]]
    volume_mounts: list[dict[str, Any]]


def gcp_workload_credential(
    location: str, wif_provider_name: Output[str], service_account: Output[str]
) -> GCPWorkloadCredential:
    """Build the federated credential a code location exchanges for a Google token.

    :param location: The code location name, e.g. ``data_loading``.
    :param wif_provider_name: This tier's eks-workloads pool provider resource name.
    :param service_account: The email of the mitol01 account to impersonate.

    :returns: The ConfigMap holding the credential document, and the env,
        volumes and mounts that point Google's client libraries at it.
    :rtype: GCPWorkloadCredential
    """
    configmap_name = f"dagster-{location.replace('_', '-')}-gcp-credentials"
    configmap = kubernetes.core.v1.ConfigMap(
        f"{configmap_name}-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=configmap_name,
            namespace=dagster_namespace,
            labels=k8s_global_labels.model_dump(),
        ),
        data={
            "credentials.json": Output.all(wif_provider_name, service_account).apply(
                lambda args: json.dumps(
                    {
                        "type": "external_account",
                        "audience": f"//iam.googleapis.com/{args[0]}",
                        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                        "token_url": "https://sts.googleapis.com/v1/token",
                        "service_account_impersonation_url": (
                            "https://iamcredentials.googleapis.com/v1/projects/-/"
                            f"serviceAccounts/{args[1]}:generateAccessToken"
                        ),
                        "credential_source": {"file": f"{GCP_TOKEN_DIR}/token"},
                    }
                )
            ),
        },
    )
    return GCPWorkloadCredential(
        configmap=configmap,
        env=[
            {
                "name": "GOOGLE_APPLICATION_CREDENTIALS",
                "value": f"{GCP_CREDENTIALS_DIR}/credentials.json",
            },
        ],
        volumes=[
            {
                "name": "gcp-wif-token",
                "projected": {
                    "sources": [
                        {
                            "serviceAccountToken": {
                                # The pool provider's default accepted audience.
                                "audience": wif_provider_name.apply(
                                    lambda name: f"https://iam.googleapis.com/{name}"
                                ),
                                "expirationSeconds": 3600,
                                "path": "token",
                            }
                        }
                    ]
                },
            },
            {
                "name": "gcp-credentials",
                "configMap": {"name": configmap_name},
            },
        ],
        volume_mounts=[
            {"name": "gcp-wif-token", "mountPath": GCP_TOKEN_DIR, "readOnly": True},
            {
                "name": "gcp-credentials",
                "mountPath": GCP_CREDENTIALS_DIR,
                "readOnly": True,
            },
        ],
    )


gcp_credentials: dict[str, GCPWorkloadCredential] = {}
if gcp_stack is not None:
    wif_provider_name = gcp_stack.require_output("workload_identity_providers")[
        GCP_PROJECT
    ][f"eks-workloads/data-{stack_info.env_suffix}"]
    gcp_service_accounts = gcp_stack.require_output("service_account_emails")[
        GCP_PROJECT
    ]
    for gcp_location, (gcp_account, gcp_tiers) in GCP_CODE_LOCATION_ACCOUNTS.items():
        if stack_info.env_suffix in gcp_tiers:
            gcp_credentials[gcp_location] = gcp_workload_credential(
                gcp_location,
                wif_provider_name,
                gcp_service_accounts[f"{gcp_account}-{stack_info.env_suffix}"],
            )

# Create Vault secret for edxorg GCP credentials used by legacy_openedx pipelines
edxorg_gcp_secret = OLVaultK8SSecret(
    f"dagster-k8s-edxorg-gcp-secrets-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        dest_secret_labels=k8s_global_labels.model_dump(),
        dest_secret_name="dagster-edxorg-gcp-secrets",  # pragma: allowlist secret  # noqa: S106
        exclude_raw=True,
        excludes=[".*"],
        labels=k8s_global_labels.model_dump(),
        mount="secret-data",
        mount_type="kv-v1",
        name="dagster-edxorg-gcp-secrets",
        namespace=dagster_namespace,
        path="pipelines/edx/org/gcp-oauth-client",
        refresh_after="24h",
        templates={
            "edxorg_gcp.yaml": """resources:
  gcp_gcs:
    config:
      auth_uri: {{ get .Secrets "url" }}
      client_email: {{ get .Secrets "client_email" }}
      client_id: "{{ get .Secrets "client_id" }}"
      client_x509_cert_url: {{ get .Secrets "cert_url" }}
      private_key: |
{{ get .Secrets "private_key" | indent 8 }}
      private_key_id: {{ get .Secrets "private_key_id" }}
      project_id: {{ get .Secrets "project_id" }}
      token_uri: {{ get .Secrets "token_uri" }}""",
        },
        vaultauth=dagster_auth_binding.vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(depends_on=[dagster_auth_binding]),
)

# ── OpenTelemetry auto-instrumentation: control plane, plus opted-in run workers ──
#
# ol-data-platform bakes the auto-instrumentation agent into every Dagster image
# and symlinks it to the stable path below (dg_deployments/Dockerfile.dagster-k8s
# and dg_projects/*/Dockerfile). Putting that path on PYTHONPATH imports its
# sitecustomize.py, which is the whole of what `opentelemetry-instrument` does:
# the console script prepends the same directory and execs the command
# (opentelemetry/instrumentation/auto_instrumentation/__init__.py). PYTHONPATH is
# the lever rather than an ENTRYPOINT because the Dagster chart hardcodes
# `command: ["/bin/bash", "-c", ...]` for both the webserver and the daemon, so
# an ENTRYPOINT would never run for either.
#
# WHAT IT BUYS: opentelemetry-instrumentation-sqlalchemy wraps Engine.connect and
# emits a CLIENT span named "connect" (its engine.py) alongside the per-statement
# span. Stock dagster_postgres builds every engine as create_engine(url,
# isolation_level="AUTOCOMMIT", poolclass=NullPool), where that span would price a
# TCP+SCRAM handshake per query -- but dagster_instance.yaml replaces all three
# storages with ol_orchestrate's QueuePool-backed classes, so here the same span
# times a pool CHECKOUT: near-zero on a hit, a real handshake on a miss. That
# distribution is the client-side half this project has never had. Every pool
# number in this stack was set against PgBouncer's view alone, and
# pool_size/max_overflow (15/15, and EVENT_LOG_POOL_SIZE) were never validated
# against how often a checkout actually falls through. The gRPC spans separately
# put a distribution behind DAGSTER_GRPC_TIMEOUT_SECONDS and
# DAGSTER_CODE_SERVER_TIMEOUT_SECONDS, both of which are currently guesses.
#
# RUN WORKERS REACH THE AGENT TOO, and that is now deliberate. The
# user-deployments chart copies each deployment's whole `env` list into
# DAGSTER_CLI_API_GRPC_CONTAINER_CONTEXT and K8sRunLauncher applies that to every
# run worker pod, so the PYTHONPATH set here has always reached them; it used to
# be taken back by a `command` of `env -u PYTHONPATH` on the run launcher, which
# survived the merge where a second PYTHONPATH entry would not have.
#
# That strip is gone. Run workers now load the agent and are silenced by
# OTEL_SDK_DISABLED instead, defaulted true on the run launcher and set back to
# "false" per code location by OTEL_INSTRUMENTED_RUN_WORKER_LOCATIONS below.
# dagster_instance.yaml carries the reasoning: why the flush policy holds under
# preemption, why the export is bounded by OTEL_EXPORTER_OTLP_TIMEOUT rather than
# the inert OTEL_BSP_EXPORT_TIMEOUT, and why the scoping has to work in the
# enable direction rather than the disable one. Read it before widening the set.
OTEL_AGENT_PYTHONPATH = "/opt/otel/auto_instrumentation"

# Metrics export, for db.client.connection.count: the sqlalchemy
# instrumentation's count of each QueuePool's connections by state (idle/used).
# PgBouncer's exporter measures the server end of every connection, so a
# saturated client pool (the "QueuePool limit of size N overflow M reached"
# failure) reads as a healthy PgBouncer. This is the only series that sees it.
#
# Opt-in per stack rather than on everywhere, because enabling the metrics
# exporter enables every installed instrumentation's metrics at once, not just
# this one. requests and urllib3 each emit http.client.* duration and size
# histograms. The canvas API client uses httpx2, which is not instrumented, but
# S3 IO goes through botocore over urllib3 and Vault through hvac over
# requests. The run workers that inherit this env (data_loading and ml, see
# OTEL_INSTRUMENTED_RUN_WORKER_LOCATIONS) are short-lived processes, each with
# its own random service.instance.id, and so is every step subprocess the
# multiprocess executor spawns inside one. Production started ~440-475 canvas
# run-worker Jobs a day in the week to 2026-09-18, each minting at least one
# fresh set of series; those are data_loading's now. Measure the series count
# on QA before setting this in Production.
dagster_otel_metrics_enabled = dagster_config.get_bool("otel_metrics_enabled") or False


def dagster_otel_env(service_name: str, image_version: str) -> list[dict[str, str]]:
    """Build the OTEL_* + PYTHONPATH block for one long-lived Dagster process.

    Empty where there is no collector to export to, which leaves PYTHONPATH
    unset and the agent inert -- operations-ci runs no Alloy, so setting the
    endpoint there would buy a connection failure per batch forever in the one
    environment nobody is watching.

    :param service_name: unprefixed, e.g. ``"dagster-daemon"``; the environment
        is prepended to match the ``<env>-<service>`` convention edxapp,
        mit_learn and witan already use.
    :param image_version: the tag or digest this workload runs, so a span can be
        attributed to the image it came from.
    """
    if not ships_telemetry(stack_info):
        return []
    return [
        {"name": "PYTHONPATH", "value": OTEL_AGENT_PYTHONPATH},
        {
            "name": "OTEL_SERVICE_NAME",
            "value": f"{stack_info.env_suffix}-{service_name}",
        },
        {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": OTLP_ENDPOINT},
        {"name": "OTEL_EXPORTER_OTLP_PROTOCOL", "value": "http/protobuf"},
        # dagster-azure pulls in azure-monitor-opentelemetry, which registers a
        # second `opentelemetry_distro` and `opentelemetry_configurator` entry
        # point in the dagster-k8s image. _load_distro/_load_configurator take
        # "the first to come up" when nothing is pinned, so without these two the
        # agent could configure Azure Monitor exporters instead of ours,
        # depending on entry-point iteration order. `distro` and `configurator`
        # are the names opentelemetry-distro registers.
        {"name": "OTEL_PYTHON_DISTRO", "value": "distro"},
        {"name": "OTEL_PYTHON_CONFIGURATOR", "value": "configurator"},
        # Only the HTTP OTLP exporter is installed in the images; the SDK default
        # "otlp" resolves to the gRPC exporter, which is absent. An unresolvable
        # exporter aborts SDK initialisation outright -- traces included -- which
        # is why metrics and logs are named off or named explicitly rather than
        # left at their defaults. Same reasoning as edxapp/k8s_resources.py's
        # _OTEL_SDK_ENV. otlp_proto_http is registered for metrics by the same
        # opentelemetry-exporter-otlp-proto-http package the traces use.
        {"name": "OTEL_TRACES_EXPORTER", "value": "otlp_proto_http"},
        *(
            [
                {"name": "OTEL_METRICS_EXPORTER", "value": "otlp_proto_http"},
                # The interval mit_learn, learn_ai and witan export at.
                {"name": "OTEL_METRIC_EXPORT_INTERVAL", "value": "60000"},
            ]
            if dagster_otel_metrics_enabled
            else [{"name": "OTEL_METRICS_EXPORTER", "value": "none"}]
        ),
        {"name": "OTEL_LOGS_EXPORTER", "value": "none"},
        # The mit_learn/learn_ai ratio, so a trace crossing from one of those
        # services is sampled once rather than decided twice. Alloy's
        # tailSampling filters again on top.
        {"name": "OTEL_TRACES_SAMPLER", "value": "parentbased_traceidratio"},
        {"name": "OTEL_TRACES_SAMPLER_ARG", "value": DEFAULT_TRACE_SAMPLING_RATE},
        {"name": "OTEL_PROPAGATORS", "value": "tracecontext,baggage"},
        {
            "name": "OTEL_RESOURCE_ATTRIBUTES",
            "value": ",".join(
                [
                    f"deployment.environment={stack_info.env_suffix}",
                    "service.namespace=dagster",
                    f"service.version={image_version}",
                ]
            ),
        },
        # A guard, not a live setting: the images install an explicit
        # instrumentation list that omits psycopg2. If that ever moves to
        # opentelemetry-bootstrap, bootstrap selects psycopg2 alongside
        # sqlalchemy and every query gets two spans for the one statement.
        {"name": "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS", "value": "psycopg2"},
    ]


# Code locations whose RUN WORKERS export traces, as opposed to only their code
# server. dagster_instance.yaml's run launcher sets OTEL_SDK_DISABLED=true as
# the fleet default for run workers; a name listed here has it set back to
# "false" in its own env, which the run launcher -> code location env merge puts
# last and kubelet therefore honours. Read the flush-policy comment in that file
# before adding to this set.
#
# The pilot was canvas: 7 days of kube_job_labels on data-production put it at a
# mean of 87 concurrent run-worker Jobs against a peak of 106 -- steady rather
# than bursty, so its trace volume is predictable -- while openedx runs a mean
# of 221 against a peak of 13823. Enough traffic to produce a real per-worker
# connection footprint, two orders of magnitude less blast radius than the
# location that would otherwise dominate the signal.
#
# canvas was retired into data_loading (mitodl/ol-data-platform#2260), and its
# course export, which is that traffic, runs there now, so the pilot follows it.
# It also takes in data_loading's own dlt runs. Over the 7 days to 2026-10-21
# those peaked at 8 concurrent Jobs (kube_job_labels, data-production) against
# the canvas export's 133, which arrives as a burst at each six-hourly tick.
# Job counts understate the change, though. The canvas API client is httpx2,
# which nothing instruments, while the dlt runs go through requests/urllib3,
# botocore and sqlalchemy, all instrumented, so one dlt run can emit many more
# spans than a canvas export did. Not measured.
#
# ml is listed for a different reason: ol-llm sends its model spans (with token
# usage and cost) to Opik through its own SDK TracerProvider, and that provider
# hands out NoOp tracers under OTEL_SDK_DISABLED=true like any other, so ml's
# model calls reach Opik only with the flag off. ml is bursty rather than steady:
# in the 7 days to 2026-10-27 it peaked at 122 concurrent run-worker Jobs (canvas
# 123) but started 245 Jobs in all against canvas's 3048. Its run workers also
# export metrics where otel_metrics_enabled is set, including PydanticAI's
# gen_ai token usage histograms (ol-llm passes no meter provider, so PydanticAI
# takes the agent's global one).
#
# Run workers inherit the code location's OTEL_SERVICE_NAME, so their spans
# arrive as `production-dagster-code-data-loading` alongside the code server's and
# cannot be told apart by service.name -- the launcher cannot override it,
# because the code location sets that key and the code location's value is the
# one kubelet keeps. Separate them on `k8s.pod.name` (a run worker's is
# `dagster-run-<run-id>`, the server's is the deployment's) or on
# `service.instance.id`, which the SDK makes unique per process. Both are
# already present on the spans #5733 is producing.
OTEL_INSTRUMENTED_RUN_WORKER_LOCATIONS = {"data_loading", "ml"}


def dagster_run_worker_otel_env(location_name: str) -> list[dict[str, str]]:
    """Opt one code location's run workers into exporting traces.

    The value rides on the code location's own env, which the chart copies into
    the container context every one of its run workers inherits.

    :param location_name: the code location's unhyphenated name, e.g.
        ``data_loading``.
    """
    if not ships_telemetry(stack_info):
        return []
    if location_name not in OTEL_INSTRUMENTED_RUN_WORKER_LOCATIONS:
        return []
    return [{"name": "OTEL_SDK_DISABLED", "value": "false"}]


def grpc_health_check_command(port: int) -> list[str]:
    """Build the chart's code-location probe command, minus the OTel agent.

    Exec probes inherit the container environment, so PYTHONPATH would make each
    one pay a full SDK initialisation and emit a span for its own health check --
    five extra interpreter startups a minute per pod, on top of a `dagster api
    grpc-health-check` that already costs ~1.5s. ``env -u`` drops the variable
    for the probe process alone, and is a no-op where it was never set.
    """
    return [
        "env",
        "-u",
        "PYTHONPATH",
        "dagster",
        "api",
        "grpc-health-check",
        "-p",
        str(port),
    ]


class CodeLocation(TypedDict):
    """A Dagster user code location and the gRPC port it serves."""

    name: str
    module: str
    port: int


# Define the user code deployments before the main helm chart so they can be referenced
# Define all code locations based on ol-data-platform structure
code_locations: list[CodeLocation] = [
    {"name": "data_loading", "module": "data_loading.definitions", "port": 4000},
    {"name": "edxorg", "module": "edxorg.definitions", "port": 4002},
    {"name": "lakehouse", "module": "lakehouse.definitions", "port": 4003},
    {"name": "delivery", "module": "delivery.definitions", "port": 4004},
    {"name": "legacy_openedx", "module": "legacy_openedx.definitions", "port": 4005},
    {"name": "openedx", "module": "openedx.definitions", "port": 4006},
    {
        "name": "ml",
        "module": "ml.definitions",
        "port": 4008,
    },
]

# Build deployments list for user code
# Code locations that run 2 replicas for resilience. Criteria: OOM-prone,
# slow-starting (making restarts expensive), high sensor-tick frequency, or
# running long asset backfills. The backfill daemon fails a backfill and
# cancels its queued runs when it evaluates it while the location is down:
# ml lost a 7,363-partition Learn embeddings backfill to the minute its one
# replica took to come back after a node termination on 2026-11-18.
multi_replica_locations = {"legacy_openedx", "lakehouse", "data_loading", "ml"}

deployments_by_release: dict[str, list[dict[str, Any]]] = {
    release_name: [] for release_name in USER_CODE_RELEASES
}
for location in code_locations:
    name = location["name"]
    release_name = USER_CODE_RELEASE_BY_LOCATION.get(name, DEFAULT_USER_CODE_RELEASE)
    module = location["module"]
    port = location["port"]

    # Get image tag from environment variable set by Concourse pipeline
    # The pipeline tags each image with the git short-ref of the commit
    env_var_name = f"DAGSTER_{name.upper()}_IMAGE_TAG"
    image_tag = os.environ.get(env_var_name)

    # Use the tag from the environment variable if available, otherwise fallback to
    # config or latest
    if image_tag:
        image_tag_or_digest = image_tag
    else:
        # Fallback to tag-based reference
        image_tag_or_digest = dagster_config.get("docker_image_tag") or "latest"

    deployment: dict[str, Any] = {
        "name": name.replace("_", "-"),
        "image": {
            "repository": ecr_image_uri(f"mitodl/dagster-{name}"),
            "tag": image_tag_or_digest,
            "pullPolicy": "IfNotPresent",
        },
        # The chart puts these on the Deployment and its pod template, and copies
        # them into the container context of every run the location launches
        # (dagster_k8s K8sContainerContext, where the code location's value wins
        # over the run launcher's). The chart has no run-only labels key, so a
        # code server and its run workers share one label set.
        "labels": dagster_workload_labels(Component.worker),
        # Chart key is deploymentStrategy, not strategy.
        "deploymentStrategy": {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
        },
        "dagsterApiGrpcArgs": [
            "-m",
            module,
        ],
        "port": port,
        # Each probe states the exec command the chart would otherwise generate
        # for it, so that grpc_health_check_command can strip the OTel agent off
        # the probe process. Supplying `exec` also makes the chart emit the probe
        # dict verbatim rather than assembling it key by key.
        "startupProbe": {
            "enabled": True,
            "exec": {"command": grpc_health_check_command(port)},
            "periodSeconds": 10,
            "timeoutSeconds": 10,
            "failureThreshold": 60,
            # Allow time for container and gRPC server initialization
            "initialDelaySeconds": 15,
        },
        "readinessProbe": {
            "enabled": True,
            "exec": {"command": grpc_health_check_command(port)},
            "periodSeconds": 20,
            "timeoutSeconds": 10,
            "failureThreshold": 3,
            "initialDelaySeconds": 10,
        },
        "livenessProbe": {
            "enabled": True,
            "exec": {"command": grpc_health_check_command(port)},
            "periodSeconds": 30,
            "timeoutSeconds": 10,
            "failureThreshold": 3,
            "initialDelaySeconds": 60,
        },
        "annotations": irsa_service_account_annotations(
            user_code_role_arns[release_name]
        ),
        "resources": {
            "requests": {
                "cpu": "500m",
                "memory": "1Gi",
            },
            "limits": {
                "cpu": "3000m",
                "memory": "8Gi",
            },
        },
        "env": [
            {
                "name": "DAGSTER_SENSOR_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_MAX_SEND_BYTES",
                "value": "536870912",
            },
            {
                "name": "DAGSTER_GRPC_MAX_RX_BYTES",
                "value": "536870912",
            },
            {
                "name": "DAGSTER_PG_HOST",
                "value": "dagster-pgbouncer.dagster.svc.cluster.local",
            },
            {"name": "DAGSTER_PG_DB", "value": "dagster"},
            {"name": "DAGSTER_BUCKET_NAME", "value": dagster_bucket_name},
            {"name": "DAGSTER_ENVIRONMENT", "value": stack_info.env_suffix},
            {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
            {"name": "DAGSTER_VAULT_ROLE", "value": dagster_code_vault_role.role_name},
            # Ties each Sentry issue to the image it came from. Same git
            # short-ref the Concourse pipeline tagged the image with.
            {"name": "SENTRY_RELEASE", "value": image_tag_or_digest},
            *dagster_otel_env(
                f"dagster-code-{name.replace('_', '-')}", image_tag_or_digest
            ),
            *dagster_run_worker_otel_env(name),
        ],
        "envSecrets": [
            {"name": "dagster-dbt-secrets"},
            {"name": "dagster-postgresql-secret"},
            {"name": "dagster-sentry-secrets"},
        ],
    }

    # data_loading's dlt database sources connect by host and take their
    # credentials from Vault at run time, so only the host is passed through
    # here -- from the owning application's stack, not duplicated in config.
    if name == "data_loading":
        deployment["env"].extend(
            {"name": env_var, "value": data_loading_db_host(app_stack, output_name)}
            for env_var, app_stack, output_name in data_loading_db_stacks
        )
        deployment["env"].extend(
            {"name": env_var, "value": data_loading_edxapp_db_host(edxapp_stack)}
            for env_var, edxapp_stack in data_loading_edxapp_stacks
        )
        if data_loading_superset_stack is not None:
            deployment["env"].append(
                {
                    "name": "SUPERSET_APP_DB_HOST",
                    "value": data_loading_superset_stack.require_output("superset")[
                        "db_host"
                    ],
                }
            )

    # ml's Opik tracing and Prompt Library. Only the non-secret settings live
    # here: the code reads the Keycloak client-credentials from Vault itself, at
    # OPIK_KEYCLOAK_VAULT_MOUNT/OPIK_KEYCLOAK_VAULT_PATH (dagster_server_policy.hcl).
    # No OPIK_API_KEY -- the Keycloak auth hook owns the
    # Authorization header (see the opik stack's OPIK_SDK_KEYCLOAK_AUTH.md).
    # The chart copies a code location's env, volumes and volumeMounts into the
    # run pods it launches (includeConfigInLaunchedRuns), so a location's run
    # workers get the same federated credential as its code server.
    if gcp_credential := gcp_credentials.get(name):
        deployment["env"].extend(gcp_credential.env)
        # Appended, not assigned: the Azure OpenAI block below mounts its own
        # token into the same ml deployment.
        deployment.setdefault("volumes", []).extend(gcp_credential.volumes)
        deployment.setdefault("volumeMounts", []).extend(gcp_credential.volume_mounts)
    # google-genai reads these to construct a Vertex AI client from a bare
    # genai.Client(), with application default credentials.
    if name == "ml" and "ml" in gcp_credentials:
        deployment["env"].extend(
            [
                {"name": "GOOGLE_GENAI_USE_VERTEXAI", "value": "true"},
                {"name": "GOOGLE_CLOUD_PROJECT", "value": GCP_PROJECT},
                {"name": "GOOGLE_CLOUD_LOCATION", "value": "global"},
            ]
        )

    if name == "ml" and opik_enabled:
        deployment["env"].extend(
            [
                {"name": "OPIK_URL_OVERRIDE", "value": opik_api_url()},
                {"name": "OPIK_WORKSPACE", "value": "default"},
                {"name": "OPIK_PROJECT_NAME", "value": "dagster-ml"},
                # Set with the URL so ml moves to the Production Opik and its
                # client in the same pod start, whichever deploys first.
                *(
                    {"name": env_name, "value": env_value}
                    for env_name, env_value in opik_keycloak_vault_env(
                        "dagster-ml"
                    ).items()
                ),
            ]
        )

    # The chart copies volumes, volumeMounts, and env into the container context
    # K8sRunLauncher applies to run workers, so ml's runs get the Azure token as well as
    # its code server. The federated credential names ml's own service account
    # (infrastructure/azure/openai), so a token for another location's account is
    # refused.
    #
    # LLM_AZURE_ENDPOINT is the name ml's definitions.py reads. Its azure_openai client
    # authenticates with an Entra token from DefaultAzureCredential, and only when
    # SUMMARY_PROVIDER=azure_openai selects it, so this wiring alone changes no calls.
    #
    # AZURE_OPENAI_ENDPOINT and OPENAI_API_VERSION are for the Learn embeddings, which
    # ol-llm sends through the openai SDK's AsyncAzureOpenAI. That client reads the API
    # version from OPENAI_API_VERSION only (not AZURE_OPENAI_API_VERSION, which
    # azure_openai_env emits) and has no "v1" special case, so it gets a dated GA
    # version rather than mit_learn's "v1".
    if name == "ml" and azure_openai_stack is not None:
        deployment.setdefault("volumes", []).append(azure_identity_token_volume())
        deployment.setdefault("volumeMounts", []).append(azure_identity_token_mount())
        deployment["env"].extend(
            [
                {"name": env_name, "value": env_value}
                for env_name, env_value in azure_identity_env(
                    azure_openai_stack, "dagster-ml"
                ).items()
            ]
        )
        ml_azure_openai_endpoint = azure_openai_stack.require_output(
            "cognitive_accounts"
        ).apply(lambda accounts: accounts["dagster-ml"]["endpoint"])
        deployment["env"].extend(
            [
                {"name": "LLM_AZURE_ENDPOINT", "value": ml_azure_openai_endpoint},
                {"name": "AZURE_OPENAI_ENDPOINT", "value": ml_azure_openai_endpoint},
                {"name": "OPENAI_API_VERSION", "value": "2024-10-21"},
            ]
        )

    # Prefix of MIT Learn's Qdrant collections ({base}.content_files, {base}.topics),
    # which ml's Learn embeddings smokecheck reads with the read-only key the mit_learn
    # stack writes to secret-data/pipelines/qdrant. Same expression as mit_learn's
    # QDRANT_COLLECTION_NAME: Learn's QA collections are mitlearn-qa, not the -rc
    # suffix of mitlearn_env_suffix above, which only Learn's bucket names use.
    # LEARN_APP_BASE_URL is Learn's frontend URL (mit_learn's MITOL_APP_BASE_URL),
    # which the content-file projection builds an offeror's channel URL from.
    if name == "ml":
        deployment["env"].extend(
            [
                {
                    "name": "LEARN_QDRANT_COLLECTION_BASE",
                    "value": f"mitlearn-{stack_info.env_suffix}",
                },
                {
                    "name": "LEARN_APP_BASE_URL",
                    "value": dagster_config.require("learn_app_base_url"),
                },
            ]
        )

    # Add higher resources for lakehouse deployment (runs dbt)
    if name == "lakehouse":
        lakehouse_cpu_limit = 4
        deployment["resources"] = {
            "requests": {
                "cpu": "1000m",
                "memory": "2Gi",
            },
            "limits": {
                "cpu": f"{lakehouse_cpu_limit * 1000}m",
                "memory": "8Gi",
            },
        }
        # The multiprocess executor otherwise starts multiprocessing.cpu_count()
        # steps at once, which is the node's vCPU count, not this pod's CPU
        # limit, and each step subprocess imports the whole code location.
        # Lakehouse run workers died about 40s after a dbt build fanned out to
        # its Superset steps on 2026-10-12, with the working set climbing toward
        # the 8Gi limit. The env reaches run workers through the container
        # context the chart builds from this env list.
        deployment["env"].append(
            {
                "name": "DAGSTER_MULTIPROCESS_EXECUTOR_MAX_CONCURRENT",
                "value": str(lakehouse_cpu_limit),
            }
        )
        # Lakehouse has slow definitions loading (~19s) due to Airbyte+dbt integration.
        # Increase startup probe delays to prevent race condition when webserver tries
        # to connect before the code location has finished initializing.
        deployment["startupProbe"] = {
            "enabled": True,
            "exec": {"command": grpc_health_check_command(port)},
            "periodSeconds": 10,
            # Allow longer timeout for health check response
            "timeoutSeconds": 10,
            # 1200s total (10s * 120), gives 20s for definitions to load
            "failureThreshold": 120,
            # Delay before first check to let container fully initialize
            "initialDelaySeconds": 30,
        }
        deployment["readinessProbe"] = {
            "enabled": True,
            "exec": {"command": grpc_health_check_command(port)},
            # Less aggressive after startup
            "periodSeconds": 20,
            "timeoutSeconds": 10,
            "failureThreshold": 3,
            "initialDelaySeconds": 30,
        }
        # dbt artifact upload for OpenMetadata ingestion
        deployment["env"].extend(
            [
                {
                    "name": "DBT_ARTIFACTS_S3_BUCKET",
                    "value": dagster_bucket_name,
                },
                {
                    "name": "DBT_ARTIFACTS_S3_PREFIX",
                    "value": "openmetadata/dbt-artifacts",
                },
            ]
        )

    # Increase RAM for legacy edX because of studentmodule loading to memory
    if name == "legacy_openedx":
        deployment["resources"] = {
            "requests": {
                "cpu": "1000m",
                "memory": "4Gi",
            },
            "limits": {
                "cpu": "4000m",
                "memory": "32Gi",
            },
        }

    # openedx run workers peak at 2.8Gi p95 and 4.4Gi max (data-qa, 7d to
    # 2026-12-11). At the default 1Gi request the scheduler packed 14 of them onto
    # one fresh 32Gi node when a course_structure/course_xml fan-out started; the
    # host ran out of memory faster than kubelet eviction reacts, froze, and sat
    # Ready=Unknown for up to an hour until its EC2 status check failed. Requesting
    # near p95 makes the scheduler spread them.
    if name == "openedx":
        deployment["resources"]["requests"]["memory"] = "3Gi"

    # Add AWS profile configuration for edxorg deployment to handle cross-account access
    if name == "edxorg":
        deployment["volumes"] = [
            {
                "name": "aws-config",
                "configMap": {"name": "dagster-aws-profile-config"},
            }
        ]
        deployment["volumeMounts"] = [
            {
                "name": "aws-config",
                "mountPath": "/etc/aws",
                "readOnly": True,
            }
        ]
        # Set AWS_CONFIG_FILE to use the mounted configuration
        deployment["env"].append(
            {"name": "AWS_CONFIG_FILE", "value": "/etc/aws/config"}
        )
        # Give more memory for processing edxorg archives, which are large and
        # cause OOM kills at lower limits.
        deployment["resources"] = {
            "requests": {
                "cpu": "500m",
                "memory": "1Gi",
            },
            "limits": {
                "memory": "32Gi",
            },
        }

    if name in multi_replica_locations:
        deployment["replicaCount"] = 2
        # Spread replicas across nodes so a single node failure doesn't take
        # both down. Soft preference (preferred) avoids scheduling failures on
        # small clusters.
        deployment["affinity"] = {
            "podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "weight": 100,
                        "podAffinityTerm": {
                            "labelSelector": {
                                "matchLabels": {
                                    "deployment": name.replace("_", "-"),
                                }
                            },
                            "topologyKey": "kubernetes.io/hostname",
                        },
                    }
                ]
            }
        }

    deployments_by_release[release_name].append(deployment)

# Referenced by run_launcher.config.run_k8s_config.pod_spec_config in
# dagster_instance.yaml -- see the rationale there. A pod naming a
# nonexistent PriorityClass is rejected outright, so this has to exist before
# the instance ConfigMap that points at it (hence the Helm release's
# depends_on below).
#
# The value is negative deliberately: run workers rank below every priority-0
# pod in the cluster, not just the ones in this namespace. That is broader
# than the incident strictly requires, but these pods have already starved
# StarRocks FE out of the core nodegroup for 5 days (#5183), so ranking batch
# work below anything long-lived is the designation we want. preemption_policy
# Never keeps the relationship one-directional -- run workers queue for
# capacity, they never evict anything themselves.
dagster_run_priority_class = kubernetes.scheduling.v1.PriorityClass(
    f"dagster-run-priority-class-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-run",
        labels=k8s_global_labels.model_dump(),
    ),
    value=-100,
    preemption_policy="Never",
    global_default=False,
    description=(
        "Dagster run workers: preemptible batch work that ranks below all "
        "control-plane pods."
    ),
)

# Lakehouse dbt steps, which ol-data-platform's lakehouse/lib/executor.py runs in
# their own pods. A dbt step pod that is preempted fails the step, and
# run_retries re-runs the whole dbt selection (30-40 minutes on Trino, replacing
# every table it builds). At dagster-run's -100 any ordinary pod can preempt it;
# at 0 it ranks with ordinary pods, so only higher-priority ones can. Still
# preemption_policy Never, so it queues for capacity like a run worker and
# never evicts anything, the daemon included. Step pods naming a class that
# doesn't exist are rejected, so this has to be applied before the code
# location that references it deploys.
dagster_dbt_step_priority_class = kubernetes.scheduling.v1.PriorityClass(
    f"dagster-dbt-step-priority-class-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-dbt-step",
        labels=k8s_global_labels.model_dump(),
    ),
    value=0,
    preemption_policy="Never",
    global_default=False,
    description=(
        "Dagster dbt step pods: not preemptible by ordinary pods, and never "
        "preempt anything themselves."
    ),
)

# How many runs the QueuedRunCoordinator will have in flight at once.
#
# This has to be sized against the environment's PgBouncer connection budget,
# not set globally. Dagster's storage uses NullPool, so a run worker opens a
# fresh connection per query and holds one per concurrent step; measured on
# data-qa on 2026-08-17, 32 run workers were holding ~700 client connections
# between them, around 22 each. At the previous global value of 100, that is
# ~2200 connections -- fine against production's aggregate cap of 4248, and
# 2.9x QA's 764.
#
# QA duly deadlocked. Once the pool was full, every remaining client queued
# behind it, and because query_wait_timeout was 0 (see below) none of them ever
# timed out. The run workers held connections while waiting on connections that
# could only be released by the workers themselves, the daemon blocked
# mid-way through cancelling a backfill, and the whole stack sat frozen for
# days -- 764/764 servers pinned, sv_idle 0, one client queued 2.4 days.
# Nothing could recover on its own because every recovery path needed the
# connection that was unavailable.
#
# Production sets 80 and QA 20 in stack config, both sized against their own
# connection budgets. The 100 here is only a fallback for stacks that set
# nothing; a stack on a small instance class should set its own value rather
# than inherit this one.
dagster_max_concurrent_runs = dagster_config.get_int("max_concurrent_runs") or 100

# event_log_storage's pool_size/max_overflow, same reasoning as
# max_concurrent_runs above: sized against the environment's PgBouncer
# per-pod cap, so it has to be a stack config value rather than a literal in
# dagster_instance.yaml. Production sets 50+100 and QA 30+60, each derived
# against its own cap (see the rationale in dagster_instance.yaml).
#
# The 10+10 fallback here is the pre-incident size. Treat a stack sitting on it
# as unsized, not as measured and fine: QA sat here for a day after Production
# was fixed, on the assumption it had not shown the failure, while its daemon
# logged QueuePool timeouts continuously the whole time.
#
# `or 10` would be wrong here: max_overflow=0 is a legitimate, deliberately
# conservative stack choice (forbid burst connections entirely), and `0 or 10`
# would silently discard it. get_int() returns None when the key is unset, so
# check for that explicitly instead.
dagster_event_log_pool_size = dagster_config.get_int("event_log_pool_size")
if dagster_event_log_pool_size is None:
    dagster_event_log_pool_size = 10

dagster_event_log_max_overflow = dagster_config.get_int("event_log_max_overflow")
if dagster_event_log_max_overflow is None:
    dagster_event_log_max_overflow = 10

# learn_embeddings/model_calls tag limit, sized against each environment's
# dagster-ml text-embedding-3-large deployment. QA's is 300K TPM, above one
# run's largest (250K-token) request but not several, so stacks that set
# nothing keep one run at a time.
dagster_learn_embeddings_run_limit = dagster_config.get_int(
    "learn_embeddings_run_limit"
)
if dagster_learn_embeddings_run_limit is None:
    dagster_learn_embeddings_run_limit = 1

# Has the run launcher hold each code location's runs to its own service account.
# Off by default because an image whose launcher lacks the option can't load
# dagster.yaml. Before a stack turns it on, its daemon, webserver and code location
# images must have the option, and no queued or running run may still name an
# older image, since a run keeps the image it was created with.
dagster_check_run_service_accounts = (
    dagster_config.get_bool("check_run_service_accounts") or False
)

# Has the run coordinator record who launched each run, from the X-Userinfo header
# APISIX sets. Off by default, with the same rollout order as the option above:
# an image without the class can't load dagster.yaml.
if dagster_config.get_bool("record_run_launchers"):
    dagster_run_coordinator = (
        "ol_orchestrate.lib.run_coordinator",
        "AttributedRunCoordinator",
    )
else:
    dagster_run_coordinator = ("dagster.core.run_coordinator", "QueuedRunCoordinator")

# Custom Dagster instance ConfigMap with dynamic credentials support
# Note: We create this before the Helm release so it gets proper ownership
dagster_instance_yaml = (
    Path(__file__)
    .parent.joinpath("dagster_instance.yaml")
    .read_text()
    .replace("MAX_CONCURRENT_RUNS", str(dagster_max_concurrent_runs))
    .replace("RUN_COORDINATOR_MODULE", dagster_run_coordinator[0])
    .replace("RUN_COORDINATOR_CLASS", dagster_run_coordinator[1])
    .replace("EVENT_LOG_POOL_SIZE", str(dagster_event_log_pool_size))
    .replace("EVENT_LOG_MAX_OVERFLOW", str(dagster_event_log_max_overflow))
    .replace("LEARN_EMBEDDINGS_RUN_LIMIT", str(dagster_learn_embeddings_run_limit))
)
if dagster_check_run_service_accounts:
    # A location's workspace name is its deployment's name (dagsterWebserver's
    # workspace.servers below), and a release's service account is the release's.
    code_location_service_accounts = json.dumps(
        {
            deployment["name"]: release_name
            for release_name, deployments in deployments_by_release.items()
            for deployment in deployments
        }
    )
    dagster_instance_yaml = dagster_instance_yaml.replace(
        "# CODE_LOCATION_SERVICE_ACCOUNTS",
        f"code_location_service_accounts: {code_location_service_accounts}",
    )
# The daemon and webserver mount dagster.yaml from the dagster-instance
# ConfigMap via subPath, which kubelet never live-refreshes, and the chart's
# built-in checksum/dagster-instance rollout trigger hashes only its OWN
# values-rendered instance template -- not the extraManifests override below
# that actually carries this file. Without this annotation, edits to
# dagster_instance.yaml deploy the ConfigMap but silently never reach the
# running processes until someone manually restarts them (bit us on the run
# Job TTL fix, #5373): injecting our own content hash into both pod templates
# makes a config edit roll the pods the same way the chart's native checksum
# does.
dagster_instance_checksum_annotation = {
    "checksum/ol-dagster-instance": hashlib.sha256(
        dagster_instance_yaml.encode()
    ).hexdigest(),
}

# Get dagster-k8s image tag from environment variable (set by Concourse)
dagster_k8s_image_tag = os.environ.get("DAGSTER_K8S_IMAGE_TAG")
if dagster_k8s_image_tag:
    dagster_k8s_image_tag_or_digest = dagster_k8s_image_tag
else:
    # Fallback to tag-based reference
    dagster_k8s_image_tag_or_digest = dagster_config.get("docker_image_tag") or "latest"

dagster_k8s_image_config = {
    "repository": ecr_image_uri("mitodl/dagster-k8s"),
    "tag": dagster_k8s_image_tag_or_digest,
    "pullPolicy": "IfNotPresent",
}

# Dagster Helm chart values
dagster_helm_values = {
    "global": {
        "serviceAccountName": "dagster",
        "postgresqlSecretName": "dagster-postgresql-secret",  # pragma: allowlist secret
    },
    "dagster-user-deployments": {"enabled": True, "enableSubchart": False},
    "serviceAccount": {
        "create": True,
        "name": "dagster",
        "annotations": irsa_service_account_annotations(
            dagster_auth_binding.irsa_role.arn
        ),
    },
    # Dagster webserver (UI)
    "dagsterWebserver": {
        "annotations": dagster_instance_checksum_annotation,
        # deploymentLabels is the Deployment's metadata and labels its pod
        # template. Neither reaches spec.selector.
        "deploymentLabels": dagster_workload_labels(Component.webapp),
        "labels": dagster_workload_labels(Component.webapp),
        "image": dagster_k8s_image_config,
        "workspace": {
            "enabled": True,
            "servers": [
                {"host": deployment["name"], "port": deployment["port"]}
                for deployments in deployments_by_release.values()
                for deployment in deployments
            ],
        },
        "replicaCount": 2,
        "service": {
            "type": "ClusterIP",
            "port": 3000,
        },
        "resources": {
            "requests": {
                "cpu": "500m",
                "memory": "1Gi",
            },
            "limits": {
                "cpu": "2000m",
                "memory": "4Gi",
            },
        },
        "livenessProbe": {
            "httpGet": {
                "path": "/server_info",
                "port": 3000,
            },
            "initialDelaySeconds": 60,
            "periodSeconds": 30,
            "timeoutSeconds": 10,
            "failureThreshold": 3,
        },
        "readinessProbe": {
            "httpGet": {
                "path": "/server_info",
                "port": 3000,
            },
            "initialDelaySeconds": 30,
            "periodSeconds": 10,
            "timeoutSeconds": 10,
            "failureThreshold": 3,
        },
        "env": [
            {
                "name": "DAGSTER_PG_HOST",
                "value": "dagster-pgbouncer.dagster.svc.cluster.local",
            },
            {"name": "DAGSTER_PG_DB", "value": "dagster"},
            {"name": "DAGSTER_BUCKET_NAME", "value": dagster_bucket_name},
            {"name": "DAGSTER_ENVIRONMENT", "value": stack_info.env_suffix},
            {"name": "DAGSTER_HOSTNAME", "value": dagster_config.require("domain")},
            {"name": "DAGSTER_AIRBYTE_PORT", "value": "443"},
            {
                "name": "DAGSTER_SENSOR_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_MAX_SEND_BYTES",
                "value": "536870912",
            },
            {
                "name": "DAGSTER_GRPC_MAX_RX_BYTES",
                "value": "536870912",
            },
            {
                # 2 minutes timeout for loading code locations (handles slow locations)
                "name": "DAGSTER_CODE_SERVER_TIMEOUT_SECONDS",
                "value": "120",
            },
            {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
            *dagster_otel_env("dagster-webserver", dagster_k8s_image_tag_or_digest),
        ],
        "envSecrets": [
            {"name": "dagster-dbt-secrets"},
            {"name": "dagster-postgresql-secret"},
        ],
    },
    # Dagster daemon (background job scheduler)
    "dagsterDaemon": {
        "annotations": dagster_instance_checksum_annotation,
        "deploymentLabels": dagster_workload_labels(Component.controller),
        "labels": dagster_workload_labels(Component.controller),
        "image": dagster_k8s_image_config,
        "env": [
            {
                "name": "DAGSTER_PG_HOST",
                "value": "dagster-pgbouncer.dagster.svc.cluster.local",
            },
            {"name": "DAGSTER_PG_DB", "value": "dagster"},
            {"name": "DAGSTER_BUCKET_NAME", "value": dagster_bucket_name},
            {"name": "DAGSTER_ENVIRONMENT", "value": stack_info.env_suffix},
            {"name": "DAGSTER_HOSTNAME", "value": dagster_config.require("domain")},
            {"name": "DAGSTER_AIRBYTE_PORT", "value": "443"},
            {
                "name": "DAGSTER_SENSOR_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_TIMEOUT_SECONDS",
                "value": "300",
            },
            {
                "name": "DAGSTER_GRPC_MAX_SEND_BYTES",
                "value": "536870912",
            },
            {
                "name": "DAGSTER_GRPC_MAX_RX_BYTES",
                "value": "536870912",
            },
            {
                # 2 minutes timeout for loading code locations (handles slow locations)
                "name": "DAGSTER_CODE_SERVER_TIMEOUT_SECONDS",
                "value": "120",
            },
            {
                # Without this, an asset backfill evaluated while its code
                # location is unloadable fails and cancels its queued and running
                # runs. With it, the daemon skips that tick, logs a warning, and
                # resumes once the location loads again (dagster
                # _core/execution/asset_backfill.py,
                # _check_validity_of_asset_backfill_data_and_should_process_backfill).
                # The gate is "any location unloadable", not the backfill's own,
                # so a real definition change only fails the backfill once every
                # location loads, and a location that never loads leaves the
                # backfill waiting. A deploy restarts the daemon and the
                # locations together, which multi_replica_locations doesn't
                # cover: the 3,298 queued runs of a Learn embeddings backfill
                # were canceled that way on 2026-11-19.
                "name": "DAGSTER_BACKFILL_RETRY_DEFINITION_CHANGED_ERROR",
                "value": "true",
            },
            {
                # A run status sensor processes at most this many runs per tick,
                # and run_failure_notification_sensor sets
                # monitor_all_code_locations=True, which pins its *fetch* limit
                # to the same number (dagster
                # _core/definitions/run_status_sensor_definition.py,
                # _get_run_status_sensor_fetch_limit). At the default 30s tick
                # the stock value of 5 is a ceiling of 5 * 2880 = 14,400 runs
                # per day for every code location combined.
                #
                # Production failures arrived at ~12,000/day through August
                # 2026 -- 84% of that ceiling -- so the sensor had no headroom
                # to recover from a backlog and did not. On 2026-08-25 it was
                # reporting runs that had executed on 2026-08-13: a twelve day
                # lag, which made every Sentry timestamp a report time rather
                # than a failure time and left issues looking live long after
                # the underlying defect was fixed.
                #
                # 25 gives ~72,000/day, roughly 6x the observed failure rate, so
                # a burst is absorbed rather than queued. Deliberately not
                # higher: each processed run costs the daemon an event log read,
                # and Sentry ingest scales with this number during a runaway
                # (the Slack path is already rate limited per fingerprint,
                # Sentry is not).
                "name": "DAGSTER_RUN_STATUS_SENSOR_PROCESS_LIMIT",
                "value": "25",
            },
            {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
            *dagster_otel_env("dagster-daemon", dagster_k8s_image_tag_or_digest),
        ],
        "envSecrets": [
            {"name": "dagster-dbt-secrets"},
            {"name": "dagster-postgresql-secret"},
        ],
        # Every connection the daemon makes goes to one destination tuple -- the
        # PgBouncer ClusterIP on 5432 -- so its concurrent connection ceiling is
        # the size of the pod's ephemeral port range, and nothing else in the
        # cluster shares those ports because each pod has its own netns. The
        # kernel default of 32768-60999 is 28232 ports, and on 2026-08-18 the
        # daemon consumed all of them: TIME_WAIT is a fixed 60s, so the 331
        # connects/second the NullPool storages were doing parked ~20k sockets
        # at steady state and any burst pushed the total past the range, after
        # which connect() returns EADDRNOTAVAIL.
        #
        # The pooled storage classes in dagster_instance.yaml are the actual fix
        # for that churn; this widens the range to 55296 ports so the pod has
        # room to absorb a burst regardless, and so a future regression degrades
        # instead of failing outright. It is deliberately not a substitute --
        # doubling the range only doubles the rate that exhausts it.
        #
        # net.ipv4.ip_local_port_range has been a Kubernetes safe sysctl since
        # 1.27 (the cluster runs 1.36), so it needs no kubelet allowlist and
        # passes the baseline Pod Security Standard.
        "podSecurityContext": {
            "sysctls": [
                {"name": "net.ipv4.ip_local_port_range", "value": "10240 65535"},
            ],
        },
        "resources": {
            "requests": {
                "cpu": "500m",
                "memory": "1Gi",
            },
            "limits": {
                "cpu": "2000m",
                "memory": "4Gi",
            },
        },
    },
    # PostgreSQL configuration (using standalone PgBouncer for connection pooling)
    "postgresql": {
        "enabled": False,  # We're using external RDS via standalone PgBouncer
        # Point to the PgBouncer service instead of direct RDS
        "postgresqlHost": "dagster-pgbouncer.dagster.svc.cluster.local",
        "postgresqlDatabase": "dagster",
        "postgresqlPort": 5432,
    },
    # Tell Dagster to use our externally-managed secret
    "generatePostgresqlPasswordSecret": False,
    # Add custom instance ConfigMap with dynamic credential support
    "extraManifests": [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "dagster-instance",
            },
            "data": {
                "dagster.yaml": dagster_instance_yaml,
            },
        }
    ],
    "runLauncher": {
        "type": "K8sRunLauncher",
        "config": {
            "k8sRunLauncher": {
                "imagePullPolicy": "IfNotPresent",
                "loadInclusterConfig": True,
                "envConfigMaps": [],
                "envVars": [
                    "DAGSTER_PG_HOST=dagster-pgbouncer.dagster.svc.cluster.local",
                    "DAGSTER_PG_DB=dagster",
                    f"DAGSTER_BUCKET_NAME={dagster_bucket_name}",
                    f"DAGSTER_ENVIRONMENT={stack_info.env_suffix}",
                    "AWS_DEFAULT_REGION=us-east-1",
                ],
                "envSecrets": [
                    {"name": "dagster-dbt-secrets"},
                    {"name": "dagster-postgresql-secret"},
                ],
                "volumeMounts": [],
                "volumes": [],
                "jobNamespace": dagster_namespace,
            },
        },
    },
}

CODE_SERVER_PORTS = {location["name"]: location["port"] for location in code_locations}

# What Dagster's pods may connect to. The December 2026 attacker's payloads ran
# in run pods and from there scanned the cluster's services and reached the
# Kubernetes API and the node metadata service. Policies add up, so a pod that
# none of the narrower ones selects gets DNS and nothing else. That includes
# Jobs started by hand in this namespace: give them the run_worker component
# label if they need what a run does.
HTTP_PORT = 80
OTLP_HTTP_PORT = 4318
QDRANT_PORTS = [6333, 6334]
STARROCKS_FE_QUERY_PORT = 9030
dagster_egress_policies = []
if dagster_config.get_bool("network_policies_enabled"):
    pgbouncer_egress_rule = k8s_egress.pods_rule(
        {"component": "pgbouncer"}, [DEFAULT_POSTGRES_PORT]
    )
    otlp_egress_rule = k8s_egress.pods_rule(
        {"app.kubernetes.io/name": "alloy-receiver"},
        [OTLP_HTTP_PORT],
        namespace="grafana",
    )
    kubernetes_api_egress_rule = k8s_egress.kubernetes_api_rule(
        data_vpc["k8s_service_subnet_cidr"]
    )
    data_vpc_postgres_egress_rule = k8s_egress.vpc_rule(
        data_vpc["cidr"],
        [DEFAULT_POSTGRES_PORT],
        except_cidrs=k8s_pod_subnet_cidrs,
    )
    # Code servers and the runs they define load the same code, so they get the
    # same rules: a common set, then what a single code location needs on top.
    user_code_egress_rules = [
        k8s_egress.public_https_rule(),
        pgbouncer_egress_rule,
        otlp_egress_rule,
        k8s_egress.pods_rule(
            {"app.kubernetes.io/component": "fe"},
            [STARROCKS_FE_QUERY_PORT],
            namespace="starrocks",
        ),
    ]
    application_database_egress_rules = k8s_egress.application_database_rules(
        network_stack
    )
    code_location_egress_rules = {
        # Many podcast feeds are listed at http:// addresses. Superset's database
        # is in the data VPC and Keycloak's in the operations VPC.
        "data-loading": [
            k8s_egress.public_tcp_rule([HTTP_PORT]),
            *application_database_egress_rules,
            data_vpc_postgres_egress_rule,
            k8s_egress.vpc_rule(
                operations_vpc["cidr"],
                [DEFAULT_POSTGRES_PORT],
                except_cidrs=operations_vpc["k8s_pod_subnet_cidrs"],
            ),
        ],
        "legacy-openedx": application_database_egress_rules,
        "ml": [k8s_egress.public_tcp_rule(QDRANT_PORTS)],
    }
    dagster_egress_policies = [
        k8s_egress.egress_policy(
            f"dagster-{policy_name}-{stack_info.env_suffix}",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=f"dagster-{policy_name}",
                namespace=dagster_namespace,
                labels=k8s_global_labels.model_dump(),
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
                "control-plane-egress",
                k8s_egress.label_in(
                    "component", ["dagster-webserver", "dagster-daemon"]
                ),
                [
                    k8s_egress.public_https_rule(),
                    kubernetes_api_egress_rule,
                    pgbouncer_egress_rule,
                    otlp_egress_rule,
                    k8s_egress.pods_rule(
                        {
                            "app.kubernetes.io/name": "dagster-user-deployments",
                            "component": "user-deployments",
                        },
                        list(CODE_SERVER_PORTS.values()),
                    ),
                ],
            ),
            (
                "code-server-egress",
                k8s_egress.label_in("component", ["user-deployments"]),
                user_code_egress_rules,
            ),
            (
                "run-egress",
                k8s_egress.label_in(
                    "app.kubernetes.io/component", ["run_worker", "step_worker"]
                ),
                user_code_egress_rules,
            ),
            # lakehouse's runs start a pod per step (k8s_job_executor).
            (
                "lakehouse-run-egress",
                kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels={
                        "app.kubernetes.io/component": "run_worker",
                        "dagster/code-location": "lakehouse",
                    }
                ),
                [kubernetes_api_egress_rule],
            ),
            *(
                (
                    f"{location}-{workload}-egress",
                    kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels={location_label: location}
                    ),
                    rules,
                )
                for location, rules in code_location_egress_rules.items()
                for workload, location_label in (
                    ("run", "dagster/code-location"),
                    ("code-server", "deployment"),
                )
            ),
            (
                "database-egress",
                k8s_egress.label_in("component", ["pgbouncer", "sql-exporter"]),
                [data_vpc_postgres_egress_rule],
            ),
        )
    ]

# Deploy Dagster using Helm
# Note: Using local vendored chart with JSON schema files removed.
# This works around a Pulumi/Helm SDK bug where schema validation fails
# on external $ref URLs (https://kubernetesjsonschema.dev).
# To update charts, run: ./vendor_charts.sh
dagster_chart_path = str(
    Path(__file__).parent
    / "helm-charts"
    / f"dagster-{DAGSTER_CHART_VERSION}-noschema.tgz"
)
dagster_helm_release = kubernetes.helm.v3.Release(
    f"dagster-helm-release-{stack_info.env_suffix}",
    kubernetes.helm.v3.ReleaseArgs(
        name="dagster",
        namespace=dagster_namespace,
        chart="dagster",
        version=DAGSTER_CHART_VERSION,
        cleanup_on_fail=True,
        max_history=10,
        values=dagster_helm_values,
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://dagster-io.github.io/helm"
        ),
    ),
    opts=ResourceOptions(
        depends_on=[
            dagster_db_secret,
            dagster_dbt_secrets,
            dagster_auth_binding,
            dagster_run_priority_class,
            *dagster_egress_policies,
        ]
    ),
)

# Deploy Dagster user code separately - one deployment per code location
dagster_user_code_service_accounts = {
    release_name: kubernetes.core.v1.ServiceAccount(
        f"{release_name}-service-account-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=release_name,
            namespace=dagster_namespace,
            annotations=irsa_service_account_annotations(
                user_code_role_arns[release_name]
            ),
            labels=k8s_global_labels.model_dump(),
        ),
    )
    for release_name in USER_CODE_RELEASES
}

# Vault's Kubernetes auth reviews a login token with the token itself, so each
# account whose pods log in to Vault needs this.
dagster_user_code_cluster_role_binding = kubernetes.rbac.v1.ClusterRoleBinding(
    f"dagster-user-code-cluster-role-binding-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-user-code:cluster-auth",
        labels=k8s_global_labels.model_dump(),
    ),
    role_ref=kubernetes.rbac.v1.RoleRefArgs(
        api_group="rbac.authorization.k8s.io",
        kind="ClusterRole",
        name="system:auth-delegator",
    ),
    subjects=[
        kubernetes.rbac.v1.SubjectArgs(
            kind="ServiceAccount",
            name=release_name,
            namespace=dagster_namespace,
        )
        for release_name in USER_CODE_RELEASES
    ],
)

# The chart's Role lets lakehouse create and patch Jobs and pods, and RBAC can't
# limit which service account they run as. Jobs are checked as well as pods
# because a Job's pods are created by the Job controller, not by lakehouse.
LAKEHOUSE_POD_SPECS = {
    "jobs": ("batch", "object.spec.template.spec"),
    "pods": ("", "object.spec"),
}
lakehouse_admission_policy_bindings = []
for resource, (api_group, pod_spec) in LAKEHOUSE_POD_SPECS.items():
    policy_name = f"{LAKEHOUSE_USER_CODE_RELEASE}-{resource}-service-account"
    lakehouse_policy = kubernetes.admissionregistration.v1.ValidatingAdmissionPolicy(
        f"{policy_name}-admission-policy-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=policy_name, labels=k8s_global_labels.model_dump()
        ),
        spec=kubernetes.admissionregistration.v1.ValidatingAdmissionPolicySpecArgs(
            failure_policy="Fail",
            match_constraints=kubernetes.admissionregistration.v1.MatchResourcesArgs(
                resource_rules=[
                    kubernetes.admissionregistration.v1.NamedRuleWithOperationsArgs(
                        api_groups=[api_group],
                        api_versions=["*"],
                        operations=["CREATE", "UPDATE"],
                        resources=[resource],
                    )
                ]
            ),
            match_conditions=[
                kubernetes.admissionregistration.v1.MatchConditionArgs(
                    name="requested-by-lakehouse",
                    expression=(
                        "request.userInfo.username == 'system:serviceaccount:"
                        f"{dagster_namespace}:{LAKEHOUSE_USER_CODE_RELEASE}'"
                    ),
                )
            ],
            validations=[
                kubernetes.admissionregistration.v1.ValidationArgs(
                    expression=(
                        f"has({pod_spec}.serviceAccountName) && "
                        f"{pod_spec}.serviceAccountName == "
                        f"'{LAKEHOUSE_USER_CODE_RELEASE}'"
                    ),
                    message=(
                        f"{LAKEHOUSE_USER_CODE_RELEASE} may only run {resource} as "
                        "itself"
                    ),
                )
            ],
        ),
    )
    lakehouse_admission_policy_bindings.append(
        kubernetes.admissionregistration.v1.ValidatingAdmissionPolicyBinding(
            f"{policy_name}-admission-policy-binding-{stack_info.env_suffix}",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=policy_name, labels=k8s_global_labels.model_dump()
            ),
            spec=kubernetes.admissionregistration.v1.ValidatingAdmissionPolicyBindingSpecArgs(
                policy_name=lakehouse_policy.metadata.name,
                validation_actions=["Deny"],
                match_resources=kubernetes.admissionregistration.v1.MatchResourcesArgs(
                    namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels={"kubernetes.io/metadata.name": dagster_namespace}
                    )
                ),
            ),
        )
    )


def dagster_user_code_helm_release(
    release_name: str, depends_on: list[Resource]
) -> kubernetes.helm.v3.Release:
    """Deploy the code locations that share one service account.

    :param release_name: The Helm release, and the service account it runs as.
    :param depends_on: Resources the release waits for beyond the shared ones.
    :returns: The Helm release.
    :rtype: kubernetes.helm.v3.Release
    """
    return kubernetes.helm.v3.Release(
        f"{release_name}-release-{stack_info.env_suffix}",
        kubernetes.helm.v3.ReleaseArgs(
            name=release_name,
            namespace=dagster_namespace,
            chart="dagster-user-deployments",
            version=DAGSTER_CHART_VERSION,
            cleanup_on_fail=True,
            max_history=10,
            disable_openapi_validation=True,
            values={
                "global": {"serviceAccountName": release_name},
                "deployments": deployments_by_release[release_name],
                "serviceAccount": {"create": False, "name": release_name},
                # A Role that creates and deletes Jobs and pods in the namespace.
                "rbacEnabled": release_name == LAKEHOUSE_USER_CODE_RELEASE,
            },
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://dagster-io.github.io/helm"
            ),
        ),
        opts=ResourceOptions(
            depends_on=[
                dagster_dbt_secrets,
                dagster_db_secret,
                dagster_user_code_service_accounts[release_name],
                dagster_user_code_cluster_role_binding,
                dagster_helm_release,
                aws_profile_configmap,
                edxorg_gcp_secret,
                *(credential.configmap for credential in gcp_credentials.values()),
                *depends_on,
            ]
        ),
    )


# The chart names each location's Service after the location alone, and Helm
# refuses to create one another release owns. The default release goes first, so
# that it has let go of a Service before the location's own release creates it.
dagster_user_code_release = dagster_user_code_helm_release(
    DEFAULT_USER_CODE_RELEASE, depends_on=[]
)
dagster_user_code_releases = [
    dagster_user_code_release,
    dagster_user_code_helm_release(
        ML_USER_CODE_RELEASE,
        depends_on=[dagster_user_code_release, dagster_ml_iam_policy_attachment],
    ),
    dagster_user_code_helm_release(
        LAKEHOUSE_USER_CODE_RELEASE,
        depends_on=[dagster_user_code_release, *lakehouse_admission_policy_bindings],
    ),
    dagster_user_code_helm_release(
        DATA_LOADING_USER_CODE_RELEASE, depends_on=[dagster_user_code_release]
    ),
]

# Run and step workers are Job pods, and Jobs have no scale subresource, so a
# budget with maxUnavailable can't count its expected pods: the disruption
# controller reports SyncFailed and emits CalculateExpectedPodCountFailed on
# every sync (18,021 events from the run worker budget by 2026-11-09, though
# evictions still failed closed). An integer minAvailable is the form
# Kubernetes supports for pods without a scalable controller; it counts the
# matching pods directly. Set above any number that can run at once, it keeps
# disruptionsAllowed at 0: no worker is ever evicted.
DAGSTER_WORKER_PDB_MIN_AVAILABLE = 10_000

# Pod Disruption Budget for run workers
dagster_run_worker_pdb = kubernetes.policy.v1.PodDisruptionBudget(
    f"dagster-run-worker-pdb-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-run-worker-pdb",
        namespace=dagster_namespace,
        labels=k8s_global_labels.model_dump(),
    ),
    spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
        min_available=DAGSTER_WORKER_PDB_MIN_AVAILABLE,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={
                "app.kubernetes.io/component": "run_worker",
            },
        ),
    ),
    opts=ResourceOptions(
        depends_on=[dagster_helm_release, *dagster_user_code_releases]
    ),
)

# Step pods, launched by k8s_job_executor (lakehouse), carry
# app.kubernetes.io/component: step_worker, so the run worker budget above does
# not cover them and a drain evicts a step mid-run. The run worker that launched
# it survives, but the step fails; for a dbt step that means run_retries
# re-runs the whole selection. Same budget as run workers.
dagster_step_worker_pdb = kubernetes.policy.v1.PodDisruptionBudget(
    f"dagster-step-worker-pdb-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="dagster-step-worker-pdb",
        namespace=dagster_namespace,
        labels=k8s_global_labels.model_dump(),
    ),
    spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
        min_available=DAGSTER_WORKER_PDB_MIN_AVAILABLE,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={
                "app.kubernetes.io/component": "step_worker",
            },
        ),
    ),
    opts=ResourceOptions(
        depends_on=[dagster_helm_release, *dagster_user_code_releases]
    ),
)

# Run workers execute code-location code, so anything that can launch a run (the
# webserver's GraphQL API checks no token; only the APISIX route does) runs code as
# a code location's service account. Without a NetworkPolicy any pod in the
# cluster, and any run worker, can reach the webserver, the code servers and
# pgbouncer. These policies admit traffic only from the components that need it.
# Kubelet probes come from the node, which NetworkPolicy always admits.
if dagster_config.get_bool("network_policies_enabled"):

    def _peer(
        component_labels: dict[str, str], namespace: str | None = None
    ) -> kubernetes.networking.v1.NetworkPolicyPeerArgs:
        """Select pods by label, in this namespace unless one is named.

        :param component_labels: Pod labels the peer must carry.
        :param namespace: Namespace of the peer; the stack's own when omitted.
        :returns: A NetworkPolicy peer.
        :rtype: kubernetes.networking.v1.NetworkPolicyPeerArgs
        """
        return kubernetes.networking.v1.NetworkPolicyPeerArgs(
            namespace_selector=(
                kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels={"kubernetes.io/metadata.name": namespace}
                )
                if namespace
                else None
            ),
            pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=component_labels
            ),
        )

    webserver_peer = _peer({"component": "dagster-webserver"})
    daemon_peer = _peer({"component": "dagster-daemon"})

    def _network_policy(
        name: str,
        pod_labels: dict[str, str],
        ingress: list[kubernetes.networking.v1.NetworkPolicyIngressRuleArgs],
    ) -> kubernetes.networking.v1.NetworkPolicy:
        """Declare an ingress-only NetworkPolicy in the Dagster namespace.

        :param name: Policy name.
        :param pod_labels: Labels of the pods the policy protects.
        :param ingress: The rules admitting traffic; everything else is denied.
        :returns: The policy.
        :rtype: kubernetes.networking.v1.NetworkPolicy
        """
        return kubernetes.networking.v1.NetworkPolicy(
            f"{name}-{stack_info.env_suffix}",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=name,
                namespace=dagster_namespace,
                labels=k8s_global_labels.model_dump(),
            ),
            spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
                pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=pod_labels
                ),
                policy_types=["Ingress"],
                ingress=ingress,
            ),
        )

    # The webserver serves GraphQL without authentication, so only the gateway
    # that enforces OIDC may reach it. Run workers, the daemon and the code
    # servers never call it. Nothing scrapes it: the ServiceMonitors cover
    # pgbouncer and the SQL exporter only.
    #
    # OpenMetadata's Dagster ingestion (substructure/open_metadata,
    # scripts/dagster_metadata.py) is the one in-cluster caller, and it is left
    # out on purpose: OpenMetadata runs test-connection workflows that fetch
    # URLs a user supplies, so admitting its pods admits whoever can drive
    # OpenMetadata. It goes through the gateway instead; see
    # openmetadata_gateway.py.
    _network_policy(
        "dagster-webserver-ingress",
        {"component": "dagster-webserver"},
        [
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    _peer(
                        {
                            "app.kubernetes.io/name": "apache-apisix",
                            "app.kubernetes.io/component": "gateway",
                        },
                        namespace="operations",
                    ),
                ],
                ports=[kubernetes.networking.v1.NetworkPolicyPortArgs(port=3000)],
            )
        ],
    )

    # Code servers take gRPC from the webserver (repository and sensor reads) and
    # the daemon (ticks, backfills, run launches). Run and step workers load the
    # code in-process and are deliberately not admitted: they run arbitrary
    # asset code, and a code server executes whatever a caller asks of it.
    _network_policy(
        "dagster-code-server-ingress",
        {
            "app.kubernetes.io/name": "dagster-user-deployments",
            "component": "user-deployments",
        },
        [
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[webserver_peer, daemon_peer],
                ports=[
                    kubernetes.networking.v1.NetworkPolicyPortArgs(port=port)
                    for port in CODE_SERVER_PORTS.values()
                ],
            )
        ],
    )

    # Every Dagster pod in the namespace (webserver, daemon, run and step
    # workers) talks to the database through pgbouncer; Alloy scrapes the
    # exporter sidecar's metrics port.
    _network_policy(
        "dagster-pgbouncer-ingress",
        {"component": "pgbouncer"},
        [
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    kubernetes.networking.v1.NetworkPolicyPeerArgs(
                        pod_selector=kubernetes.meta.v1.LabelSelectorArgs()
                    )
                ],
                ports=[kubernetes.networking.v1.NetworkPolicyPortArgs(port=5432)],
            ),
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    _peer(
                        {"app.kubernetes.io/name": "alloy-metrics"},
                        namespace="grafana",
                    )
                ],
                ports=[kubernetes.networking.v1.NetworkPolicyPortArgs(port=9127)],
            ),
        ],
    )

# The second replica of a multi-replica code server only helps if both are
# never evicted together. Without a budget, a drain (Karpenter consolidation or
# drift, an ASG instance refresh through NTH) can take both down, and while the
# location is gone its sensors and schedules stop and every backfill waits.
# maxUnavailable 1 lets drains proceed one replica at a time. When the second
# replica is already gone (same spot node, or unready elsewhere), an
# interruption still loses the location: the eviction is refused and the pod
# dies with the node, the same outcome as with no budget. AlwaysAllow keeps a
# location whose replicas are both unready from blocking drains for
# Karpenter's 48h termination grace. The selector is the chart's Deployment
# selector, which run and step workers don't carry.
dagster_code_server_pdbs = [
    kubernetes.policy.v1.PodDisruptionBudget(
        f"dagster-code-server-pdb-{deployment_name}-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"dagster-code-server-{deployment_name}",
            namespace=dagster_namespace,
            labels=k8s_global_labels.model_dump(),
        ),
        spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
            max_unavailable=1,
            unhealthy_pod_eviction_policy="AlwaysAllow",
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={
                    "app.kubernetes.io/instance": USER_CODE_RELEASE_BY_LOCATION.get(
                        deployment_name.replace("-", "_"), DEFAULT_USER_CODE_RELEASE
                    ),
                    "component": "user-deployments",
                    "deployment": deployment_name,
                },
            ),
        ),
        opts=ResourceOptions(depends_on=dagster_user_code_releases),
    )
    for deployment_name in sorted(
        location.replace("_", "-") for location in multi_replica_locations
    )
]

# APISix route configuration
dagster_tls_secret_name = "dagster-tls-pair"  # pragma: allowlist secret # noqa: S105
cert_manager_certificate = OLCertManagerCert(
    f"dagster-cert-manager-certificate-{stack_info.env_suffix}",
    cert_config=OLCertManagerCertConfig(
        application_name="dagster",
        k8s_namespace=dagster_namespace,
        k8s_labels=k8s_global_labels.model_dump(),
        create_apisixtls_resource=True,
        dest_secret_name=dagster_tls_secret_name,
        dns_names=[dagster_config.require("domain")],
    ),
)

# Shared plugin config.  The single route below referenced no plugin config, so
# the Dagster webserver emitted no prometheus series and no OTLP span, and every
# response -- including the very large GraphQL payloads Dagit fetches for the
# runs and asset-graph views -- went out uncompressed.
#
# enable_cors=False: Dagit is a same-origin SPA behind an APISIX-managed session
# cookie.  The wildcard reflect-with-credentials CORS default would let any
# origin read an authenticated GraphQL response using the operator's own
# session, which is a grant nothing here needs.
dagster_shared_plugins = OLApisixSharedPlugins(
    f"dagster-{stack_info.env_suffix}-ol-shared-plugins",
    plugin_config=OLApisixSharedPluginsConfig(
        application_name="dagster",
        resource_suffix="ol-shared-plugins",
        k8s_namespace=dagster_namespace,
        k8s_labels=k8s_global_labels.model_dump(),
        enable_cors=False,
    ),
)

# OpenMetadata's Dagster ingestion can't log in through Keycloak, so it gets a key
# and a path that runs its own two queries only.
openmetadata_route_configs: list[OLApisixRouteConfig] = []
openmetadata_route_dependencies: list[Resource] = []
if dagster_config.get_bool("openmetadata_ingestion_route"):
    openmetadata_key_secret_name = (
        "openmetadata-ingestion-key"  # pragma: allowlist secret  # noqa: S105
    )
    # The ingress controller takes a key-auth consumer's key from the `key` field.
    openmetadata_key_secret = kubernetes.core.v1.Secret(
        f"dagster-openmetadata-ingestion-key-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=openmetadata_key_secret_name,
            namespace=dagster_namespace,
            labels=k8s_global_labels.model_dump(),
        ),
        string_data={
            "key": Output.secret(
                read_yaml_secrets(
                    Path(f"open_metadata/secrets.{stack_info.env_suffix}.yaml")
                )["dagster"]["gateway_key"]
            ),
        },
        opts=ResourceOptions(delete_before_replace=True),
    )
    openmetadata_consumer = kubernetes.apiextensions.CustomResource(
        f"dagster-openmetadata-apisix-consumer-{stack_info.env_suffix}",
        api_version="apisix.apache.org/v2",
        kind="ApisixConsumer",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=OPENMETADATA_CONSUMER_NAME,
            namespace=dagster_namespace,
            labels=k8s_global_labels.model_dump(),
        ),
        spec={
            "ingressClassName": "apache-apisix",
            "authParameter": {
                "keyAuth": {"secretRef": {"name": openmetadata_key_secret_name}},
            },
        },
        opts=ResourceOptions(depends_on=[openmetadata_key_secret]),
    )
    openmetadata_route_dependencies.append(openmetadata_consumer)
    openmetadata_route_configs.append(
        OLApisixRouteConfig(
            route_name="dagster-openmetadata",
            # Above the OIDC route's /*, which would send the ingestion to log in.
            priority=20,
            shared_plugin_config_name=dagster_shared_plugins.resource_name,
            hosts=[dagster_config.require("domain")],
            paths=[OPENMETADATA_GRAPHQL_PATH],
            backend_service_name="dagster-dagster-webserver",
            backend_service_port=3000,
            # The ingestion waits 120s for a large code location's assets.
            timeout_read="150s",
            plugins=openmetadata_route_plugins(dagster_namespace),
        )
    )

dagster_apisix_route = OLApisixRoute(
    f"dagster-apisix-route-{stack_info.env_suffix}",
    route_configs=[
        OLApisixRouteConfig(
            route_name="dagster",
            priority=10,
            shared_plugin_config_name=dagster_shared_plugins.resource_name,
            hosts=[dagster_config.require("domain")],
            paths=["/*"],
            backend_service_name="dagster-dagster-webserver",
            backend_service_port=3000,
            plugins=[
                OLApisixPluginConfig(
                    **dagster_oidc_resources.get_full_oidc_plugin_config(
                        unauth_action="auth"
                    )
                ),
            ],
        ),
        *openmetadata_route_configs,
    ],
    k8s_namespace=dagster_namespace,
    k8s_labels=k8s_global_labels.model_dump(),
    opts=ResourceOptions(
        depends_on=[
            dagster_helm_release,
            *dagster_user_code_releases,
            dagster_oidc_resources,
            dagster_shared_plugins,
            *openmetadata_route_dependencies,
        ]
    ),
)

# Exports
export(
    "dagster_app",
    {
        "rds_host": dagster_db.db_instance.address,
        "namespace": dagster_namespace,
        "helm_release": dagster_helm_release.name,
        "user_code_release": dagster_user_code_release.name,
        "service_name": "dagster-dagster-webserver",
        "irsa_role_arn": dagster_auth_binding.irsa_role.arn,
        "domain": dagster_config.require("domain"),
    },
)
export(
    "dbt_artifacts",
    {
        "s3_bucket": dagster_bucket_name,
        "s3_prefix": "openmetadata/dbt-artifacts",
    },
)
export("irx_export_bucket", irx_export_bucket.bucket_v2.bucket)
