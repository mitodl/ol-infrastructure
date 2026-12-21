"""Monitoring infrastructure resources including SNS topics and S3 buckets."""

import json

from pulumi import (
    ROOT_STACK_RESOURCE,
    Alias,
    Config,
    Output,
    ResourceOptions,
    export,
)
from pulumi_aws import (
    cloudwatch,
    get_caller_identity,
    get_region,
    get_regions,
    iam,
    sns,
)

from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION, lint_iam_policy
from ol_infrastructure.lib.ol_types import AWSBase
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)

stack_info = parse_stack()

kms_stack = make_stack_reference(projects.KMS, "Production")
kms_s3_key = kms_stack.require_output("kms_s3_data_analytics_key")

monitoring_config = Config("monitoring")

aws_config = AWSBase(tags={"OU": "operations", "Environment": "operations-production"})

### SNS resources for severity-based alert notifications
#
# Phase 6 of https://github.com/mitodl/ol-infrastructure/issues/4828: the
# legacy OpsGenie_* topics (and the opsgenie_sns_topics export that pointed
# at them) have been removed. See the merged history of this file for the
# transition period -- new topics were added alongside the old ones, all
# 16+ downstream app stacks were confirmed (via a live AWS CloudWatch check
# on AlarmActions, not just a code grep) to have redeployed onto the new
# notification_sns_topics export before this cleanup went in, so removing
# the legacy topics here does not break anything.
#
# Named after the severity tier, not the destination service, so the next
# notification-service change doesn't leave another stale vendor name behind.
critical_notifications_sns_topic = sns.Topic(
    "monitoring-critical-notifications-sns-topic",
    name="Critical_Notifications",
    tags=aws_config.merged_tags({"Name": "Critical Notifications"}),
)
warning_notifications_sns_topic = sns.Topic(
    "monitoring-warning-notifications-sns-topic",
    name="Warning_Notifications",
    tags=aws_config.merged_tags({"Name": "Warning Notifications"}),
)

critical_notifications_webhook_subscription = sns.TopicSubscription(
    "monitoring-critical-notifications-sns-topic-webhook-subscription",
    endpoint=monitoring_config.require_secret("rootly_critical_webhook_url"),
    protocol="https",
    topic=critical_notifications_sns_topic.arn,
)

warning_notifications_webhook_subscription = sns.TopicSubscription(
    "monitoring-warning-notifications-sns-topic-webhook-subscription",
    endpoint=monitoring_config.require_secret("rootly_warning_webhook_url"),
    protocol="https",
    topic=warning_notifications_sns_topic.arn,
)

export(
    "notification_sns_topics",
    {
        "critical_sns_topic_arn": critical_notifications_sns_topic.arn,
        "warning_sns_topic_arn": warning_notifications_sns_topic.arn,
    },
)

### GuardDuty findings to the notification topics
#
# Every enabled region runs its own GuardDuty detector and publishes findings
# only to that region's default event bus, so each other region forwards its
# findings to the home region's bus and the routing rules live in one place.
#
# Rootly ingests these topics through its CloudWatch alarm sources, which read
# the SNS message as an alarm. The input transformer shapes each finding into
# an alarm so the existing routes, urgency rules and escalation policies apply.
home_region = get_region().region
aws_account_id = get_caller_identity().account_id
home_event_bus_arn = f"arn:aws:events:{home_region}:{aws_account_id}:event-bus/default"
guardduty_finding_pattern = {
    "source": ["aws.guardduty"],
    "detail-type": ["GuardDuty Finding"],
}
# Page on high severity, and on finding types that mean someone is actively
# using our credentials or attacking us even when GuardDuty rates them below
# high (Kali Linux API calls are severity 5).
guardduty_page_type_prefixes = [
    "PenTest:",
    "AttackSequence:",
    "UnauthorizedAccess:IAMUser/InstanceCredentialExfiltration",
]
GUARDDUTY_HIGH_SEVERITY = 7
GUARDDUTY_MEDIUM_SEVERITY = 4

guardduty_forwarding_role = iam.Role(
    "monitoring-guardduty-finding-forwarding-role",
    name="guardduty-finding-forwarding",
    path="/ol-infrastructure/monitoring/",
    assume_role_policy=json.dumps(
        {
            "Version": IAM_POLICY_VERSION,
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "events.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                    "Condition": {
                        "StringEquals": {"aws:SourceAccount": aws_account_id}
                    },
                }
            ],
        }
    ),
    tags=aws_config.tags,
)
# A managed policy rather than an inline one: the Concourse worker that deploys
# this stack may create and attach policies but has no iam:PutRolePolicy.
guardduty_forwarding_policy = iam.Policy(
    "monitoring-guardduty-finding-forwarding-policy",
    name="guardduty-finding-forwarding",
    path="/ol-infrastructure/monitoring/",
    policy=lint_iam_policy(
        {
            "Version": IAM_POLICY_VERSION,
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "events:PutEvents",
                    "Resource": home_event_bus_arn,
                }
            ],
        },
        stringify=True,
    ),
    tags=aws_config.tags,
)
iam.RolePolicyAttachment(
    "monitoring-guardduty-finding-forwarding-policy-attachment",
    role=guardduty_forwarding_role.name,
    policy_arn=guardduty_forwarding_policy.arn,
)

for region in get_regions().names:
    if region == home_region:
        continue
    forwarding_rule = cloudwatch.EventRule(
        f"monitoring-guardduty-findings-forward-{region}",
        region=region,
        name="guardduty-findings-forward",
        description=f"Forward GuardDuty findings to the {home_region} event bus",
        event_pattern=json.dumps(guardduty_finding_pattern),
        tags=aws_config.tags,
    )
    cloudwatch.EventTarget(
        f"monitoring-guardduty-findings-forward-{region}-target",
        region=region,
        rule=forwarding_rule.name,
        target_id="home-region-event-bus",
        arn=home_event_bus_arn,
        role_arn=guardduty_forwarding_role.arn,
    )

guardduty_finding_input_paths = {
    "account": "$.account",
    "arn": "$.detail.arn",
    "id": "$.detail.id",
    "region": "$.region",
    "severity": "$.detail.severity",
    "time": "$.time",
    "title": "$.detail.title",
    "type": "$.detail.type",
}
guardduty_finding_as_alarm = json.dumps(
    {
        # The Rootly CloudWatch sources key alerts on the alarm name, so it
        # carries the finding id: one alert per finding, not one per type.
        "AlarmName": "GuardDuty <type> <id>",
        "AlarmArn": "<arn>",
        "AlarmDescription": "<title>",
        "AWSAccountId": "<account>",
        "NewStateValue": "ALARM",
        "NewStateReason": (
            "Severity <severity> GuardDuty finding in <region>: <title> "
            "https://<region>.console.aws.amazon.com/guardduty/home"
            "?region=<region>#/findings?fId=<id>"
        ),
        "StateChangeTime": "<time>",
        "Region": "<region>",
        "OldStateValue": "OK",
        "Trigger": {"MetricName": "GuardDuty <type>", "Namespace": "AWS/GuardDuty"},
    }
)

guardduty_page_rule = cloudwatch.EventRule(
    "monitoring-guardduty-findings-page",
    name="guardduty-findings-page",
    description="Page on-call for high-severity and attack GuardDuty findings",
    event_pattern=json.dumps(
        {
            **guardduty_finding_pattern,
            "detail": {
                "$or": [
                    {"severity": [{"numeric": [">=", GUARDDUTY_HIGH_SEVERITY]}]},
                    {
                        "type": [
                            {"prefix": prefix}
                            for prefix in guardduty_page_type_prefixes
                        ]
                    },
                ]
            },
        }
    ),
    tags=aws_config.tags,
)
guardduty_warning_rule = cloudwatch.EventRule(
    "monitoring-guardduty-findings-warning",
    name="guardduty-findings-warning",
    description="Notify on medium-severity GuardDuty findings that don't page",
    event_pattern=json.dumps(
        {
            **guardduty_finding_pattern,
            "detail": {
                "severity": [
                    {
                        "numeric": [
                            ">=",
                            GUARDDUTY_MEDIUM_SEVERITY,
                            "<",
                            GUARDDUTY_HIGH_SEVERITY,
                        ]
                    }
                ],
                "type": [{"anything-but": {"prefix": guardduty_page_type_prefixes}}],
            },
        }
    ),
    tags=aws_config.tags,
)

for tier, rule, topic in (
    ("critical", guardduty_page_rule, critical_notifications_sns_topic),
    ("warning", guardduty_warning_rule, warning_notifications_sns_topic),
):
    # Replaces the topic's default policy, so it restates the account-owner
    # statement SNS creates by default before granting EventBridge publish.
    sns.TopicPolicy(
        f"monitoring-{tier}-notifications-sns-topic-policy",
        arn=topic.arn,
        policy=Output.json_dumps(
            {
                "Version": "2008-10-17",
                "Statement": [
                    {
                        "Sid": "AccountOwnerAccess",
                        "Effect": "Allow",
                        "Principal": {"AWS": "*"},
                        "Action": [
                            "SNS:GetTopicAttributes",
                            "SNS:SetTopicAttributes",
                            "SNS:AddPermission",
                            "SNS:RemovePermission",
                            "SNS:DeleteTopic",
                            "SNS:Subscribe",
                            "SNS:ListSubscriptionsByTopic",
                            "SNS:Publish",
                        ],
                        "Resource": topic.arn,
                        "Condition": {
                            "StringEquals": {"AWS:SourceOwner": aws_account_id}
                        },
                    },
                    {
                        "Sid": "GuardDutyFindingRulePublish",
                        "Effect": "Allow",
                        "Principal": {"Service": "events.amazonaws.com"},
                        "Action": "sns:Publish",
                        "Resource": topic.arn,
                        "Condition": {"ArnEquals": {"aws:SourceArn": rule.arn}},
                    },
                ],
            }
        ),
    )
    cloudwatch.EventTarget(
        f"monitoring-guardduty-findings-{tier}-target",
        rule=rule.name,
        target_id=f"{tier}-notifications-topic",
        arn=topic.arn,
        input_transformer=cloudwatch.EventTargetInputTransformerArgs(
            input_paths=guardduty_finding_input_paths,
            input_template=guardduty_finding_as_alarm,
        ),
    )

### Fastly Logs shippting to S3
fastly_logging_bucket_name = monitoring_config.get("fastly_logging_bucket_name")

fastly_logging_bucket_config = S3BucketConfig(
    bucket_name=fastly_logging_bucket_name,
    versioning_enabled=False,
    ownership_controls="BucketOwnerEnforced",
    server_side_encryption_enabled=True,
    kms_key_id=kms_s3_key["id"],
    bucket_key_enabled=True,
    tags=aws_config.merged_tags(
        {"OU": "operations", "Name": fastly_logging_bucket_name}
    ),
)

fastly_logging_bucket = OLBucket(
    f"monitoring-{fastly_logging_bucket_name}",
    config=fastly_logging_bucket_config,
    opts=ResourceOptions(
        aliases=[
            # Old bucket resource aliases (existing)
            Alias(
                name=f"{fastly_logging_bucket_name}-production",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"monitoring-{fastly_logging_bucket_name}-production",
                parent=ROOT_STACK_RESOURCE,
            ),
            # Current bucket resource alias
            Alias(
                name=f"monitoring-{fastly_logging_bucket_name}",
                parent=ROOT_STACK_RESOURCE,
            ),
            # Public access block aliases (existing)
            Alias(
                name=f"{fastly_logging_bucket_name}-production_block_public_access",
                parent=ROOT_STACK_RESOURCE,
            ),
            Alias(
                name=f"monitoring-{fastly_logging_bucket_name}-production_block_public_access",
                parent=ROOT_STACK_RESOURCE,
            ),
            # Current public access block alias
            Alias(
                name=f"monitoring-{fastly_logging_bucket_name}_block_public_access",
                parent=ROOT_STACK_RESOURCE,
            ),
            # Encryption alias (was inline)
            Alias(
                name=f"monitoring-{fastly_logging_bucket_name}-encryption",
                parent=ROOT_STACK_RESOURCE,
            ),
        ],
        protect=True,
    ),
)

# Ref: https://docs.fastly.com/en/guides/creating-an-aws-iam-role-for-fastly-logging
fastly_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "s3:PutObject",
            ],
            "Resource": f"arn:aws:s3:::{fastly_logging_bucket_name}/*",
        }
    ],
}
fastly_logging_iam_policy_name = "ol-fastly-access-logs-policy"

fastly_logging_iam_policy = iam.Policy(
    fastly_logging_iam_policy_name,
    name=fastly_logging_iam_policy_name,
    path="/ol-infrastructure/iam/fastly/",
    policy=lint_iam_policy(fastly_policy_document, stringify=True),
)

fastly_logging_iam_role = iam.Role(
    "ol-fastly-access-logs-role",
    assume_role_policy={
        "Version": IAM_POLICY_VERSION,
        "Statement": {
            "Condition": {
                "StringEquals": {
                    "sts:ExternalId": monitoring_config.get("fastly_customer_id")
                },
            },
            "Effect": "Allow",
            "Action": "sts:AssumeRole",
            "Principal": {"AWS": "717331877981"},
            "Sid": "S3LoggingTrustPolicy",
        },
    },
)

iam.RolePolicyAttachment(
    "ol-fastly-access-logs-role-permissions",
    policy_arn=fastly_logging_iam_policy.arn,
    role=fastly_logging_iam_role.name,
)

export(
    "fastly_access_logging_bucket",
    {
        "bucket_name": fastly_logging_bucket_name,
        "bucket_arn": fastly_logging_bucket.bucket_v2.arn,
    },
)
export(
    "fastly_access_logging_iam_role",
    {
        "role_name": fastly_logging_iam_role.name,
        "role_arn": fastly_logging_iam_role.arn,
    },
)
