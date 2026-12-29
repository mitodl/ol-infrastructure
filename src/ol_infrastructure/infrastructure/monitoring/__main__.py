"""Monitoring infrastructure resources including SNS topics and S3 buckets."""

import ipaddress
import json
from typing import Any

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
from ol_infrastructure.infrastructure.monitoring.s3_data_events import (
    create_s3_data_events_trail,
)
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

# OCW Studio's weekly link checker sends a HEAD request to every external link in
# course content. Some old links now lead to domains on GuardDuty's threat lists,
# and each one pages. Findings for the destinations traced to a course link
# notify instead. Anything else these finding types report still pages, and so
# does a known destination when Runtime Monitoring sees another namespace contact
# it. The EC2 finding types don't name the pod, so they match on destination only.
# Add a destination to the values of the entry for its finding types: a second
# entry for the same types would make both page. Remove a value once its link is
# fixed (https://github.com/mitodl/ocw-studio/issues/3434), and its entry with the
# last value. With no entries left, remove the link_checker names and put the plain
# severity >= GUARDDUTY_HIGH_SEVERITY branch back in the page rule, or most
# high-severity findings stop paging.
link_checker_namespace = "ocw-studio"
link_checker_destinations: list[dict[str, Any]] = [
    {
        "ec2_type": "Backdoor:EC2/C&CActivity.B",
        "runtime_type": "Backdoor:Runtime/C&CActivity.B",
        "field": (
            "networkConnectionAction",
            "remoteIpDetails",
            "ipAddressV4",
        ),
        # accrochages.drone.ws, a parked domain
        "values": ["185.53.179.149"],
    },
    {
        "ec2_type": "Trojan:EC2/DriveBySourceTraffic!DNS",
        "runtime_type": "Trojan:Runtime/DriveBySourceTraffic!DNS",
        "field": ("dnsRequestAction", "domain"),
        # looked up right after a check of a link to omnilogos.com
        "values": ["xoilaczhz.co"],
    },
]


def event_pattern_json(pattern: dict[str, Any]) -> str:
    """Serialize an event pattern, refusing one PutRule would reject.

    ``aws events test-event-pattern`` accepts patterns past PutRule's length
    limit, so only a deploy would otherwise find out.

    :param pattern: The event pattern.
    :returns: The compact JSON pattern.
    :rtype: str
    """
    max_event_pattern_length = 2048
    serialized = json.dumps(pattern, separators=(",", ":"))
    if len(serialized) > max_event_pattern_length:
        msg = (
            f"Event pattern is {len(serialized)} characters, over EventBridge's"
            f" {max_event_pattern_length}"
        )
        raise ValueError(msg)
    return serialized


def finding_action(field: tuple[str, ...], match: list[Any]) -> dict[str, Any]:
    """Match one field of a GuardDuty finding's action.

    :param field: The path to the field below ``detail.service.action``.
    :param match: The EventBridge match for the field.
    :returns: A ``detail`` pattern.
    :rtype: dict[str, Any]
    """
    pattern: Any = match
    for key in reversed(("service", "action", *field)):
        pattern = {key: pattern}
    return pattern


def finding_namespace(match: list[Any]) -> dict[str, Any]:
    """Match the Kubernetes namespace of a GuardDuty runtime finding.

    :param match: The EventBridge match for the namespace.
    :returns: A ``detail`` pattern.
    :rtype: dict[str, Any]
    """
    return {
        "resource": {
            "kubernetesDetails": {"kubernetesWorkloadDetails": {"namespace": match}}
        }
    }


link_checker_finding_types = [
    finding_type
    for destination in link_checker_destinations
    for finding_type in (destination["ec2_type"], destination["runtime_type"])
]
if (
    not link_checker_finding_types
    or len(set(link_checker_finding_types)) != len(link_checker_finding_types)
    or not all(destination["values"] for destination in link_checker_destinations)
):
    msg = "link_checker_destinations needs one entry per finding type, with values"
    raise ValueError(msg)
# A finding without the field that would identify it pages.
high_severity_except_link_checker = [
    {"type": [{"anything-but": link_checker_finding_types}]},
    {
        "type": [
            destination["runtime_type"] for destination in link_checker_destinations
        ],
        **finding_namespace(
            [{"exists": False}, {"anything-but": link_checker_namespace}]
        ),
    },
    *(
        {
            "type": [destination["ec2_type"], destination["runtime_type"]],
            **finding_action(
                destination["field"],
                [{"exists": False}, {"anything-but": destination["values"]}],
            ),
        }
        for destination in link_checker_destinations
    ),
]
link_checker_findings = [
    pattern
    for destination in link_checker_destinations
    for pattern in (
        {
            "type": [destination["ec2_type"]],
            **finding_action(destination["field"], destination["values"]),
        },
        {
            "type": [destination["runtime_type"]],
            **finding_namespace([link_checker_namespace]),
            **finding_action(destination["field"], destination["values"]),
        },
    )
]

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
        # The Rootly CloudWatch sources key alerts on the alarm ARN, which is
        # the finding's ARN here: one alert per finding, not one per type.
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
    event_pattern=event_pattern_json(
        {
            **guardduty_finding_pattern,
            "detail": {
                "$or": [
                    *(
                        {
                            "severity": [{"numeric": [">=", GUARDDUTY_HIGH_SEVERITY]}],
                            **pattern,
                        }
                        for pattern in high_severity_except_link_checker
                    ),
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
    description="Notify on GuardDuty findings that need a look but don't page",
    event_pattern=event_pattern_json(
        {
            **guardduty_finding_pattern,
            "detail": {
                "$or": [
                    {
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
                        "type": [
                            {"anything-but": {"prefix": guardduty_page_type_prefixes}}
                        ],
                    },
                    *link_checker_findings,
                ]
            },
        }
    ),
    tags=aws_config.tags,
)


### Workload and node role credentials used from outside our VPCs
#
# Pods and nodes reach AWS through their VPC's NAT gateways, or through a VPC
# endpoint (a private source address). An AWS service acting for a role shows
# the service's hostname. A session of an EKS workload (IRSA) or node role from
# any other address means its credentials have left the cluster, whether the
# call succeeds or not. IAM changes by those roles alert from any address,
# since none of them manage IAM.
#
# Most of a credential thief's calls are reads, which CloudTrail delivers to
# EventBridge only for rules in the ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS
# state.
def vpc_ipv6_source_wildcard(cidr: str) -> str:
    """Match the source addresses of a VPC's /56 IPv6 block as CloudTrail writes them.

    CloudTrail writes addresses in compressed form, so the fourth group of an
    address in ``2600:1f18:6023:c300::/56`` reads ``c3xx``. The wildcard keeps
    the block's high byte of that group and lets the low byte vary. It also
    matches ``c3``-prefixed groups of other lengths, which lie in neighbouring
    blocks of the same /48; a high byte below 0x10 would widen that to whole
    ranges of blocks, so it is refused.

    :param cidr: The VPC's IPv6 CIDR block.
    :returns: An EventBridge wildcard pattern for addresses in the block.
    :rtype: str
    """
    vpc_ipv6_prefix_length = 56
    min_two_digit_byte = 0x10
    network = ipaddress.IPv6Network(cidr)
    groups = network.network_address.exploded.split(":")
    high_byte = int(groups[3], 16) >> 8
    if network.prefixlen != vpc_ipv6_prefix_length or high_byte < min_two_digit_byte:
        msg = f"Can't express {cidr} as a source address wildcard"
        raise ValueError(msg)
    prefix = [format(int(group, 16), "x") for group in groups[:3]]
    return ":".join([*prefix, format(high_byte, "x")]) + "*"


eks_vpc_names = (
    "applications_vpc",
    "data_vpc",
    "operations_vpc",
    "residential_mitx_vpc",
)
eks_vpcs = [
    network_stack.require_output(vpc_name)
    for network_stack in (
        make_stack_reference(projects.NETWORKING, env)
        for env in ("CI", "QA", "Production")
    )
    for vpc_name in eks_vpc_names
]
in_vpc_or_aws_sources = Output.all(*eks_vpcs).apply(
    lambda vpcs: [
        *sorted({ip for vpc in vpcs for ip in vpc["k8s_nat_gateway_public_ips"]}),
        *sorted({vpc_ipv6_source_wildcard(vpc["cidr_v6"]) for vpc in vpcs}),
        "*.amazonaws.com",
        "AWS Internal",
    ]
)
cloudtrail_api_call = {"detail-type": ["AWS API Call via CloudTrail"]}
eks_oidc_provider_prefix = (
    f"arn:aws:iam::{aws_account_id}:oidc-provider/oidc.eks.{home_region}."
)
workload_role_session = {
    "userIdentity": {
        "type": ["AssumedRole"],
        "sessionContext": {
            "webIdFederationData": {
                "federatedProvider": [{"prefix": eks_oidc_provider_prefix}]
            }
        },
    }
}
# Node role names come from infrastructure/aws/eks: a name_prefix of
# "<cluster>-eks-node-role-" cut to 32 characters, so a cluster name longer
# than 23 characters would lose "-eks-node" and drop out of this match.
node_role_session = {
    "userIdentity": {
        "type": ["AssumedRole"],
        "sessionContext": {
            "sessionIssuer": {"userName": [{"wildcard": "*-eks-node*"}]}
        },
    }
}
# kubelet authenticates to the cluster API with a presigned GetCallerIdentity
# that the EKS control plane sends from its own, AWS-owned addresses. Callers
# choose their user agent, so a thief probing node credentials with only
# GetCallerIdentity under this agent goes unseen; any other call alerts.
node_role_session_except_cluster_auth = [
    {**node_role_session, "eventName": [{"anything-but": "GetCallerIdentity"}]},
    {**node_role_session, "userAgent": [{"anything-but": "Go-http-client/1.1"}]},
]
# Studio hands staff a presigned S3 URL for a finished course export. The browser
# sends the request, so CloudTrail logs the edxapp role's session at the
# browser's address. A thief could presign the same objects unseen, but they hold
# course content, not learner data. Every other call still alerts: a presigned
# read of anything else, and a read of an export signed in a header, as SDKs do.
# The network perimeter in applications/edxapp lets the role read any object in
# its storage, grades and courses buckets from anywhere. This is narrower on
# purpose.
workload_role_session_except_export_download = {
    **workload_role_session,
    "$or": [
        {
            "userIdentity": {
                "sessionContext": {
                    "sessionIssuer": {
                        "userName": [
                            {"anything-but": {"wildcard": "*-edxapp-trustrole-*"}}
                        ]
                    }
                }
            }
        },
        {"eventName": [{"anything-but": "GetObject"}]},
        {
            "additionalEventData": {
                "AuthenticationMethod": [
                    {"exists": False},
                    {"anything-but": "QueryString"},
                ]
            }
        },
        {
            "requestParameters": {
                "bucketName": [
                    {"exists": False},
                    {"anything-but": {"wildcard": "*-edxapp-courses"}},
                ]
            }
        },
        {
            "requestParameters": {
                "key": [
                    {"exists": False},
                    {"anything-but": {"prefix": "user_tasks/"}},
                ]
            }
        },
    ],
}
# A call through a VPC endpoint logs the caller's private address, which a VPC
# in another account can share. The account that owns the endpoint tells ours
# apart, and the caller can't set it.
not_through_our_endpoint = [{"exists": False}, {"anything-but": aws_account_id}]
service_account_token_exchange = {
    "eventSource": ["sts.amazonaws.com"],
    "eventName": ["AssumeRoleWithWebIdentity"],
    "userIdentity": {"identityProvider": [{"prefix": eks_oidc_provider_prefix}]},
}


def outside_vpc_pattern(*sessions: dict[str, Any]) -> Output[str]:
    """Match CloudTrail calls by any of ``sessions`` from outside our VPCs.

    :param sessions: Alternative ``detail`` patterns for the calling identity.
    :returns: The JSON event pattern.
    :rtype: Output[str]
    """
    # EventBridge rejects an $or with fewer than two branches.
    callers = {"$or": list(sessions)} if len(sessions) > 1 else sessions[0]
    return in_vpc_or_aws_sources.apply(
        lambda sources: event_pattern_json(
            {
                **cloudtrail_api_call,
                "detail": {
                    "sourceIPAddress": [{"anything-but": {"wildcard": sources}}],
                    "vpcEndpointAccountId": not_through_our_endpoint,
                    **callers,
                },
            }
        )
    )


for region in get_regions().names:
    if region == home_region:
        continue
    outside_vpc_forwarding_rule = cloudwatch.EventRule(
        f"monitoring-workload-credentials-outside-vpc-forward-{region}",
        region=region,
        name="workload-credentials-outside-vpc-forward",
        description=f"Forward outside-VPC workload role calls to {home_region}",
        event_pattern=outside_vpc_pattern(
            workload_role_session,
            *node_role_session_except_cluster_auth,
            service_account_token_exchange,
        ),
        state="ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS",
        tags=aws_config.tags,
    )
    cloudwatch.EventTarget(
        f"monitoring-workload-credentials-outside-vpc-forward-{region}-target",
        region=region,
        rule=outside_vpc_forwarding_rule.name,
        target_id="home-region-event-bus",
        arn=home_event_bus_arn,
        role_arn=guardduty_forwarding_role.arn,
    )

role_call_input_paths = {
    "access_key": "$.detail.userIdentity.accessKeyId",
    "account": "$.account",
    "event_name": "$.detail.eventName",
    "event_source": "$.detail.eventSource",
    "id": "$.detail.eventID",
    "principal": "$.detail.userIdentity.arn",
    "region": "$.detail.awsRegion",
    "source": "$.detail.sourceIPAddress",
    "time": "$.detail.eventTime",
}


def role_call_as_alarm(
    rule_name: str, alarm_name: str, alarm_key: str, description: str
) -> str:
    """Shape a CloudTrail API call as a CloudWatch alarm for Rootly.

    Rootly keys CloudWatch alerts on the alarm ARN, so the ARN carries what
    identifies one incident (e.g. the credential and the address it called
    from) and repeat calls update the same alert instead of paging again. The
    access key, not the role session name, identifies a credential: a node's
    session name is its instance ID, which stays the same across the
    credentials it is issued. The
    name stays fixed per rule: the CloudWatch sources demote alarms whose name
    contains "-qa-" or "-ci-", and a stolen QA credential is not less urgent.
    Values are substituted unescaped, so the template leaves out fields the
    caller chooses freely, such as the user agent, that could break the JSON.

    :param rule_name: The EventBridge rule's name.
    :param alarm_name: The alarm name.
    :param alarm_key: The input template that identifies one incident.
    :param description: The alarm description.
    :returns: The input template.
    :rtype: str
    """
    return json.dumps(
        {
            "AlarmName": alarm_name,
            "AlarmArn": (
                f"arn:aws:events:{home_region}:<account>:rule/{rule_name}/{alarm_key}"
            ),
            "AlarmDescription": description,
            "AWSAccountId": "<account>",
            "NewStateValue": "ALARM",
            "NewStateReason": (
                "<event_source> <event_name> by <principal> from <source> "
                "at <time> in <region>. CloudTrail event <id>."
            ),
            "StateChangeTime": "<time>",
            "Region": "<region>",
            "OldStateValue": "OK",
            "Trigger": {
                "MetricName": "<event_source> <event_name>",
                "Namespace": "AWS/CloudTrail",
            },
        }
    )


cloudtrail_page_rules = [
    (
        "monitoring-workload-credentials-outside-vpc",
        cloudwatch.EventRule(
            "monitoring-workload-credentials-outside-vpc",
            name="workload-credentials-outside-vpc",
            description="Page on EKS workload or node role calls from outside our VPCs",
            event_pattern=outside_vpc_pattern(
                workload_role_session_except_export_download,
                *node_role_session_except_cluster_auth,
            ),
            state="ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS",
            tags=aws_config.tags,
        ),
        role_call_input_paths,
        role_call_as_alarm(
            "workload-credentials-outside-vpc",
            "Workload credentials used outside our VPCs",
            "<principal>/<access_key>/<source>",
            "An EKS workload or node role session called AWS from outside our VPCs",
        ),
    ),
    (
        "monitoring-service-account-token-outside-vpc",
        cloudwatch.EventRule(
            "monitoring-service-account-token-outside-vpc",
            name="service-account-token-outside-vpc",
            description="Page on EKS service account tokens exchanged outside our VPCs",
            event_pattern=outside_vpc_pattern(service_account_token_exchange),
            state="ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS",
            tags=aws_config.tags,
        ),
        # A service account name is unique only within its cluster, so the key
        # also carries the cluster's OIDC provider.
        {
            **role_call_input_paths,
            "issuer": "$.detail.userIdentity.identityProvider",
            "principal": "$.detail.userIdentity.userName",
        },
        role_call_as_alarm(
            "service-account-token-outside-vpc",
            "Service account token used outside our VPCs",
            "<issuer>/<principal>/<source>",
            "An EKS service account token was exchanged for AWS credentials "
            "from outside our VPCs",
        ),
    ),
    (
        "monitoring-workload-role-iam-change",
        cloudwatch.EventRule(
            "monitoring-workload-role-iam-change",
            name="workload-role-iam-change",
            description="Page on IAM changes attempted by EKS workload or node roles",
            event_pattern=event_pattern_json(
                {
                    **cloudtrail_api_call,
                    "detail": {
                        "eventSource": ["iam.amazonaws.com"],
                        "readOnly": [False],
                        "$or": [workload_role_session, node_role_session],
                    },
                }
            ),
            tags=aws_config.tags,
        ),
        role_call_input_paths,
        role_call_as_alarm(
            "workload-role-iam-change",
            "Workload role attempted an IAM change",
            "<principal>/<access_key>",
            "An EKS workload or node role session called a mutating IAM API",
        ),
    ),
]
for rule_name, rule, input_paths, alarm_template in cloudtrail_page_rules:
    cloudwatch.EventTarget(
        f"{rule_name}-critical-target",
        rule=rule.name,
        target_id="critical-notifications-topic",
        arn=critical_notifications_sns_topic.arn,
        input_transformer=cloudwatch.EventTargetInputTransformerArgs(
            input_paths=input_paths,
            input_template=alarm_template,
        ),
    )

for tier, guardduty_rule, other_rules, topic in (
    (
        "critical",
        guardduty_page_rule,
        [rule for _, rule, _, _ in cloudtrail_page_rules],
        critical_notifications_sns_topic,
    ),
    ("warning", guardduty_warning_rule, [], warning_notifications_sns_topic),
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
                        "Sid": "EventBridgeRulePublish",
                        "Effect": "Allow",
                        "Principal": {"Service": "events.amazonaws.com"},
                        "Action": "sns:Publish",
                        "Resource": topic.arn,
                        "Condition": {
                            "ArnEquals": {
                                "aws:SourceArn": [
                                    rule.arn for rule in [guardduty_rule, *other_rules]
                                ]
                            }
                        },
                    },
                ],
            }
        ),
    )
    cloudwatch.EventTarget(
        f"monitoring-guardduty-findings-{tier}-target",
        rule=guardduty_rule.name,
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

s3_data_events_trail = create_s3_data_events_trail(
    bucket_names=monitoring_config.require_object("s3_data_events_buckets"),
    retention_days=monitoring_config.require_int("s3_data_events_retention_days"),
    region=home_region,
    account_id=aws_account_id,
    aws_config=aws_config,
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
