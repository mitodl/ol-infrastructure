from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION

# AWS Permissions Document
# The ol-data-contracts-sync, ol-data-metrics-sync, ol-data-articles-sync and
# ol-data-pii-sync pipelines (ol_concourse/pipelines/applications/
# ol_data_contracts_sync.py, ol_data_metrics_sync.py, ol_data_articles_sync.py
# and ol_data_pii_sync.py) resolve ol-data-platform's dbt-bound data contracts,
# metrics, articles and PII tags with the production manifest Dagster uploads
# nightly for OpenMetadata. The PII sync also reads the manifest's catalog, and
# the StarRocks build's manifest to tag the b2b views that build makes.
# Listed only on the Production workers an infrastructure-team build can land
# on (infra and generic), since those pipelines are only set on the Production
# Concourse.
policy_definition = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": [
                "arn:aws:s3:::dagster-data-production/openmetadata/dbt-artifacts/manifest.json",
                "arn:aws:s3:::dagster-data-production/openmetadata/dbt-artifacts/catalog.json",
                "arn:aws:s3:::dagster-data-production/openmetadata/dbt-artifacts/starrocks/manifest.json",
            ],
        },
    ],
}
