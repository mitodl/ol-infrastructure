import json
from typing import Any

from pulumi import (
    ROOT_STACK_RESOURCE,
    Alias,
    Config,
    ResourceOptions,
    export,
)
from pulumi_aws import athena, glue, iam, s3

from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.iam_helper import (
    DATA_LAKE_STAGES,
    UNREBUILDABLE_DATA_LAKE_STAGES,
    cross_environment_glue_denial,
    data_lake_bucket_arns,
    data_lake_glue_resources,
    lint_iam_policy,
)
from ol_infrastructure.lib.ol_types import AWSBase
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)

current_aws_account = s3.get_canonical_user_id()
data_warehouse_config = Config("data_warehouse")
data_lake_query_engine_config = Config("data-lake-query-engine")
stack_info = parse_stack()
kms_stack = make_stack_reference(projects.KMS, stack_info.name)
aws_config = AWSBase(
    tags={
        "OU": "data",
        "Environment": f"data-{stack_info.env_suffix}",
        "Owner": "platform-engineering",
        "Application": "data-warehouse",
    },
)
s3_kms_key = kms_stack.require_output("kms_s3_data_analytics_key")

results_bucket_config = S3BucketConfig(
    bucket_name=f"ol-warehouse-results-{stack_info.env_suffix}",
    server_side_encryption_enabled=True,
    kms_key_id=s3_kms_key["id"],
    bucket_key_enabled=True,
    # Query results are cold storage: safe for archive tiers.
    intelligent_tiering_archive_access_days=90,
    intelligent_tiering_deep_archive_access_days=180,
    lifecycle_rules=[
        s3.BucketLifecycleConfigurationRuleArgs(
            id="expire_old_query_results",
            status="Enabled",
            expiration=s3.BucketLifecycleConfigurationRuleExpirationArgs(days=30),
        )
    ],
    tags=aws_config.tags,
)
results_bucket = OLBucket(
    f"ol_warehouse_results_bucket_{stack_info.env_suffix}",
    config=results_bucket_config,
    opts=ResourceOptions(
        aliases=[
            Alias(
                name=f"ol_warehouse_results_bucket_{stack_info.env_suffix}",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"ol_warehouse_results_bucket_{stack_info.env_suffix}_block_public_access",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)

athena_warehouse_workgroup = athena.Workgroup(
    f"ol_warehouse_athena_workgroup_{stack_info.env_suffix}",
    name=f"ol-warehouse-{stack_info.env_suffix}",
    description=(
        f"Data warehousing for MIT Open Learning in the {stack_info.name} environment"
    ),
    state="ENABLED",
    tags=aws_config.merged_tags({"Name": f"ol-warehouse-{stack_info.env_suffix}"}),
    configuration=athena.WorkgroupConfigurationArgs(
        result_configuration=athena.WorkgroupConfigurationResultConfigurationArgs(
            encryption_configuration=athena.WorkgroupConfigurationResultConfigurationEncryptionConfigurationArgs(
                encryption_option="SSE_KMS",
                kms_key_arn=s3_kms_key["arn"],
            ),
            output_location=results_bucket.bucket_v2.bucket.apply(
                lambda bucket_name: f"s3://{bucket_name}/output/"
            ),
        ),
        enforce_workgroup_configuration=True,
    ),
)

warehouse_buckets = []
data_landing_zone_bucket = OLBucket(
    "ol_data_lake_landing_zone_bucket",
    config=S3BucketConfig(
        bucket_name=f"ol-data-lake-landing-zone-{stack_info.env_suffix}",
        ownership_controls="BucketOwnerPreferred",
        server_side_encryption_enabled=True,
        sse_algorithm="aws:kms",
        bucket_key_enabled=True,
        tags=aws_config.tags,
        # Archive/deep-archive tiers disabled: Airbyte's source-s3 connector
        # full-scans and re-opens every historical object in this bucket on
        # every sync, and archived objects raise InvalidObjectState until
        # explicitly restored. Revisit once sources here move to incremental
        # (dlt) extraction that doesn't re-read old files.
        intelligent_tiering_archive_access_days=None,
        intelligent_tiering_deep_archive_access_days=None,
    ),
    opts=ResourceOptions(
        aliases=[
            Alias(
                name="ol_data_lake_landing_zone_bucket",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="ol_data_lake_landing_zone_bucket_ownership_controls",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name="encrypt_ol_data_lake_landing_zone_bucket",
                parent=ROOT_STACK_RESOURCE,
            ),
        ]
    ),
)
warehouse_buckets.append(data_landing_zone_bucket)
warehouse_dbs = []
noncurrent_days_overrides: dict[str, int] = (
    data_warehouse_config.get_object("noncurrent_version_expiration_days") or {}
)
if unknown_stages := set(noncurrent_days_overrides) - set(DATA_LAKE_STAGES):
    msg = f"noncurrent_version_expiration_days names unknown stages: {unknown_stages}"
    raise ValueError(msg)
for data_stage in DATA_LAKE_STAGES:
    lake_storage_bucket = OLBucket(
        f"ol_data_lake_s3_bucket_{data_stage}",
        config=S3BucketConfig(
            bucket_name=f"ol-data-lake-{data_stage}-{stack_info.env_suffix}",
            versioning_enabled=True,
            # These buckets are versioned and are written by systems that
            # delete constantly -- dbt-trino drops the previous generation of
            # every model on each full rebuild -- so without this every deleted
            # object was billed forever. Audited 2026-08-31: 802 TB across the
            # staging, mart and dimensional production buckets against 20.9 TB
            # of current-version bytes; 95.5-99.9% was noncurrent versions and
            # delete markers.
            #
            # Safe for Iceberg by construction: Iceberg never mutates an object,
            # so a file any retained snapshot references has never been deleted
            # and is the current version. A noncurrent version exists only
            # because the key was already deleted or overwritten.
            #
            # The window is the undelete window, not a reclaim horizon. Raw
            # and history keep 90 days because nothing can rebuild them. Every
            # other stage is dbt output that a rebuild from raw reproduces, and
            # its full-rebuild churn keeps refilling the window: at 90 days
            # mart and dimensional production held 33.6 and 30.3 TB of Standard
            # storage against ~0.4 TB current each (2026-09-20).
            #
            # A stack can lengthen a stage's window with
            # data_warehouse:noncurrent_version_expiration_days, e.g. to hold
            # versions as incident evidence.
            noncurrent_version_expiration_days=noncurrent_days_overrides.get(
                data_stage,
                90 if data_stage in UNREBUILDABLE_DATA_LAKE_STAGES else 30,
            ),
            server_side_encryption_enabled=True,
            kms_key_id=s3_kms_key["arn"],
            bucket_key_enabled=True,
            tags=aws_config.merged_tags({"OU": "data"}),
            # Archive/deep-archive tiers disabled: StarRocks queries every
            # stage's Iceberg/Glue catalog directly (data_lake_query_engine
            # IAM policy grants it uniform read access across all stages),
            # and archived objects raise InvalidObjectState until explicitly
            # restored. There's no stage here that's exempt from ad-hoc BI
            # queries, so none can safely age into an archive tier.
            intelligent_tiering_archive_access_days=None,
            intelligent_tiering_deep_archive_access_days=None,
        ),
        opts=ResourceOptions(
            aliases=[
                Alias(
                    name=f"ol_data_lake_s3_bucket_{data_stage}",
                    parent=ROOT_STACK_RESOURCE,
                ),
                Alias(
                    name=f"ol_data_lake_s3_bucket_{data_stage}_block_public_access",
                    parent=ROOT_STACK_RESOURCE,
                ),
            ]
        ),
    )
    warehouse_buckets.append(lake_storage_bucket)
    warehouse_db = glue.CatalogDatabase(
        f"ol_warehouse_database_{data_stage}",
        name=f"ol_warehouse_{stack_info.env_suffix}_{data_stage}",
        description=(
            f"Data mart for data in {data_stage} format in the"
            f" {stack_info.env_suffix} environment."
        ),
        location_uri=lake_storage_bucket.bucket_v2.bucket.apply(
            lambda bucket: f"s3://{bucket}/"
        ),
    )
    warehouse_dbs.append(warehouse_db)

export(
    "data_warehouse",
    {
        "source_buckets": [bucket.bucket_v2.bucket for bucket in warehouse_buckets],
        "results_bucket": results_bucket.bucket_v2.bucket,
        "databases": [database.name for database in warehouse_dbs],
        "workgroup": athena_warehouse_workgroup.name,
    },
)

parliament_config: dict[str, Any] = {
    "RESOURCE_EFFECTIVELY_STAR": {"ignore_locations": []},
    "RESOURCE_MISMATCH": {"ignore_locations": []},
}

query_engine_permissions: list[dict[str, str | list[str]]] = [
    {
        "Effect": "Allow",
        "Action": [
            "glue:TagResource",
            "glue:UnTagResource",
            "s3:ListAllMyBuckets",
        ],
        "Resource": ["*"],
    },
    {
        "Effect": "Allow",
        "Action": ["bedrock:InvokeModel"],
        "Resource": [
            "arn:*:bedrock:*:*:foundation-model/*",
            "arn:*:bedrock:*:*:provisioned-model/*",
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "glue:BatchCreatePartition",
            "glue:BatchDeletePartition",
            "glue:BatchDeleteTable",
            "glue:BatchGetPartition",
            "glue:BatchUpdatePartition",
            "glue:CreateDatabase",
            "glue:CreatePartition",
            "glue:CreateTable",
            "glue:DeleteColumnStatisticsForPartition",
            "glue:DeleteColumnStatisticsForTable",
            "glue:DeleteDatabase",
            "glue:DeletePartition",
            "glue:DeleteTable",
            "glue:GetColumnStatisticsForPartition",
            "glue:GetColumnStatisticsForTable",
            "glue:GetDatabase",
            "glue:GetDatabases",
            "glue:GetPartition",
            "glue:GetPartitions",
            "glue:GetTable",
            "glue:GetTables",
            "glue:UpdateColumnStatisticsForPartition",
            "glue:UpdateColumnStatisticsForTable",
            "glue:UpdateDatabase",
            "glue:UpdatePartition",
            "glue:UpdateTable",
        ],
        "Resource": [
            "arn:aws:glue:*:*:database/information_schema",
            *data_lake_glue_resources(
                stack_info.env_suffix,
                resource_types=("database", "table", "userDefinedFunction"),
            ),
        ],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:AbortMultipartUpload",
            "s3:DeleteObject",
            "s3:GetBucketPolicy",
            "s3:GetObject",
            "s3:GetObjectAttributes",
            "s3:GetObjectVersion",
            "s3:ListBucket",
            "s3:ListBucketMultipartUploads",
            "s3:ListBucketVersions",
            "s3:PutObject",
        ],
        "Resource": data_lake_bucket_arns(stack_info.env_suffix),
    },
]

# The cross-environment Deny deliberately does not belong in this document.
# applications/starrocks attaches more than one environment's copy of this
# policy to a StarRocks IRSA role (production holds QA's, for the QA mirror).
# A Deny embedded here travels onto those foreign principals: the QA copy landed
# its "deny production" statement on the production role, where an explicit Deny
# beat the Allow from the production copy attached alongside it, and production
# StarRocks lost the production Glue catalog. The Deny constrains a principal,
# not a grant, so it ships as its own policy below.
query_engine_iam_permissions = {
    "Version": "2012-10-17",
    "Statement": query_engine_permissions,
}

# Create instance profile for granting access to S3 buckets
query_engine_iam_policy = iam.Policy(
    f"data-lake-query-engine-policy-{stack_info.env_suffix}",
    name=f"data-lake-query-engine-policy-{stack_info.env_suffix}",
    path=f"/ol-data/etl-policy-{stack_info.env_suffix}/",
    policy=lint_iam_policy(
        query_engine_iam_permissions,
        stringify=True,
        parliament_config=parliament_config,
    ),
    description="Policy for granting access to Glue and S3 to data lake query engine",
)

export("data_lake_query_engine_iam_policy_arn", query_engine_iam_policy.arn)

# For an engine that registers this lake read-only without owning it (a "read"
# entry in query_engine_lake_access; none at present). It can plan and scan
# Iceberg tables here but cannot create, alter or drop them, or write their files.
query_engine_read_only_iam_permissions = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "glue:BatchGetPartition",
                "glue:GetColumnStatisticsForPartition",
                "glue:GetColumnStatisticsForTable",
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetPartition",
                "glue:GetPartitions",
                "glue:GetTable",
                "glue:GetTables",
            ],
            "Resource": [
                "arn:aws:glue:*:*:database/information_schema",
                *data_lake_glue_resources(stack_info.env_suffix),
            ],
        },
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject",
                "s3:GetObjectAttributes",
                "s3:GetObjectVersion",
                "s3:ListBucket",
            ],
            "Resource": data_lake_bucket_arns(stack_info.env_suffix),
        },
    ],
}

query_engine_read_only_iam_policy = iam.Policy(
    f"data-lake-query-engine-read-only-policy-{stack_info.env_suffix}",
    name=f"data-lake-query-engine-read-only-policy-{stack_info.env_suffix}",
    path=f"/ol-data/etl-policy-{stack_info.env_suffix}/",
    policy=json.dumps(
        lint_iam_policy(
            query_engine_read_only_iam_permissions,
            parliament_config=parliament_config,
        )
    ),
    description=(
        "Read-only Glue and S3 access to this data lake for a query engine in "
        "another environment"
    ),
)

export(
    "data_lake_query_engine_read_only_iam_policy_arn",
    query_engine_read_only_iam_policy.arn,
)

# A standalone managed policy rather than an inline RolePolicy on each principal.
# The Concourse deploy role is granted iam:CreatePolicy, iam:CreatePolicyVersion
# and iam:AttachRolePolicy but NOT iam:PutRolePolicy, so an inline policy cannot
# be applied from CI at all -- it fails with AccessDenied while the surrounding
# managed-policy update succeeds, which strands the environment with the Allow
# published and the Deny missing. Keep this as a managed policy attached to the
# specific roles that need it; see cross_environment_glue_denial.
#
# Empty in production, which is the environment being protected, so no policy is
# created there and consumers must gate on the same helper before referencing
# the export.
cross_environment_glue_denial_statements = cross_environment_glue_denial(
    stack_info.env_suffix
)
if cross_environment_glue_denial_statements:
    cross_environment_glue_denial_policy = iam.Policy(
        f"data-lake-cross-environment-glue-denial-policy-{stack_info.env_suffix}",
        name=f"data-lake-cross-environment-glue-denial-policy-{stack_info.env_suffix}",
        path=f"/ol-data/etl-policy-{stack_info.env_suffix}/",
        policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": cross_environment_glue_denial_statements,
            }
        ),
        description=(
            "Denies this environment's data lake identities any Glue action on a "
            "protected environment's catalog"
        ),
    )
    export(
        "data_lake_cross_environment_glue_denial_policy_arn",
        cross_environment_glue_denial_policy.arn,
    )

# The external query engine (Starburst Galaxy) cross-account trust role is only
# configured for environments that actually connect an external query engine to
# this data lake. CI has no such connection, so its aws-account-id/aws-external-id
# config is intentionally absent and this role is skipped there.
query_engine_aws_account_id = data_lake_query_engine_config.get("aws-account-id")
query_engine_aws_external_id = data_lake_query_engine_config.get("aws-external-id")

_has_account_id = bool(query_engine_aws_account_id)
_has_external_id = bool(query_engine_aws_external_id)
if _has_account_id != _has_external_id:
    msg = (
        "data-lake-query-engine:aws-account-id and aws-external-id must both be set "
        "or both be absent -- partial configuration would silently skip creating "
        f"the cross-account trust role. Got account_id={_has_account_id}, "
        f"external_id={_has_external_id}."
    )
    raise ValueError(msg)

if query_engine_aws_account_id and query_engine_aws_external_id:
    query_engine_role = iam.Role(
        "data-lake-query-engine-role",
        assume_role_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": {
                    "Effect": "Allow",
                    "Action": "sts:AssumeRole",
                    "Principal": {
                        "AWS": f"arn:aws:iam::{query_engine_aws_account_id}:root"
                    },
                    "Condition": {
                        "StringEquals": {"sts:ExternalId": query_engine_aws_external_id}
                    },
                },
            }
        ),
        name=f"data-lake-query-engine-role-{stack_info.env_suffix}",
        path="/ol-data/etl-role/",
        tags=aws_config.tags,
    )

    iam.RolePolicyAttachment(
        f"data-lake-query-engine-role-policy-{stack_info.env_suffix}",
        policy_arn=query_engine_iam_policy.arn,
        role=query_engine_role.name,
    )

    # Carried on the role rather than in the policy above, for the reason given
    # where that policy is built. Empty in production.
    if cross_environment_glue_denial_statements:
        iam.RolePolicyAttachment(
            f"data-lake-query-engine-role-glue-denial-{stack_info.env_suffix}",
            policy_arn=cross_environment_glue_denial_policy.arn,
            role=query_engine_role.name,
        )

    export("sql_engine_role_arn", query_engine_role.arn)
