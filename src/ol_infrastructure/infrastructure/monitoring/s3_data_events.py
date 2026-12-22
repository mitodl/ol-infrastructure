"""Record object-level reads and writes on the buckets that hold learner data.

Neither account trail records S3 data events, and these buckets have no server
access logs, so nothing says which objects were read or written, or by whom.
This trail records only data events (the management events are already in two
other trails) and writes them to a bucket whose versions cannot be deleted or
overwritten until their retention ends, by anyone, root included.
"""

import json

from pulumi import ResourceOptions
from pulumi_aws import cloudtrail, s3

from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.lib.ol_types import AWSBase

TRAIL_NAME = "ol-s3-data-events"
ARCHIVE_BUCKET_NAME = "ol-audit-s3-data-events"


def archive_bucket_policy(bucket_name: str, trail_arn: str, account_id: str) -> str:
    """Let only this trail write to the archive, and refuse plain HTTP.

    :param bucket_name: The archive bucket's name.
    :param trail_arn: The ARN of the trail that writes to it.
    :param account_id: The account the trail belongs to.
    :returns: The bucket policy as JSON.
    :rtype: str
    """
    bucket_arn = f"arn:aws:s3:::{bucket_name}"
    from_trail = {"StringEquals": {"aws:SourceArn": trail_arn}}
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "CloudTrailAclCheck",
                    "Effect": "Allow",
                    "Principal": {"Service": "cloudtrail.amazonaws.com"},
                    "Action": "s3:GetBucketAcl",
                    "Resource": bucket_arn,
                    "Condition": from_trail,
                },
                {
                    "Sid": "CloudTrailWrite",
                    "Effect": "Allow",
                    "Principal": {"Service": "cloudtrail.amazonaws.com"},
                    "Action": "s3:PutObject",
                    "Resource": f"{bucket_arn}/AWSLogs/{account_id}/*",
                    "Condition": from_trail,
                },
                {
                    "Sid": "DenyInsecureTransport",
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:*",
                    "Resource": [bucket_arn, f"{bucket_arn}/*"],
                    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                },
            ],
        }
    )


def create_s3_data_events_trail(
    bucket_names: list[str],
    retention_days: int,
    region: str,
    account_id: str,
    aws_config: AWSBase,
) -> cloudtrail.Trail:
    """Record every GetObject, PutObject and other object call on the buckets.

    :param bucket_names: Buckets whose object-level calls are recorded.
    :param retention_days: How long each log file stays locked, and then kept.
    :param region: The trail's region; it records buckets in this region only.
    :param account_id: The AWS account id.
    :param aws_config: Tags for the archive bucket and trail.
    :returns: The trail.
    :rtype: cloudtrail.Trail
    """
    trail_arn = f"arn:aws:cloudtrail:{region}:{account_id}:trail/{TRAIL_NAME}"
    archive = OLBucket(
        ARCHIVE_BUCKET_NAME,
        S3BucketConfig(
            bucket_name=ARCHIVE_BUCKET_NAME,
            versioning_enabled=True,
            object_lock_mode="COMPLIANCE",
            object_lock_retention_days=retention_days,
            server_side_encryption_enabled=True,
            sse_algorithm="AES256",
            # Log files are well under 128 KB, which Intelligent-Tiering never moves.
            intelligent_tiering_enabled=False,
            lifecycle_rules=[
                s3.BucketLifecycleConfigurationRuleArgs(
                    id="expire-after-retention",
                    status="Enabled",
                    filter=s3.BucketLifecycleConfigurationRuleFilterArgs(prefix=""),
                    expiration=s3.BucketLifecycleConfigurationRuleExpirationArgs(
                        days=retention_days + 1
                    ),
                )
            ],
            # Expiring a current version only adds a delete marker, which makes
            # the locked log file noncurrent. This deletes it the day after, by
            # which time its retention has ended.
            noncurrent_version_expiration_days=1,
            # The Concourse worker's permissions boundary denies changing this
            # policy (applications/concourse), so an admin applies any edit.
            bucket_policy_document=archive_bucket_policy(
                ARCHIVE_BUCKET_NAME, trail_arn, account_id
            ),
            tags=aws_config.tags,
        ),
    )
    # The same boundary denies UpdateTrail, so an admin also applies any edit to
    # the trail's own settings. Event selectors and tags aren't covered.
    return cloudtrail.Trail(
        "s3-data-events-trail",
        name=TRAIL_NAME,
        s3_bucket_name=archive.bucket_v2.bucket,
        include_global_service_events=False,
        is_multi_region_trail=False,
        enable_log_file_validation=True,
        advanced_event_selectors=[
            cloudtrail.TrailAdvancedEventSelectorArgs(
                name="Object reads and writes on learner-data buckets",
                field_selectors=[
                    cloudtrail.TrailAdvancedEventSelectorFieldSelectorArgs(
                        field="eventCategory", equals=["Data"]
                    ),
                    cloudtrail.TrailAdvancedEventSelectorFieldSelectorArgs(
                        field="resources.type", equals=["AWS::S3::Object"]
                    ),
                    cloudtrail.TrailAdvancedEventSelectorFieldSelectorArgs(
                        field="resources.ARN",
                        starts_withs=[
                            f"arn:aws:s3:::{name}/" for name in sorted(bucket_names)
                        ],
                    ),
                ],
            )
        ],
        tags=aws_config.merged_tags({"Name": TRAIL_NAME}),
        opts=ResourceOptions(depends_on=[archive]),
    )
