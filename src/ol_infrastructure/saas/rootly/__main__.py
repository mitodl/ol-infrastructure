"""Management of Rootly incident management resources."""

from pathlib import Path
from typing import Any, cast

import pulumi_rootly as rootly
from pulumi import Input, Output, ResourceOptions, export

from bridge.secrets.sops import read_yaml_secrets

rootly_secrets = read_yaml_secrets(Path("rootly/account.yaml"))

# The bridged Rootly provider only reads the ROOTLY_API_TOKEN environment
# variable, and parameterized providers don't reliably pick up env vars, so
# the token is passed explicitly and every resource must set
# ResourceOptions(provider=rootly_provider).
rootly_provider = rootly.Provider(
    "rootly-provider",
    api_token=rootly_secrets["api_token"],
)
rootly_opts = ResourceOptions(provider=rootly_provider, protect=True)
# "secret" is ignored on all alert sources: Pulumi/provider secret comparison
# churn plans no-op updates even when the SOPS value matches the stored state.
rootly_alert_source_opts = ResourceOptions(
    provider=rootly_provider,
    protect=True,
    ignore_changes=["secret"],
)
# Pingdom's resolution rule is still provider-normalized into a no-op diff
# (present through provider v5.17.2), so it additionally ignores that field.
rootly_pingdom_alert_source_opts = ResourceOptions(
    provider=rootly_provider,
    protect=True,
    ignore_changes=["secret", "resolutionRuleAttributes"],
)


def rootly_imported_route_opts(route_id: str) -> ResourceOptions:
    """Adopt an alert route that already exists in Rootly into this stack.

    The Service Routes below were built in the Rootly UI and carry the real
    payload-to-service mappings, so they are adopted rather than created --
    without `import_` Pulumi would create a second, duplicate route alongside
    the live one instead of taking ownership of it.

    Note what `import_` does NOT do: it does not refuse an apply when the
    declared rules disagree with what is live. Pulumi adopts the resource and
    then plans an update to force the live route to match this file, so a
    mistake here silently rewrites production routing rather than erroring.
    Diff the preview before applying; the rule bodies were generated from
    `GET /v1/alert_routes` precisely so the declared state starts out matching.

    Any change to a route's `rules` resends the whole list, and Rootly destroys
    the existing rules and creates new ones. The new rules read `enabled=false`
    in `GET /v1/alert_routes`; neither this SDK nor the upstream provider
    (checked at v5.21.0) has a per-rule `enabled` field. That flag does not stop
    a rule matching under Advanced Alert Routing, and the Rootly UI has no
    per-rule toggle. After #5494's apply recreated the Grafana Production
    Service Route's rules on 2026-08-18, alerts from `mitxonline-openedx` that
    day and `mitlearn` the next were still attributed to the services those
    rules target. Don't read `enabled=false` on these routes as a dead rule.

    Safe to drop back to `rootly_opts` once every stack has applied this.
    """
    return ResourceOptions.merge(rootly_opts, ResourceOptions(import_=route_id))


def rootly_imported_escalation_path_opts(path_id: str) -> ResourceOptions:
    """Adopt an escalation path that already exists in Rootly into this stack.

    Same adoption mechanics and the same caveat as
    `rootly_imported_route_opts`: `import_` takes ownership, it does not
    assert equivalence. The declared bodies below were transcribed from
    `GET /v1/escalation_policies/{id}/escalation_paths` on 2026-09-04 and
    re-checked on 2026-09-16. Check the diff before applying anyway, because a
    mismatch rewrites live paging behaviour instead of failing.

    Safe to drop back to `rootly_opts` once every stack has applied this.
    """
    return ResourceOptions.merge(rootly_opts, ResourceOptions(import_=path_id))


def rootly_imported_service_opts(service_id: str) -> ResourceOptions:
    """Adopt a service that already exists in Rootly into this stack.

    Same adoption mechanics and caveat as `rootly_imported_route_opts`. The
    declared bodies were transcribed from `GET /v1/services/{id}` on
    2026-09-18.

    Safe to drop back to `rootly_opts` once every stack has applied this.
    """
    return ResourceOptions.merge(rootly_opts, ResourceOptions(import_=service_id))


# CloudWatch alarms for QA/CI resources (e.g. "mitlearn-redis-qa-003") route
# through the same shared warning/critical SNS topics as production (see
# src/ol_infrastructure/lib/aws/monitoring_helper.py) and would otherwise page
# on-call just like a production incident. Interim mitigation until the
# underlying CloudWatch alarms stop sending actions for non-prod resources
# (see src/ol_infrastructure/components/aws/cache.py): demote urgency to
# Medium -- the same tier already used as the base urgency for the
# "Grafana Prometheus - QA" alert source -- for any alarm whose name contains
# a "-qa-" or "-ci-" environment segment.
CLOUDWATCH_NON_PROD_URGENCY_RULES = [
    {
        "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
        "jsonPath": "$.Message.AlarmName",
        "kind": "payload",
        "operator": "contains",
        "value": "-qa-",
    },
    {
        "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
        "jsonPath": "$.Message.AlarmName",
        "kind": "payload",
        "operator": "contains",
        "value": "-ci-",
    },
]

# Dagster's metadata database. Its alarms are worth seeing but not worth
# paging for: Dagster retries and backfills, so a degraded control plane costs
# pipeline latency, not user-facing availability. DiskQueueDepth in particular
# is expected to breach and self-clear about weekly (see the RDS comment in
# applications/dagster/__main__.py), and paged on-call at High on 2026-09-11.
# These alarms route to the Data Platform Escalation Policy (see
# DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES), whose Medium path posts to
# #devops-warnings only. Kept after the Dagster demotions on the Grafana and
# Pingdom sources were removed, because the weekly self-clearing breach would
# page the data platform on-call during business hours for nothing.
CLOUDWATCH_DAGSTER_DB_URGENCY_RULES = [
    {
        "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
        "jsonPath": "$.Message.AlarmName",
        "kind": "payload",
        "operator": "contains",
        "value": "ol-etl-db-production",
    },
]

# GuardDuty findings, which infrastructure/monitoring shapes into alarms named
# "GuardDuty <type> <id>". They produce too many false positives to page for.
# Medium posts them to #devops-warnings without paging; outside business hours
# they wait until the next business morning.
CLOUDWATCH_GUARDDUTY_URGENCY_RULES = [
    {
        "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
        "jsonPath": "$.Message.AlarmName",
        "kind": "payload",
        "operator": "contains",
        "value": "GuardDuty ",
    },
]

# Per https://docs.rootly.com/integrations/aws-cloudwatch -- "Rootly uses the
# alarm ARN as the external identifier for the alert, ensuring that repeated
# alarm triggers update the same alert and that alerts are resolved when the
# alarm returns to an OK state." The only prerequisite is on the AWS side:
# "Configure the alarm to send notifications to the SNS topic for both the In
# alarm and OK states", which is what ok_actions in
# src/ol_infrastructure/components/aws/cloudwatch.py provides.
#
# That native matching does not reliably merge repeats. The outside-VPC
# credential pages (infrastructure/monitoring) send one AlarmArn per
# credential and address; on 2026-12-21 two such messages 250 ms apart opened
# two alerts, and a third 80 s after an open alert with the same external_id
# opened another. So the Critical source deduplicates by key on AlarmArn. That
# is the same value as the native external identifier, so a real alarm's
# alerts keep their identity. Key on the ARN, never the alarm name: a name is
# not unique across regions or accounts, which is why
# https://github.com/mitodl/ol-infrastructure/pull/5259 removed the earlier
# AlarmName key.
#
# The Warning source keeps native handling (deduplicate_alerts_by_key set to
# False rather than omitted, because dropping the input leaves a previously
# applied `true` in place and Pulumi plans nothing). Setting
# resolution_rule_attributes is inert on this source type; the API accepts
# the write and stores nothing.

# Foundation resources imported from the existing Rootly account.
role_admin = rootly.Role(
    "admin",
    alerts_permissions=["create", "read"],
    api_keys_permissions=["create", "update", "read", "delete"],
    audits_permissions=["read"],
    catalogs_permissions=["create", "read", "update", "delete"],
    communication_permissions=["create", "read", "update", "delete"],
    edge_connector_permissions=["create", "read", "update", "delete"],
    environments_permissions=["create", "read", "update", "delete"],
    form_fields_permissions=["create", "read", "update", "delete"],
    functionalities_permissions=["create", "read", "update", "delete"],
    groups_permissions=["create", "read", "update", "delete"],
    incident_causes_permissions=["create", "read", "update", "delete"],
    incident_communication_permissions=["create", "read", "update", "delete", "send"],
    incident_feedbacks_permissions=["read", "create", "update"],
    incident_roles_permissions=["create", "read", "update", "delete"],
    incident_types_permissions=["create", "read", "update", "delete"],
    incidents_permissions=["create", "read", "update", "delete"],
    integrations_permissions=["create", "read", "update", "delete"],
    invitations_permissions=["create", "read", "update", "delete"],
    name="admin",
    paging_permissions=["create", "read", "update", "delete"],
    playbooks_permissions=["create", "read", "update", "delete"],
    private_incidents_permissions=["create", "read", "update", "delete"],
    pulses_permissions=["create", "update", "read"],
    retrospective_permissions=["create", "read", "update", "delete"],
    roles_permissions=["create", "read", "update", "delete"],
    secrets_permissions=["create", "read", "update", "delete"],
    services_permissions=["create", "read", "update", "delete"],
    severities_permissions=["create", "read", "update", "delete"],
    slas_permissions=["create", "read", "update", "delete"],
    status_pages_permissions=["create", "read", "update", "delete"],
    sub_statuses_permissions=["create", "read", "update", "delete"],
    webhooks_permissions=["create", "read", "update", "delete"],
    workflows_permissions=["create", "read", "update", "delete"],
    opts=rootly_opts,
)

role_none = rootly.Role(
    "none",
    name="None",
    opts=rootly_opts,
)

role_observer = rootly.Role(
    "observer",
    alerts_permissions=["create", "read"],
    api_keys_permissions=["read"],
    catalogs_permissions=["read"],
    communication_permissions=["read"],
    edge_connector_permissions=["read"],
    environments_permissions=["read"],
    form_fields_permissions=["read"],
    functionalities_permissions=["read"],
    groups_permissions=["read"],
    incident_causes_permissions=["read"],
    incident_communication_permissions=["read"],
    incident_feedbacks_permissions=["read"],
    incident_permission_set_id="b7fc1246-fe14-4a9d-84d0-c2e8b5b15e54",
    incident_roles_permissions=["read"],
    incident_types_permissions=["read"],
    incidents_permissions=["read", "create"],
    invitations_permissions=["read"],
    is_editable=True,
    name="observer",
    paging_permissions=["read"],
    playbooks_permissions=["read"],
    pulses_permissions=["create", "update", "read"],
    retrospective_permissions=["read"],
    services_permissions=["read"],
    severities_permissions=["read"],
    status_pages_permissions=["read"],
    sub_statuses_permissions=["read"],
    workflows_permissions=["read"],
    opts=rootly_opts,
)

role_owner = rootly.Role(
    "owner",
    alerts_permissions=["create", "read"],
    api_keys_permissions=["create", "update", "read", "delete"],
    audits_permissions=["read"],
    billing_permissions=["update"],
    catalogs_permissions=["create", "read", "update", "delete"],
    communication_permissions=["create", "read", "update", "delete"],
    edge_connector_permissions=["create", "read", "update", "delete"],
    environments_permissions=["create", "read", "update", "delete"],
    form_fields_permissions=["create", "read", "update", "delete"],
    functionalities_permissions=["create", "read", "update", "delete"],
    groups_permissions=["create", "read", "update", "delete"],
    incident_causes_permissions=["create", "read", "update", "delete"],
    incident_communication_permissions=["create", "read", "update", "delete", "send"],
    incident_feedbacks_permissions=["read", "create", "update"],
    incident_roles_permissions=["create", "read", "update", "delete"],
    incident_types_permissions=["create", "read", "update", "delete"],
    incidents_permissions=["create", "read", "update", "delete"],
    integrations_permissions=["create", "read", "update", "delete"],
    invitations_permissions=["create", "read", "update", "delete"],
    name="owner",
    paging_permissions=["create", "read", "update", "delete"],
    playbooks_permissions=["create", "read", "update", "delete"],
    private_incidents_permissions=["create", "read", "update", "delete"],
    pulses_permissions=["create", "update", "read"],
    retrospective_permissions=["create", "read", "update", "delete"],
    roles_permissions=["create", "read", "update", "delete"],
    secrets_permissions=["create", "read", "update", "delete"],
    services_permissions=["create", "read", "update", "delete"],
    severities_permissions=["create", "read", "update", "delete"],
    slas_permissions=["create", "read", "update", "delete"],
    status_pages_permissions=["create", "read", "update", "delete"],
    sub_statuses_permissions=["create", "read", "update", "delete"],
    webhooks_permissions=["create", "read", "update", "delete"],
    workflows_permissions=["create", "read", "update", "delete"],
    opts=rootly_opts,
)

role_user = rootly.Role(
    "user",
    alerts_permissions=["create", "read"],
    api_keys_permissions=["create", "update", "read", "delete"],
    catalogs_permissions=["read"],
    communication_permissions=["read"],
    edge_connector_permissions=["read"],
    environments_permissions=["create", "read", "update", "delete"],
    form_fields_permissions=["create", "read", "update", "delete"],
    functionalities_permissions=["create", "read", "update", "delete"],
    groups_permissions=["create", "read", "update", "delete"],
    incident_causes_permissions=["create", "read", "update", "delete"],
    incident_communication_permissions=["read"],
    incident_feedbacks_permissions=["read", "create", "update"],
    incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
    incident_roles_permissions=["create", "read", "update", "delete"],
    incident_types_permissions=["create", "read", "update", "delete"],
    incidents_permissions=["create", "read", "update", "delete"],
    invitations_permissions=["create", "read", "update", "delete"],
    is_editable=True,
    name="user",
    paging_permissions=["create", "read", "update", "delete"],
    playbooks_permissions=["create", "read", "update", "delete"],
    pulses_permissions=["create", "update", "read"],
    retrospective_permissions=["create", "read", "update", "delete"],
    secrets_permissions=["create", "read", "update", "delete"],
    services_permissions=["create", "read", "update", "delete"],
    severities_permissions=["create", "read", "update", "delete"],
    status_pages_permissions=["create", "read", "update", "delete"],
    sub_statuses_permissions=["read"],
    workflows_permissions=["create", "read", "update", "delete"],
    opts=rootly_opts,
)


team_platform_engineering = rootly.Team(
    "platform-engineering",
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    auto_add_members_when_attached=True,
    color="#F5D9C4",
    description="The go-to team for all incidents.",
    name="Platform Engineering",
    position=1,
    user_ids=[99415, 100683, 103372, 103392],
    opts=rootly_opts,
)

team_data_platform = rootly.Team(
    "data-platform",
    auto_add_members_when_attached=True,
    color="#D7F5E1",
    description=(
        "Owns alerts from the data platform: everything on the data-production "
        "EKS cluster and the databases behind it."
    ),
    name="Data Platform",
    user_ids=[99415],
    opts=rootly_opts,
)

environment_development = rootly.Environment(
    "development",
    color="#D7E7F5",
    description="Development Environment",
    name="Development",
    position=1,
    opts=rootly_opts,
)

environment_production = rootly.Environment(
    "production",
    color="#F4CFD1",
    description="Production Environment",
    name="Production",
    position=3,
    opts=rootly_opts,
)

environment_staging = rootly.Environment(
    "staging",
    color="#FAEBB7",
    description="Staging Environment",
    name="Staging",
    position=2,
    opts=rootly_opts,
)

severity_sev0 = rootly.Severity(
    "sev0",
    color="#C73C40",
    description=(
        "Critical system issue actively impacting many customers' ability to "
        "use the product (e.g. website outage)"
    ),
    name="P1",
    position=1,
    severity="critical",
    opts=rootly_opts,
)

severity_sev1 = rootly.Severity(
    "sev1",
    color="#C73C40",
    description=(
        "Significant impact where major functionality is impacted and requires urgent "
        "attention (e.g. login broken)"
    ),
    name="P2",
    position=2,
    severity="high",
    opts=rootly_opts,
)

severity_sev2 = rootly.Severity(
    "sev2",
    color="#E58A1F",
    description=(
        "Moderate impact on specific features and requires prompt but not "
        "immediate attention (e.g. slow response times)"
    ),
    name="P3",
    position=3,
    severity="medium",
    opts=rootly_opts,
)


cause_bug = rootly.Cause(
    "bug",
    description="Bug in code",
    name="Bug",
    position=1,
    opts=rootly_opts,
)

cause_configuration_change = rootly.Cause(
    "configuration-change",
    description="Cause by change in configuration (eg. Set wrong environment variable)",
    name="Configuration Change",
    position=5,
    opts=rootly_opts,
)

cause_human_error = rootly.Cause(
    "human-error",
    description="Caused by human error",
    name="Human Error",
    position=3,
    opts=rootly_opts,
)

cause_load = rootly.Cause(
    "load",
    description="Excessive load or related issues on infrastructure",
    name="Load",
    position=2,
    opts=rootly_opts,
)

cause_r_3rd_party_outage = rootly.Cause(
    "r-3rd-party-outage",
    description="Errors caused by 3rd party service failure (eg. Stripe API Failing)",
    name="3rd Party Outage",
    position=4,
    opts=rootly_opts,
)

cause_unknown = rootly.Cause(
    "unknown",
    description="Exact cause can't be identified",
    name="Unknown",
    position=6,
    opts=rootly_opts,
)

incident_type_cloud = rootly.IncidentType(
    "cloud",
    color="#D7E7F5",
    description="Cloud provider related incidents (eg: AWS Kinesis outage)",
    name="Cloud",
    position=2,
    opts=rootly_opts,
)

incident_type_customer_facing = rootly.IncidentType(
    "customer-facing",
    color="#FAEBB7",
    description="Customers are actively experiencing a deteriorated experience",
    name="Customer Facing",
    position=3,
    opts=rootly_opts,
)

incident_type_default = rootly.IncidentType(
    "default",
    color="#D7F5E1",
    description="Used unless specific incident type is identified",
    name="Default",
    position=1,
    opts=rootly_opts,
)

incident_type_security = rootly.IncidentType(
    "security",
    color="#F4CFD1",
    description="Security related incidents (eg. PII leak, unauthorized access)",
    name="Security",
    position=4,
    opts=rootly_opts,
)

incident_role_commander = rootly.IncidentRole(
    "commander",
    description=(
        "You\u2019re the Incident Commander! You are the primary decision maker, "
        "responsible for driving the incident to resolution. This means:\n"
        " • Ensuring the right stakeholders are involved \n"
        "• Identifying tasks to move the incident forward \n"
        "• Keeping all responders informed on progress \n"
        "• Identifying and removing blockers"
    ),
    enabled=True,
    # Renamed from "Commander" outside this stack; kept as the live name so an
    # apply doesn't revert it. The resource name stays "commander" because
    # renaming it would replace the role.
    name="Leader",
    position=1,
    summary=(
        "Responsible for the overall management of the incident from start "
        "to finish, delegation of tasks across the response team, and final "
        "decision-making authority."
    ),
    opts=rootly_opts,
)

# On-call schedules and escalation resources imported from Rootly.
schedule_primary_on_call_schedule = rootly.Schedule(
    "primary-on-call-schedule",
    all_time_coverage=True,
    description="Platform Engineering Team On Call Schedule",
    name="Primary On Call Schedule",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    owner_user_id=99415,
    shift_report_day_of_week="monday",
    shift_report_enabled=True,
    shift_report_time_of_day="09:00",
    shift_report_time_zone="America/New_York",
    shift_start_notifications_enabled=True,
    shift_update_notifications_enabled=True,
    slack_channel={"id": "GBDLJJX51", "name": "devops-alerts"},
    slack_user_group={"id": "S9PK3B39V", "name": "sre"},
    opts=rootly_opts,
)

schedule_rotation_primary_rotation = rootly.ScheduleRotation(
    "primary-rotation",
    active_all_week=True,
    active_days=["M", "T", "W", "R", "F"],
    active_time_type="all_day",
    name="Primary Rotation",
    position=1,
    schedule_id="fad27d50-f0e4-4d21-9b6d-57eb2dec648b",
    schedule_rotation_members=[
        {"memberId": "99415", "memberType": "User", "position": 1},
        {"memberId": "103372", "memberType": "User", "position": 2},
        {"memberId": "100683", "memberType": "User", "position": 3},
        {"memberId": "103392", "memberType": "User", "position": 4},
    ],
    schedule_rotationable_attributes={"handoff_day": "T", "handoff_time": "10:00"},
    schedule_rotationable_type="ScheduleWeeklyRotation",
    time_zone="America/New_York",
    opts=rootly_opts,
)

escalation_policy_default_escalation_policy = rootly.EscalationPolicy(
    "default-escalation-policy",
    business_hours={
        "days": ["F", "M", "R", "T", "W"],
        "endTime": "17:00",
        "startTime": "09:00",
        "timeZone": "America/New_York",
    },
    created_by_user_id=99415,
    group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    last_updated_by_user_id=99415,
    name="Default Escalation Policy",
    repeat_count=5,
    # No `service_ids`: membership is owned by each Service's
    # `escalation_policy_id`. The provider sends this list whenever it differs
    # from state, and this stack deploys without a refresh, so a declared copy
    # goes stale as soon as a Service attaches itself (LLMOps - ClickHouse on
    # 2026-09-16) and an update would detach whatever it is missing. Left
    # undeclared, the optional+computed field is never sent.
    opts=rootly_opts,
)

# The two escalation paths on the Default Escalation Policy that predate this
# stack. Both were built in the Rootly UI (2025-05-09 and 2025-05-10) and were
# left unmanaged through the initial migration, so their levels were modeled
# here while the paths holding those levels were not -- the ordering and the
# urgency match rule that decide *which* path a page takes were editable in
# the UI with nothing in this repo to notice. Adopted rather than recreated:
# creating new ones would leave the live paths in place and the levels below
# still attached to them.
#
# Escalation and deferral paths are positioned independently, so the escalation
# ordering is Low Urgency (1) -> Medium urgency to #devops-warnings (2) ->
# Default Escalation Path (3, and the `default` fallback), and the two deferral
# paths carry their own 1/2.
escalation_path_low_urgency = rootly.EscalationPath(
    "low-urgency",
    name="Low Urgency",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    path_type="escalation",
    match_mode="match-all-rules",
    # Quiet selects which of each user's own notification rules fire, and those
    # are per-user and owned outside this stack -- it does not mean "does not
    # page". See the deferral path below for the measurement.
    notification_type="quiet",
    position=1,
    repeat=False,
    repeat_count=1,
    initial_delay=0,
    rules=[
        {
            "ruleType": "alert_urgency",
            "urgencyIds": ["d7ed8e91-ffa9-4cc4-b524-729d14a4425b"],
        },
    ],
    opts=rootly_imported_escalation_path_opts("67658f83-7fac-4a19-8e2a-0d8eee57f0a8"),
)

# The fallback path: no rules, so everything that no earlier path claimed lands
# here, audible, repeating five times until acknowledged. This is what pages.
escalation_path_default = rootly.EscalationPath(
    "default-escalation-path",
    name="Default Escalation Path",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    default=True,
    path_type="escalation",
    match_mode="match-all-rules",
    notification_type="audible",
    position=3,
    repeat=True,
    repeat_count=5,
    initial_delay=0,
    # Rootly does not persist a time zone on the default path: the provider
    # sends its enum default and the API keeps returning null, so without this
    # every refresh plans the same no-op update. There are no time restrictions
    # on this path for the zone to apply to. Adding any means removing this
    # ignore, or the zone set alongside them will be silently dropped.
    opts=ResourceOptions.merge(
        rootly_imported_escalation_path_opts("adc991bc-d498-4323-9d80-9d2dfa156b0c"),
        ResourceOptions(ignore_changes=["time_restriction_time_zone"]),
    ),
)

# Adds an explicit Slack-channel notification target to this level, alongside
# the existing schedule target, so #devops-alerts visibility for Production
# no longer depends solely on the account-wide "default alerts channel" Slack
# integration setting. Discovered 2026-07-22: that global setting posts every
# alert account-wide unconditionally, independent of routing/escalation, which
# is why CI/QA alerts (routed separately to their own Slack-only escalation
# policy) were also still landing in #devops-alerts. Once this level is
# confirmed working, the global toggle can be turned off to fully separate the
# two channels. This is now the only level that targets #devops-alerts: High
# urgency is all that still pages, and Medium and Low both go to
# #devops-warnings instead (see the Low Urgency level and the Medium urgency
# escalation path below).
escalation_level_b94aa0a3_cda6_4ee6_bcb1_cddf33c69088 = rootly.EscalationLevel(
    "b94aa0a3-cda6-4ee6-bcb1-cddf33c69088",
    delay=5,
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    escalation_policy_path_id=escalation_path_default.id,
    notification_target_params=[
        {
            "id": "fad27d50-f0e4-4d21-9b6d-57eb2dec648b",
            "teamMembers": "all",
            "type": "schedule",
        },
        {
            "id": "GBDLJJX51",  # #devops-alerts
            "type": "slack_channel",
        },
    ],
    paging_strategy_configuration_schedule_strategy="on_call_only",
    paging_strategy_configuration_strategy="default",
    position=1,
    opts=rootly_opts,
)

escalation_level_r_4351b5b9_00d3_46ae_a044_05930cfbe0e2 = rootly.EscalationLevel(
    "r-4351b5b9-00d3-46ae-a044-05930cfbe0e2",
    delay=5,
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    escalation_policy_path_id=escalation_path_default.id,
    notification_target_params=[{"id": "99415", "teamMembers": "all", "type": "user"}],
    paging_strategy_configuration_schedule_strategy="on_call_only",
    paging_strategy_configuration_strategy="default",
    position=3,
    opts=rootly_opts,
)

# The only level on the "Low Urgency" escalation path (adopted above). Low
# urgency alerts used to notify the
# on-call schedule here and post to #devops-alerts. The path is "quiet", so
# those pages respected Do Not Disturb, but they were still pages, for the
# least urgent tier we have -- Grafana severity=warning maps to Low. Both
# targets are now replaced by #devops-warnings alone, matching the Medium
# urgency path below: Slack-visible, nobody paged.
#
# The schedule target is gone, so the paging strategy fields that governed it
# are gone with it -- they only apply to schedule targets.
escalation_level_r_75bc919c_824c_46a1_9589_0fc8b85e0d77 = rootly.EscalationLevel(
    "r-75bc919c-824c-46a1-9589-0fc8b85e0d77",
    delay=5,
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    escalation_policy_path_id=escalation_path_low_urgency.id,
    notification_target_params=[
        {
            "id": "C0BK6BHUCDP",  # #devops-warnings
            "type": "slack_channel",
        },
    ],
    position=1,
    opts=rootly_opts,
)

# Was "everyone" -- paged the entire schedule instead of just on-call when
# position 1 went unacknowledged for 5+10 minutes. Changed to on_call_only to
# match every other level on this policy; position 3 (specific fallback user)
# still escalates further if on-call still doesn't respond.
escalation_level_r_8ee197b2_ffe5_4696_b4a0_760e5c84a343 = rootly.EscalationLevel(
    "r-8ee197b2-ffe5-4696-b4a0-760e5c84a343",
    delay=10,
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    escalation_policy_path_id=escalation_path_default.id,
    notification_target_params=[
        {
            "id": "fad27d50-f0e4-4d21-9b6d-57eb2dec648b",
            "teamMembers": "all",
            "type": "schedule",
        }
    ],
    paging_strategy_configuration_schedule_strategy="on_call_only",
    paging_strategy_configuration_strategy="default",
    position=2,
    opts=rootly_opts,
)

# Medium-urgency alerts (see the alert_source_urgency_rules_attributes demotion
# rules above) still paged on-call once even outside business hours, because
# neither of the two escalation paths that pre-date this Pulumi migration
# (adopted above) on the Default Escalation Policy actually holds/defers --
# they only differ in how far they escalate if unacknowledged. This adds a
# real Rootly "deferral path": Medium-urgency alerts arriving outside
# Mon-Fri 9am-5pm ET are held (logged + visible in Rootly, no page) and
# replayed through the normal paths once business hours resume. Alerts
# arriving *during* business hours don't match this path's time-window rule,
# so they fall through unaffected -- exactly matching the review decision
# from 2026-07-20 (demote 10 specific alertnames, business-hours page is
# still acceptable for them, only overnight/weekend paging is not).
# Shared by both deferral paths below. Extracted rather than duplicated because
# the requirement is not "two paths that happen to have the same window" but
# "Low is never held less than Medium" -- if these ever drift apart, the lower
# tier silently becomes the noisier one, which is the exact bug the Low path
# below exists to fix. One definition makes that impossible.
#
# Rootly releases a deferred alert when the block it matched ends, and with
# re_evaluate a release that lands inside another block is deferred again. So
# the blocks must leave no gap. The weeknight block used to be 17:00-23:59,
# which released everything at 23:59 into a minute no block covered: 5zNqx3,
# deferred at 19:42 ET on 2026-09-15, posted to #devops-warnings at 23:59:01.
# Chaining itself works: Ks2jH9, deferred Saturday 2026-09-12 at 18:42 ET, ran
# at 09:00 ET Monday. The weeknight block now crosses midnight (Rootly derives
# `ends_next_day` when the end is before the start) and ends at 09:00. Friday's
# ends inside Saturday's all-day block, which chains through Sunday to Monday's
# 00:00-09:00.
OFF_HOURS_DEFERRAL_WINDOW = {
    "ruleType": "deferral_window",
    "timeZone": "America/New_York",
    "timeBlocks": [
        {
            "monday": True,
            "tuesday": True,
            "wednesday": True,
            "thursday": True,
            "friday": True,
            "startTime": "17:00",
            "endTime": "09:00",
        },
        {"saturday": True, "allDay": True},
        {"sunday": True, "allDay": True},
        {"monday": True, "startTime": "00:00", "endTime": "09:00"},
    ],
}

escalation_path_defer_medium_urgency_off_hours = rootly.EscalationPath(
    "defer-medium-urgency-off-hours",
    name="Defer Medium urgency outside business hours",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    path_type="deferral",
    match_mode="match-all-rules",
    after_deferral_behavior="re_evaluate",
    rules=[
        {
            "ruleType": "alert_urgency",
            "urgencyIds": ["fce5c971-6660-4ad9-90eb-e75122055f50"],
        },
        OFF_HOURS_DEFERRAL_WINDOW,
    ],
    opts=rootly_opts,
)

# Low urgency had NO deferral, which made it *less* protected overnight than
# Medium -- an inversion nobody chose. Alerts demoted to Low (the production
# Grafana source demotes `severity=warning` this way, see
# alert_source_urgency_rules_attributes above) match the `Low Urgency`
# escalation path above, which is `notification_type: quiet` and has no time
# restriction at all, so it fires at 3am like any other hour.
#
# "Quiet" is weaker than it sounds. It does not mean "does not page" -- it
# selects which of each USER'S OWN notification rules fire, and those are
# per-user and owned outside this stack. Measured 2026-08-10 on the two on-call
# engineers with rules configured: one has quiet = non-critical push then SMS
# (no call), the other has quiet = email + push + CALL + SMS all at zero delay.
# For that second engineer, Low was *more* intrusive than High, whose audible
# rules are push + email only. So the urgency ladder is not monotonic across
# the rotation, and demoting an alert to Low is NOT a reliable way to stop it
# waking someone -- which is why this change defers Low rather than trying to
# make it quieter, and why routing to a policy with no paging level (see the
# CI/QA Slack Notifications policy) remains the only dependable "do not page".
#
# Deliberately mirrors the Medium path exactly: same window, same
# re_evaluate behaviour. Low must never be held less than Medium.
escalation_path_defer_low_urgency_off_hours = rootly.EscalationPath(
    "defer-low-urgency-off-hours",
    name="Defer Low urgency outside business hours",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    path_type="deferral",
    match_mode="match-all-rules",
    after_deferral_behavior="re_evaluate",
    rules=[
        {
            "ruleType": "alert_urgency",
            "urgencyIds": ["d7ed8e91-ffa9-4cc4-b524-729d14a4425b"],
        },
        OFF_HOURS_DEFERRAL_WINDOW,
    ],
    opts=rootly_opts,
)

# Medium urgency alerts used to page. The deferral path above only holds them
# outside business hours, and the "Low Urgency" path matches Low only, so paths
# being evaluated top-to-bottom with the first match winning meant a Medium
# alert arriving mid-workday fell through to the audible Default Escalation
# Path: on-call paged, posted to #devops-alerts. This path claims Medium first
# and notifies only #devops-warnings -- Slack-visible, nobody paged.
#
# Scoped by urgency rather than by alert source on purpose, so it covers both
# routes that reach this policy (the Grafana Production Catch-All Route hands
# off to it directly; the Service Route hands off to Services that use it) as
# well as the CloudWatch -qa-/-ci- demotions at the top of this file, which
# were demoted to Medium for the same "must not page" reason.
escalation_path_medium_urgency_slack_only = rootly.EscalationPath(
    "medium-urgency-slack-warnings",
    name="Medium urgency to #devops-warnings",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    path_type="escalation",
    match_mode="match-all-rules",
    notification_type="quiet",
    # Between the Low Urgency path (1) and the default fallback path (3).
    position=2,
    # Nobody acknowledges a Slack-only notification, so repeating would just
    # re-post to the channel until the alert resolved.
    repeat=False,
    rules=[
        {
            "ruleType": "alert_urgency",
            "urgencyIds": ["fce5c971-6660-4ad9-90eb-e75122055f50"],
        },
    ],
    opts=rootly_opts,
)

escalation_level_medium_urgency_slack_only = rootly.EscalationLevel(
    "medium-urgency-slack-warnings-escalation-level",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    escalation_policy_path_id=escalation_path_medium_urgency_slack_only.id,
    position=1,
    notification_target_params=[
        {
            "type": "slack_channel",
            "id": "C0BK6BHUCDP",  # #devops-warnings
        },
    ],
    opts=rootly_opts,
)

# Data platform on-call. Alerts from the data platform (anything on the
# data-production EKS cluster, the RDS/ElastiCache instances behind it, and the
# Dagster and Airbyte Pingdom checks) used to land on the Default Escalation
# Policy with everything else, and were demoted to Medium so that a stalled
# pipeline would not page the Platform Engineering on-call overnight. That left
# no one clearly responsible for them at any hour. This gives them their own
# schedule and policy. Alerts arriving outside business hours are held until
# 9am; one arriving shortly before 17:00 can still escalate past it (see the
# Platform Engineering level below).
#
# Business hours are enforced twice on purpose. The rotation is only active
# 9-5 ET on weekdays, so the schedule shows exactly when someone is
# responsible, and the policy's deferral path holds anything arriving outside
# that window until 9am. Without the deferral, an off-hours alert would reach
# a schedule with nobody on call and fall straight through to the Platform
# Engineering escalation level, which is the overnight page this avoids.
schedule_data_platform_on_call = rootly.Schedule(
    "data-platform-on-call-schedule",
    all_time_coverage=False,
    description="Data Platform on-call, business hours only (Mon-Fri 9am-5pm ET)",
    name="Data Platform On Call",
    owner_group_ids=[team_data_platform.id],
    owner_user_id=99415,
    opts=rootly_opts,
)

schedule_rotation_data_platform = rootly.ScheduleRotation(
    "data-platform-rotation",
    active_all_week=False,
    active_days=["M", "T", "W", "R", "F"],
    # same_time applies active_time_attributes to every active day; custom
    # expects per-day ScheduleRotationActiveDay resources instead.
    active_time_type="same_time",
    active_time_attributes=[{"startTime": "09:00", "endTime": "17:00"}],
    name="Data Platform Rotation",
    position=1,
    schedule_id=schedule_data_platform_on_call.id,
    schedule_rotation_members=[
        {"memberId": "99415", "memberType": "User", "position": 1},
    ],
    schedule_rotationable_attributes={"handoff_day": "M", "handoff_time": "09:00"},
    schedule_rotationable_type="ScheduleWeeklyRotation",
    time_zone="America/New_York",
    opts=rootly_opts,
)

escalation_policy_data_platform = rootly.EscalationPolicy(
    "data-platform-escalation-policy",
    business_hours={
        "days": ["F", "M", "R", "T", "W"],
        "endTime": "17:00",
        "startTime": "09:00",
        "timeZone": "America/New_York",
    },
    description=(
        "Data platform alerts. Business hours only: anything arriving outside "
        "Mon-Fri 9am-5pm ET is held until the next business morning."
    ),
    group_ids=[team_data_platform.id],
    name="Data Platform Escalation Policy",
    repeat_count=3,
    # No `service_ids`, for the same reason as the Default policy: each
    # Service's `escalation_policy_id` owns the membership.
    opts=rootly_opts,
)

# Holds every urgency, not only Medium and Low as on the Default policy,
# because nothing on the data platform warrants a page outside business hours.
# re_evaluate replays held alerts through the paths below at 9am, when the
# rotation is active again.
escalation_path_data_platform_defer_off_hours = rootly.EscalationPath(
    "data-platform-defer-off-hours",
    name="Defer all data platform alerts outside business hours",
    escalation_policy_id=escalation_policy_data_platform.id,
    path_type="deferral",
    match_mode="match-all-rules",
    after_deferral_behavior="re_evaluate",
    rules=[OFF_HOURS_DEFERRAL_WINDOW],
    opts=rootly_opts,
)

# Same ladder as the Default policy: Medium and Low are Slack-visible in
# #devops-warnings and page nobody. High falls through to the default path.
escalation_path_data_platform_non_paging = rootly.EscalationPath(
    "data-platform-medium-low-urgency-slack-warnings",
    name="Medium and Low urgency to #devops-warnings",
    escalation_policy_id=escalation_policy_data_platform.id,
    path_type="escalation",
    match_mode="match-all-rules",
    notification_type="quiet",
    position=1,
    repeat=False,
    rules=[
        {
            "ruleType": "alert_urgency",
            "urgencyIds": [
                "fce5c971-6660-4ad9-90eb-e75122055f50",  # Medium
                "d7ed8e91-ffa9-4cc4-b524-729d14a4425b",  # Low
            ],
        },
    ],
    opts=rootly_opts,
)

escalation_level_data_platform_non_paging = rootly.EscalationLevel(
    "data-platform-medium-low-urgency-slack-warnings-escalation-level",
    escalation_policy_id=escalation_policy_data_platform.id,
    escalation_policy_path_id=escalation_path_data_platform_non_paging.id,
    position=1,
    notification_target_params=[
        {
            "type": "slack_channel",
            "id": "C0BK6BHUCDP",  # #devops-warnings
        },
    ],
    opts=rootly_opts,
)

# The two High urgency levels below have no escalation_policy_path_id, so they
# attach to the default path Rootly creates with the policy (as the CI/QA
# Slack Notifications level does). That path is not declared here.
escalation_level_data_platform_on_call = rootly.EscalationLevel(
    "data-platform-on-call-escalation-level",
    delay=15,
    escalation_policy_id=escalation_policy_data_platform.id,
    notification_target_params=[
        {
            "id": schedule_data_platform_on_call.id,
            "teamMembers": "all",
            "type": "schedule",
        },
        {
            "id": "GBDLJJX51",  # #devops-alerts
            "type": "slack_channel",
        },
    ],
    paging_strategy_configuration_schedule_strategy="on_call_only",
    paging_strategy_configuration_strategy="default",
    position=1,
    opts=rootly_opts,
)

# Unacknowledged after 15 minutes, a data platform page goes to whoever holds
# the Platform Engineering primary rotation. Deferral only applies when an
# alert arrives, so an escalation that starts shortly before 17:00 keeps
# running past it; nothing that arrives after 17:00 starts one.
escalation_level_data_platform_platform_engineering = rootly.EscalationLevel(
    "data-platform-platform-engineering-escalation-level",
    escalation_policy_id=escalation_policy_data_platform.id,
    notification_target_params=[
        {
            "id": "fad27d50-f0e4-4d21-9b6d-57eb2dec648b",  # Primary On Call Schedule
            "teamMembers": "all",
            "type": "schedule",
        },
    ],
    paging_strategy_configuration_schedule_strategy="on_call_only",
    paging_strategy_configuration_strategy="default",
    position=2,
    opts=rootly_opts,
)

# Production CloudWatch alarm names for the databases and caches behind the
# data platform, as listed by `aws cloudwatch describe-alarms` on 2026-09-18.
# The QA and CI instances are already demoted by CLOUDWATCH_NON_PROD_URGENCY_RULES.
DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES = [
    "ol-etl-db-production",  # Dagster
    "airbyte-db-production",
    "ol-superset-db-production",
    "superset-redis-data-production",
    "open-metadata-db-production",
    "jupyterhub-data-db-production",
]
DATA_PLATFORM_GRAFANA_CLUSTERS = ["data-production"]
# Same match as the Pingdom Service Route's Dagster and Airbyte rules, which
# reach the data platform policy through those two services.
DATA_PLATFORM_PINGDOM_CHECKS = ["Dagster", "Airbyte"]


def data_platform_route_rules(
    json_path: str, values: list[str], first_position: int
) -> list[dict[str, Any]]:
    """Build alert route rules that claim data platform alerts for its policy.

    Every alert route attached to a source evaluates independently, so an
    alert matching the Grafana Production Service Route also matches the
    Grafana Production Catch-All Route (live alert i8kCWC on 2026-09-10 lists
    both routes' fallback rules in `routing_rules`). Each of those routes needs
    these rules ahead of its fallback, or the fallback still hands the alert
    to the Default Escalation Policy and pages Platform Engineering.

    One rule per value, rather than one rule with several condition groups,
    because nothing in the provider documents whether condition groups are
    ANDed or ORed.

    :param json_path: The alert payload path to match against.
    :param values: Substrings that mark an alert as data platform.
    :param first_position: Route position of the first generated rule.
    :returns: Alert route rule dicts targeting the data platform policy.
    """
    return [
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": json_path,
                            "propertyFieldType": "payload",
                            "propertyFieldValue": value,
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": escalation_policy_data_platform.id,
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": False,
            "name": f"{value} to Data Platform Escalation Policy",
            "position": first_position + offset,
        }
        for offset, value in enumerate(values)
    ]


# Services imported from the existing Rootly account.
service_api_authentication = rootly.Service(
    "api-authentication",
    alerts_email_address="service-46529ebd894420307d1d29ba217f98c6@email.rootly.com",
    color="#FAEBB7",
    description="/api/v1/authentication",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="API - Authentication",
    position=1,
    public_description="Authentications API",
    opts=rootly_opts,
)

service_catchall = rootly.Service(
    "catchall",
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    alerts_email_address="service-2ff11b4f1f8db3ca31fd89b689d59e1e@email.rootly.com",
    color="#F4CFD1",
    description="A catch-all service for managing the bucket of on-call alerts",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="CatchAll",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=2,
    opts=rootly_opts,
)

# Created here rather than imported. Shared LLMOps storage behind Opik (and any
# future LLMOps tenant), so it is not named after one application: Opik's own
# service should list this one in its service_ids when it is created, the way
# the MIT Learn Postgres and Redis services list their webapps.
service_llmops_clickhouse = rootly.Service(
    "llmops-clickhouse",
    color="#F5D9C4",
    description="Shared ClickHouse cluster on data EKS (namespace clickhouse)",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    # Runs on data-production, so it pages the data platform on-call.
    escalation_policy_id=escalation_policy_data_platform.id,
    name="LLMOps - ClickHouse",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    opts=rootly_opts,
)

# Created here rather than imported, like LLMOps - ClickHouse above. The
# Grafana Production Service Route attributes every alert from
# grafana_alerting/metric_rules/starrocks.py to it through service="starrocks".
service_data_platform_starrocks = rootly.Service(
    "data-platform-starrocks",
    color="#D7F5E1",
    description="StarRocks lakehouse query engine on data EKS (namespace starrocks)",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id=escalation_policy_data_platform.id,
    name="Data Platform - StarRocks",
    owner_group_ids=[team_data_platform.id],
    opts=rootly_opts,
)

# Built in the Rootly UI and adopted here only to move them to the data
# platform policy. The Pingdom Service Route below attributes the Dagster and
# Airbyte checks to these two services.
service_dagster_webapp = rootly.Service(
    "dagster-webapp",
    alerts_email_address="service-b4bc3a3e665d3d52226883e3abbc3954@email.rootly.com",
    color="#D7F5E1",
    description="The Dagster data orchestration service",
    escalation_policy_id=escalation_policy_data_platform.id,
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="Dagster - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=36,
    opts=rootly_imported_service_opts("e7f7e16e-a7e7-4666-b779-96b33bbf402b"),
)

service_airbyte_webapp = rootly.Service(
    "airbyte-webapp",
    alerts_email_address="service-38f9c21c597849fe97a500144c67c90f@email.rootly.com",
    color="#D7F5E1",
    description="The Airbyte data integration service",
    escalation_policy_id=escalation_policy_data_platform.id,
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="Airbyte - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=35,
    opts=rootly_imported_service_opts("5281c3c5-eb5e-4b7f-9407-950570d66261"),
)

service_mit_learn_ai_celery = rootly.Service(
    "mit-learn-ai-celery",
    alerts_email_address="service-606c580534e94d6abeecf1c0ed65165f@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn AI - Celery",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=9,
    service_ids=["dfc02e84-e281-43a6-b340-0e7cadd62036"],
    opts=rootly_opts,
)

service_mit_learn_ai_django_webapp = rootly.Service(
    "mit-learn-ai-django-webapp",
    alerts_email_address="service-9aeba5fcc426230a11dcc5b8d39961b4@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn AI - Django - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=5,
    opts=rootly_opts,
)

service_mit_learn_ai_postgres = rootly.Service(
    "mit-learn-ai-postgres",
    alerts_email_address="service-772a22456d104f035fc94a5b4a746c1d@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn AI - Postgres",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=10,
    service_ids=[
        "964321a2-ebd8-46d4-bd9e-c582cb4e4e49",
        "dfc02e84-e281-43a6-b340-0e7cadd62036",
    ],
    opts=rootly_opts,
)

service_mit_learn_ai_redis = rootly.Service(
    "mit-learn-ai-redis",
    alerts_email_address="service-526b0e583f5aa081e180a59468bd1580@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn AI - Redis",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=11,
    service_ids=[
        "964321a2-ebd8-46d4-bd9e-c582cb4e4e49",
        "aefc0e95-1376-41f2-b102-335a186e9eb7",
        "dfc02e84-e281-43a6-b340-0e7cadd62036",
    ],
    opts=rootly_opts,
)

service_mit_learn_celery = rootly.Service(
    "mit-learn-celery",
    alerts_email_address="service-ccbf89b539067de95fdf152294530fbf@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Celery",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=7,
    service_ids=["c144023f-00c1-48dd-9e38-ad4c302207e3"],
    opts=rootly_opts,
)

service_mit_learn_django_webapp = rootly.Service(
    "mit-learn-django-webapp",
    alerts_email_address="service-fba68ba817b318d5191efbf049bca11e@email.rootly.com",
    color="#F4CFD1",
    description="The MIT Learn Django application",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Django - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=3,
    opts=rootly_opts,
)

service_mit_learn_keycloak_postgres = rootly.Service(
    "mit-learn-keycloak-postgres",
    alerts_email_address="service-4b2f20be31d75a8c423be121b62d614d@email.rootly.com",
    color="#D7F5E1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Keycloak - Postgres",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=28,
    service_ids=[
        "b2389961-09be-4167-a304-a2ee1ef9af1b",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
    ],
    opts=rootly_opts,
)

service_mit_learn_keycloak_webapp = rootly.Service(
    "mit-learn-keycloak-webapp",
    alerts_email_address="service-9ff6aa5af09428524710c20ee8d1cece@email.rootly.com",
    color="#D7E7F5",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Keycloak - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=27,
    service_ids=["c144023f-00c1-48dd-9e38-ad4c302207e3"],
    opts=rootly_opts,
)

service_mit_learn_nextjs = rootly.Service(
    "mit-learn-nextjs",
    alerts_email_address="service-46839f9ff9b65bd16a7ac5401b088fb7@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - NextJS",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=19,
    service_ids=[
        "70173c97-f29d-453f-93ea-da9321d5984d",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
    ],
    opts=rootly_opts,
)

service_mit_learn_opensearch = rootly.Service(
    "mit-learn-opensearch",
    alerts_email_address="service-3a22167842ef522229bfeb74564a50d6@email.rootly.com",
    color="#D7F5E1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - OpenSearch",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=22,
    service_ids=[
        "0e8c091d-274d-4687-bb70-d85c5600e90b",
        "70173c97-f29d-453f-93ea-da9321d5984d",
        "7b46658d-cd59-4c49-970b-9e9dc8998a7e",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
    ],
    opts=rootly_opts,
)

service_mit_learn_postgres = rootly.Service(
    "mit-learn-postgres",
    alerts_email_address="service-f3766418147ec6095a387e2ea02ed7f2@email.rootly.com",
    color="#D7F5E1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Postgres",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=21,
    service_ids=[
        "70173c97-f29d-453f-93ea-da9321d5984d",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
        "b2389961-09be-4167-a304-a2ee1ef9af1b",
        "0e8c091d-274d-4687-bb70-d85c5600e90b",
    ],
    opts=rootly_opts,
)

service_mit_learn_qdrant = rootly.Service(
    "mit-learn-qdrant",
    alerts_email_address="service-bd422ff284e0e642ee048b457f86747b@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Qdrant",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=23,
    service_ids=[
        "0e8c091d-274d-4687-bb70-d85c5600e90b",
        "7b46658d-cd59-4c49-970b-9e9dc8998a7e",
        "cdceaa06-6690-4351-a3af-dd36bfd6fb55",
        "b2389961-09be-4167-a304-a2ee1ef9af1b",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
        "70173c97-f29d-453f-93ea-da9321d5984d",
    ],
    opts=rootly_opts,
)

service_mit_learn_redis = rootly.Service(
    "mit-learn-redis",
    alerts_email_address="service-5d9b5ca0b9bbdd297fff043812cda66e@email.rootly.com",
    color="#D7F5E1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Redis",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=20,
    service_ids=[
        "70173c97-f29d-453f-93ea-da9321d5984d",
        "b2389961-09be-4167-a304-a2ee1ef9af1b",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
    ],
    opts=rootly_opts,
)

service_mit_learn_tika = rootly.Service(
    "mit-learn-tika",
    alerts_email_address="service-5764d4c722af08470090742e05deaa01@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MIT Learn - Tika",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=24,
    service_ids=[
        "0e8c091d-274d-4687-bb70-d85c5600e90b",
        "71bb3195-11a8-4a2d-b9b8-2b1dbbc5d6c2",
        "7b46658d-cd59-4c49-970b-9e9dc8998a7e",
        "b2389961-09be-4167-a304-a2ee1ef9af1b",
        "cdceaa06-6690-4351-a3af-dd36bfd6fb55",
        "c144023f-00c1-48dd-9e38-ad4c302207e3",
        "70173c97-f29d-453f-93ea-da9321d5984d",
    ],
    opts=rootly_opts,
)

service_mitx_online_django_webapp = rootly.Service(
    "mitx-online-django-webapp",
    alerts_email_address="service-10a5bd157dae81df817ed17527fe2d36@email.rootly.com",
    color="#F4CFD1",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Django - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=8,
    service_ids=[
        "db3e4db5-fa3f-4239-a0f4-aa558847df66",
        "ce09f262-1edf-475f-b145-3185d0da7241",
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
        "ffd3bdea-a4f6-4f4a-a12a-f59e71f29fe9",
        "24ef3748-0a12-4a55-9b4e-5eb94a08fe03",
        "24abd4d9-4aac-4ea0-afc6-eb2106cc52fd",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_cms_celery = rootly.Service(
    "mitx-online-open-edx-cms-celery",
    alerts_email_address="service-53ee1830012990a204a01724c4f81b5c@email.rootly.com",
    color="#F4CFD1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - CMS - Celery",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=14,
    service_ids=[
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "db3e4db5-fa3f-4239-a0f4-aa558847df66",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_cms_webapp = rootly.Service(
    "mitx-online-open-edx-cms-webapp",
    alerts_email_address="service-0551387dc9834f25ebb34acab92b139d@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - CMS - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=13,
    service_ids=[
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_lms_celery = rootly.Service(
    "mitx-online-open-edx-lms-celery",
    alerts_email_address="service-abdaa93edf00bf6e886c74e6747429d4@email.rootly.com",
    color="#FAEBB7",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - LMS - Celery",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=12,
    service_ids=["6ee39557-47af-40e9-a4f7-eccee9406ecf"],
    opts=rootly_opts,
)

service_mitx_online_open_edx_lms_webapp = rootly.Service(
    "mitx-online-open-edx-lms-webapp",
    alerts_email_address="service-f086a5a4ac28330542b82a8ad7f918a8@email.rootly.com",
    color="#F5D9C4",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - LMS - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=4,
    opts=rootly_opts,
)

service_mitx_online_open_edx_mongodb = rootly.Service(
    "mitx-online-open-edx-mongodb",
    alerts_email_address="service-6d7fba2ed41bb7047b8b1bf89daf76be@email.rootly.com",
    color="#D7E7F5",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - MongoDB",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=16,
    service_ids=[
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
        "ce09f262-1edf-475f-b145-3185d0da7241",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_mysql = rootly.Service(
    "mitx-online-open-edx-mysql",
    alerts_email_address="service-a012b7c2355686c237dc928922ebec65@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - MySQL",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=15,
    service_ids=[
        "ce09f262-1edf-475f-b145-3185d0da7241",
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_opensearch = rootly.Service(
    "mitx-online-open-edx-opensearch",
    alerts_email_address="service-a31f2a70d7ddde0f01ead0513886d960@email.rootly.com",
    color="#F4CFD1",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - OpenSearch",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=18,
    service_ids=[
        "db3e4db5-fa3f-4239-a0f4-aa558847df66",
        "ce09f262-1edf-475f-b145-3185d0da7241",
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
        "ffd3bdea-a4f6-4f4a-a12a-f59e71f29fe9",
        "24ef3748-0a12-4a55-9b4e-5eb94a08fe03",
        "24abd4d9-4aac-4ea0-afc6-eb2106cc52fd",
    ],
    opts=rootly_opts,
)

service_mitx_online_open_edx_redis = rootly.Service(
    "mitx-online-open-edx-redis",
    alerts_email_address="service-7fed2569a32ff298e909307fcc3924d6@email.rootly.com",
    color="#F4CFD1",
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="MITx Online - Open edX - Redis",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=17,
    service_ids=[
        "ce09f262-1edf-475f-b145-3185d0da7241",
        "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
        "145db75f-c893-444b-9564-85ff41d42c6a",
        "6ee39557-47af-40e9-a4f7-eccee9406ecf",
        "db3e4db5-fa3f-4239-a0f4-aa558847df66",
    ],
    opts=rootly_opts,
)

service_odl_video_celery = rootly.Service(
    "odl-video-celery",
    alerts_email_address="service-471e6eae485ad11c9f8694514de6a705@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="ODL Video - Celery",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=25,
    service_ids=["defb1faa-e8a4-4fe5-8f03-4103667592f1"],
    opts=rootly_opts,
)

service_odl_video_django_webapp = rootly.Service(
    "odl-video-django-webapp",
    alerts_email_address="service-82522ca1f511fd7ee7c6a374277bc515@email.rootly.com",
    color="#D7E7F5",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    escalation_policy_id="96629210-cc41-4e57-b059-b182a0f01c5b",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="ODL Video - Django - Webapp",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=6,
    opts=rootly_opts,
)

service_odl_video_postgres = rootly.Service(
    "odl-video-postgres",
    alerts_email_address="service-882cdae62ccfa4770890b84e053f85c7@email.rootly.com",
    color="#F5D9C4",
    environment_ids=["afe3e34e-62e7-4534-bb4c-de57d24e6a59"],
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="ODL Video - Postgres",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    position=26,
    service_ids=[
        "9fc1b049-d60c-4a4c-b5d9-95ea8db3aae8",
        "defb1faa-e8a4-4fe5-8f03-4103667592f1",
    ],
    opts=rootly_opts,
)

service_ui_user_profile_block = rootly.Service(
    "ui-user-profile-block",
    alerts_email_address="service-8b603ff24154ed2fb90e11bd19982ad2@email.rootly.com",
    color="#D7E7F5",
    description="Displays user details.",
    github_repository_branch="master",
    gitlab_repository_branch="master",
    name="UI - User Profile Block",
    position=1,
    public_description="User Profile UI Block",
    opts=rootly_opts,
)

# Dashboards and panels imported from Rootly.
dashboard_on_call_metrics = rootly.Dashboard(
    "on-call-metrics",
    name="On-Call Metrics",
    owner="team",
    opts=rootly_opts,
)

dashboard_overview = rootly.Dashboard(
    "overview",
    name="Overview",
    owner="team",
    opts=rootly_opts,
)

dashboard_workload = rootly.Dashboard(
    "workload",
    name="Workload",
    owner="team",
    opts=rootly_opts,
)

dashboard_panel_acknowledge_rate = rootly.DashboardPanel(
    "acknowledge-rate",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Acknowledge Rate",
    params={
        "datasets": [
            {
                "aggregate": {"key": "acknowledge_rate", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "name": "Acknowledge Rate",
            }
        ],
        "description": "Percentage of alerts acknowledged",
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 5},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_escalation_policy = rootly.DashboardPanel(
    "alerts-by-escalation-policy",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Escalation Policy",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "escalation_policies",
            }
        ],
        "display": "pie_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 6, "y": 14},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_responder = rootly.DashboardPanel(
    "alerts-by-responder",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Responder",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "responders",
            }
        ],
        "display": "pie_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 0, "y": 11},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_service = rootly.DashboardPanel(
    "alerts-by-service",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Service",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "services",
            }
        ],
        "display": "line_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 0, "y": 17},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_service_1 = rootly.DashboardPanel(
    "alerts-by-service-1",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Service",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "services",
            }
        ],
        "display": "pie_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 6, "y": 17},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_source = rootly.DashboardPanel(
    "alerts-by-source",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Source",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "source",
                "name": "Alerts",
            }
        ],
        "display": "line_chart",
        "legend": {"groups": "all"},
    },
    position={"h": 3, "w": 6, "x": 0, "y": 8},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_source_1 = rootly.DashboardPanel(
    "alerts-by-source-1",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Source",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "source",
                "name": "Alerts",
            }
        ],
        "display": "pie_chart",
        "legend": {"groups": "all"},
    },
    position={"h": 3, "w": 6, "x": 6, "y": 8},
    opts=rootly_opts,
)

dashboard_panel_alerts_by_urgency = rootly.DashboardPanel(
    "alerts-by-urgency",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Alerts by Urgency",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "alert_urgency",
                "name": "Alerts",
            }
        ],
        "display": "line_chart",
        "legend": {"groups": "all"},
    },
    position={"h": 3, "w": 6, "x": 0, "y": 14},
    opts=rootly_opts,
)

dashboard_panel_hours_worked_by_incident_using_resolution_time = rootly.DashboardPanel(
    "hours-worked-by-incident-using-resolution-time",
    dashboard_id="67d27f53-e6f4-4720-8575-ae60f78bbb8f",
    name="Hours Worked by Incident (Using resolution time)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "hours_worked_until_resolved", "operation": "sum"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "table",
    },
    position={"h": 6, "w": 6, "x": 0, "y": 4},
    opts=rootly_opts,
)

dashboard_panel_hours_worked_by_user_using_resolution_time = rootly.DashboardPanel(
    "hours-worked-by-user-using-resolution-time",
    dashboard_id="67d27f53-e6f4-4720-8575-ae60f78bbb8f",
    name="Hours Worked by User (Using resolution time)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "hours_worked_until_resolved", "operation": "sum"},
                "collection": "users",
            }
        ],
        "display": "table",
    },
    position={"h": 6, "w": 6, "x": 6, "y": 4},
    opts=rootly_opts,
)

dashboard_panel_hours_worked_using_resolution_time = rootly.DashboardPanel(
    "hours-worked-using-resolution-time",
    dashboard_id="67d27f53-e6f4-4720-8575-ae60f78bbb8f",
    name="Hours Worked (Using resolution time)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "hours_worked_until_resolved", "operation": "sum"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "column_chart",
    },
    position={"h": 4, "w": 12, "x": 0, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_incident_retrospectives_cause = rootly.DashboardPanel(
    "incident-retrospectives-cause",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incident Retrospectives/Cause",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incident_post_mortems",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "causes",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 18},
    opts=rootly_opts,
)

dashboard_panel_incident_retrospectives_cause_1 = rootly.DashboardPanel(
    "incident-retrospectives-cause-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incident Retrospectives/Cause",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incident_post_mortems",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "causes",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 18},
    opts=rootly_opts,
)

dashboard_panel_incidents_environment = rootly.DashboardPanel(
    "incidents-environment",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Environment",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "environments",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 6},
    opts=rootly_opts,
)

dashboard_panel_incidents_environment_1 = rootly.DashboardPanel(
    "incidents-environment-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Environment",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "environments",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 6},
    opts=rootly_opts,
)

dashboard_panel_incidents_functionality = rootly.DashboardPanel(
    "incidents-functionality",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Functionality",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "functionalities",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 12},
    opts=rootly_opts,
)

dashboard_panel_incidents_functionality_1 = rootly.DashboardPanel(
    "incidents-functionality-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Functionality",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "functionalities",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 12},
    opts=rootly_opts,
)

dashboard_panel_incidents_service = rootly.DashboardPanel(
    "incidents-service",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Service",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "services",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 9},
    opts=rootly_opts,
)

dashboard_panel_incidents_service_1 = rootly.DashboardPanel(
    "incidents-service-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Service",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "services",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 9},
    opts=rootly_opts,
)

dashboard_panel_incidents_severity = rootly.DashboardPanel(
    "incidents-severity",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Severity",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "severity",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 3},
    opts=rootly_opts,
)

dashboard_panel_incidents_severity_1 = rootly.DashboardPanel(
    "incidents-severity-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Severity",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "severity",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 3},
    opts=rootly_opts,
)

dashboard_panel_incidents_type = rootly.DashboardPanel(
    "incidents-type",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Type",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "incident_types",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 15},
    opts=rootly_opts,
)

dashboard_panel_incidents_type_1 = rootly.DashboardPanel(
    "incidents-type-1",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="Incidents/Type",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
                "groupBy": "incident_types",
            }
        ],
        "display": "pie_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 15},
    opts=rootly_opts,
)

dashboard_panel_mean_time_between_failure = rootly.DashboardPanel(
    "mean-time-between-failure",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Mean Time between Failure",
    params={
        "datasets": [
            {
                "aggregate": {"key": "time_between_failure", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
            }
        ],
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 5},
    opts=rootly_opts,
)

dashboard_panel_mean_time_to_acknowledge = rootly.DashboardPanel(
    "mean-time-to-acknowledge",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Mean Time to Acknowledge",
    params={
        "datasets": [
            {
                "aggregate": {"key": "acknowledge_time", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
            }
        ],
        "display": "line_chart",
    },
    position={"h": 2, "w": 4, "x": 4, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_mean_time_to_resolve = rootly.DashboardPanel(
    "mean-time-to-resolve",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Mean Time to Resolve",
    params={
        "datasets": [
            {
                "aggregate": {"key": "resolution_time", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "name": "MTTR",
            }
        ],
        "display": "line_chart",
    },
    position={"h": 2, "w": 4, "x": 8, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_mtta_by_responder = rootly.DashboardPanel(
    "mtta-by-responder",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="MTTA by Responder",
    params={
        "datasets": [
            {
                "aggregate": {"key": "acknowledge_time", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "responders",
            }
        ],
        "display": "line_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 0, "y": 2},
    opts=rootly_opts,
)

dashboard_panel_mtta_mean_time_to_acknowledge = rootly.DashboardPanel(
    "mtta-mean-time-to-acknowledge",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="MTTA (Mean Time To Acknowledge)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "acknowledge_time", "operation": "average"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 2, "w": 3, "x": 3, "y": 1},
    opts=rootly_opts,
)

dashboard_panel_mttd_mean_time_to_detection = rootly.DashboardPanel(
    "mttd-mean-time-to-detection",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="MTTD (Mean Time To Detection)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "detection_time", "operation": "average"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 2, "w": 3, "x": 0, "y": 1},
    opts=rootly_opts,
)

dashboard_panel_mttm_mean_time_to_mitigation = rootly.DashboardPanel(
    "mttm-mean-time-to-mitigation",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="MTTM (Mean Time To Mitigation)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "mitigation_time", "operation": "average"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 2, "w": 3, "x": 6, "y": 1},
    opts=rootly_opts,
)

dashboard_panel_mttr_by_service = rootly.DashboardPanel(
    "mttr-by-service",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="MTTR by Service",
    params={
        "datasets": [
            {
                "aggregate": {"key": "resolution_time", "operation": "average"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "services",
            }
        ],
        "display": "line_chart",
        "legend": {"groups": "charted"},
    },
    position={"h": 3, "w": 6, "x": 6, "y": 2},
    opts=rootly_opts,
)

dashboard_panel_mttr_mean_time_to_resolution = rootly.DashboardPanel(
    "mttr-mean-time-to-resolution",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="MTTR (Mean Time To Resolution)",
    params={
        "datasets": [
            {
                "aggregate": {"key": "resolution_time", "operation": "average"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 2, "w": 3, "x": 9, "y": 1},
    opts=rootly_opts,
)

dashboard_panel_of_action_items = rootly.DashboardPanel(
    "of-action-items",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="# of Action Items",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incident_action_items",
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 1, "w": 4, "x": 8, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_of_incidents = rootly.DashboardPanel(
    "of-incidents",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="# of Incidents",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incidents",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 1, "w": 4, "x": 0, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_of_retrospectives = rootly.DashboardPanel(
    "of-retrospectives",
    dashboard_id="cfc059e2-f735-4527-bc9b-d1a2661c0870",
    name="# of Retrospectives",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "incident_post_mortems",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "and",
                                "value": "normal",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "normal_sub",
                            },
                            {
                                "condition": "=",
                                "key": "incidents.kind",
                                "operation": "or",
                                "value": "backfilled",
                            },
                        ],
                    }
                ],
            }
        ],
        "display": "aggregate_value",
    },
    position={"h": 1, "w": 4, "x": 4, "y": 0},
    opts=rootly_opts,
)

dashboard_panel_response_effort = rootly.DashboardPanel(
    "response-effort",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Response Effort",
    params={
        "datasets": [
            {
                "aggregate": {"key": "resolve_time", "operation": "sum"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [
                            {
                                "condition": "=",
                                "key": "status",
                                "operation": "and",
                                "value": "resolved",
                            }
                        ],
                    }
                ],
                "name": "Response Effort",
            }
        ],
        "description": "Sum of time between acknowledge and resolve.",
        "display": "line_chart",
    },
    position={"h": 3, "w": 6, "x": 6, "y": 11},
    opts=rootly_opts,
)

dashboard_panel_signal_noise_ratio = rootly.DashboardPanel(
    "signal-noise-ratio",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Signal:Noise Ratio",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
                "groupBy": "noise",
            }
        ],
        "description": "Percentage of Alerts marked as noisy",
        "display": "stacked_column_chart",
    },
    position={"h": 3, "w": 6, "x": 0, "y": 20},
    opts=rootly_opts,
)

dashboard_panel_total_alerts = rootly.DashboardPanel(
    "total-alerts",
    dashboard_id="e09aa511-706e-44ad-8210-1faf028cf852",
    name="Total Alerts",
    params={
        "datasets": [
            {
                "aggregate": {"key": "results", "operation": "count"},
                "collection": "alerts",
                "filters": [
                    {
                        "operation": "and",
                        "rules": [{"condition": "=", "operation": "and"}],
                    }
                ],
            }
        ],
        "display": "line_chart",
    },
    position={"h": 2, "w": 4, "x": 0, "y": 0},
    opts=rootly_opts,
)

# Incident permission sets imported from Rootly.
incident_permission_set_default = rootly.IncidentPermissionSet(
    "default",
    name="Default",
    private_incident_permissions=["create", "read", "update", "delete"],
    public_incident_permissions=["create", "read", "update", "delete"],
    opts=rootly_opts,
)

incident_permission_set_observer = rootly.IncidentPermissionSet(
    "observer",
    name="Observer",
    private_incident_permissions=["read"],
    public_incident_permissions=["read", "create"],
    opts=rootly_opts,
)

incident_permission_set_resource_afdf01e7_26ef_4cae_a087_84d212256291 = (
    rootly.IncidentPermissionSetResource(
        "afdf01e7-26ef-4cae-a087-84d212256291",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="eeba07e9-98b6-4bbe-a866-012f6fc54a10",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_b64b85b2_6e6f_4617_8012_afb3eb91f8fe = (
    rootly.IncidentPermissionSetResource(
        "b64b85b2-6e6f-4617-8012-afb3eb91f8fe",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        resource_id="88ca4512-75c5-4412-8382-ef27f2173965",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_c36bc1d5_f81b_46a5_9ef1_49526fc77afe = (
    rootly.IncidentPermissionSetResource(
        "c36bc1d5-f81b-46a5-9ef1-49526fc77afe",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        private=True,
        resource_id="87ffaafa-f750-4665-acb2-7282bc928bd2",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_cc047142_e1a7_4209_b6c1_b0593e4b4e0e = (
    rootly.IncidentPermissionSetResource(
        "cc047142-e1a7-4209-b6c1-b0593e4b4e0e",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="53c5f099-4bbe-48e2-b2ac-e609ab432ca3",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_cc28a686_47ca_4558_a75c_415eba832c2b = (
    rootly.IncidentPermissionSetResource(
        "cc28a686-47ca-4558-a75c-415eba832c2b",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="3475fc87-b702-4808-9484-abf6f3a667c4",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_e0de8394_a8ab_4f92_9cfb_b14820450221 = (
    rootly.IncidentPermissionSetResource(
        "e0de8394-a8ab-4f92-9cfb-b14820450221",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        private=True,
        resource_id="f06a2a05-863b-4463-903d-aa3f1df925b3",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_e7deb99d_c2aa_445c_8e51_3d0c3238ed2b = (
    rootly.IncidentPermissionSetResource(
        "e7deb99d-c2aa-445c-8e51-3d0c3238ed2b",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="3475fc87-b702-4808-9484-abf6f3a667c4",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_ef305fd4_a1b1_4c72_9a5b_9e8c7240088c = (
    rootly.IncidentPermissionSetResource(
        "ef305fd4-a1b1-4c72-9a5b-9e8c7240088c",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        private=True,
        resource_id="88ca4512-75c5-4412-8382-ef27f2173965",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_f387a7d4_51b0_4c27_a192_f10ed3deed9b = (
    rootly.IncidentPermissionSetResource(
        "f387a7d4-51b0-4c27-a192-f10ed3deed9b",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        resource_id="7e6e22f4-01d5-4cb0-9559-cf59175bac99",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_f63876c7_40b6_41fd_a1e8_6bbae069d393 = (
    rootly.IncidentPermissionSetResource(
        "f63876c7-40b6-41fd-a1e8-6bbae069d393",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="0441a067-a6ca-449b-9a66-2210c125891c",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_f8a9b4ea_e2de_4141_bfb4_e85dd771854b = (
    rootly.IncidentPermissionSetResource(
        "f8a9b4ea-e2de-4141-bfb4-e85dd771854b",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="7b8a3624-510d-4b02-8db4-a737d033b589",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_fd4fe72a_077c_4a48_a991_7cc2f0820e6a = (
    rootly.IncidentPermissionSetResource(
        "fd4fe72a-077c-4a48-a991-7cc2f0820e6a",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="0b70d00c-d079-42ee-ae16-d81bffcb8277",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_fefcddc6_33b3_4b44_9dc2_143b1a514527 = (
    rootly.IncidentPermissionSetResource(
        "fefcddc6-33b3-4b44-9dc2-143b1a514527",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="0441a067-a6ca-449b-9a66-2210c125891c",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_00fc317d_bcad_487c_89f1_59c2a7c76f3f = (
    rootly.IncidentPermissionSetResource(
        "r-00fc317d-bcad-487c-89f1-59c2a7c76f3f",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        private=True,
        resource_id="d5f0e34d-64af-4b18-86a1-1980b7eef645",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_2e3ba214_b247_4ec0_862f_51cf40e3eed9 = (
    rootly.IncidentPermissionSetResource(
        "r-2e3ba214-b247-4ec0-862f-51cf40e3eed9",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        private=True,
        resource_id="5beef0a2-a476-478d-9fb4-36d946dcc9a1",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_39a8dc3e_0261_4a74_b2c1_9c03955cc1b9 = (
    rootly.IncidentPermissionSetResource(
        "r-39a8dc3e-0261-4a74-b2c1-9c03955cc1b9",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        resource_id="87ffaafa-f750-4665-acb2-7282bc928bd2",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_43e916e1_e447_433c_9f54_b5c312b48208 = (
    rootly.IncidentPermissionSetResource(
        "r-43e916e1-e447-433c-9f54-b5c312b48208",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        resource_id="5beef0a2-a476-478d-9fb4-36d946dcc9a1",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_451d158b_ea57_49ec_8bba_6ff2b9b9d2a0 = (
    rootly.IncidentPermissionSetResource(
        "r-451d158b-ea57-49ec-8bba-6ff2b9b9d2a0",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        resource_id="d5f0e34d-64af-4b18-86a1-1980b7eef645",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_4c11aad7_e06e_4026_9ba6_c8a7967ebe16 = (
    rootly.IncidentPermissionSetResource(
        "r-4c11aad7-e06e-4026-9ba6-c8a7967ebe16",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="eeba07e9-98b6-4bbe-a866-012f6fc54a10",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_4f5dd2ac_5b61_45fa_8258_8c44275797a2 = (
    rootly.IncidentPermissionSetResource(
        "r-4f5dd2ac-5b61-45fa-8258-8c44275797a2",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        private=True,
        resource_id="7e6e22f4-01d5-4cb0-9559-cf59175bac99",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_53150946_143c_4437_aabe_a6d92a56b97c = (
    rootly.IncidentPermissionSetResource(
        "r-53150946-143c-4437-aabe-a6d92a56b97c",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="severities",
        resource_id="f06a2a05-863b-4463-903d-aa3f1df925b3",
        resource_type="Severity",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_61e70b52_9657_40c6_afb4_25273cccdc69 = (
    rootly.IncidentPermissionSetResource(
        "r-61e70b52-9657-40c6-afb4-25273cccdc69",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="7b8a3624-510d-4b02-8db4-a737d033b589",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_631f215f_ffb6_426a_9552_cad42bed759b = (
    rootly.IncidentPermissionSetResource(
        "r-631f215f-ffb6-426a-9552-cad42bed759b",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        resource_id="0b70d00c-d079-42ee-ae16-d81bffcb8277",
        resource_type="Status",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_69c58cb0_32ea_4232_810d_0d09aae2cbc6 = (
    rootly.IncidentPermissionSetResource(
        "r-69c58cb0-32ea-4232-810d-0d09aae2cbc6",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        resource_id="4d8dbfd1-7c8d-4a16-a7e8-4b9f609a87cc",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_6a5aed55_1e51_4fbf_a7b7_dfa89095641c = (
    rootly.IncidentPermissionSetResource(
        "r-6a5aed55-1e51-4fbf-a7b7-dfa89095641c",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="sub_statuses",
        private=True,
        resource_id="4d8dbfd1-7c8d-4a16-a7e8-4b9f609a87cc",
        resource_type="SubStatus",
        opts=rootly_opts,
    )
)

incident_permission_set_resource_r_71be0d05_7cae_48af_a2d6_f8eb1dae6570 = (
    rootly.IncidentPermissionSetResource(
        "r-71be0d05-7cae-48af-a2d6-f8eb1dae6570",
        incident_permission_set_id="3bc47de8-5079-4110-8e47-c7ff58f109d9",
        kind="statuses",
        private=True,
        resource_id="53c5f099-4bbe-48e2-b2ac-e609ab432ca3",
        resource_type="Status",
        opts=rootly_opts,
    )
)

sev3 = rootly.Severity(
    "sev3",
    color="#7748F6",
    description=(
        "A minor inconvenience to customers with a workaround available "
        "(e.g. display bug)"
    ),
    name="P4",
    position=4,
    severity="low",
    opts=rootly_opts,
)

# Alert sources and routes imported from Rootly.
alerts_source_cloudwatch_critical = rootly.AlertsSource(
    "cloudwatch-critical",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {"alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6"},
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_source_urgency_rules_attributes=[
        *CLOUDWATCH_NON_PROD_URGENCY_RULES,
        *CLOUDWATCH_DAGSTER_DB_URGENCY_RULES,
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    deduplicate_alerts_by_key=True,
    deduplication_key_kind="payload",
    deduplication_key_path="$.Message.AlarmArn",
    name="Cloudwatch - Critical",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    secret=Output.secret(rootly_secrets["alert_source_secrets"]["cloudwatch_critical"]),
    source_type="cloud_watch",
    status="setup_incomplete",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/cloud_watch_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

alerts_source_cloudwatch_warning = rootly.AlertsSource(
    "cloudwatch-warning",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {"alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6"},
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_source_urgency_rules_attributes=[
        *CLOUDWATCH_NON_PROD_URGENCY_RULES,
        *CLOUDWATCH_DAGSTER_DB_URGENCY_RULES,
        *CLOUDWATCH_GUARDDUTY_URGENCY_RULES,
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    deduplicate_alerts_by_key=False,
    deduplication_key_kind="payload",
    name="Cloudwatch - Warning",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    secret=Output.secret(rootly_secrets["alert_source_secrets"]["cloudwatch_warning"]),
    source_type="cloud_watch",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/cloud_watch_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

# Inert. Fed only by the three MIT Learn synthetic monitoring rules, via a
# `notification_settings.receiver="Rootly"` override pointing at a UI-created
# contact point (eel3rjpiwahoge) that bypassed the policy tree. PR #5400 removed
# that override, so nothing has delivered here since, and that contact point no
# longer exists in production. Its "Grafana Service Route" has been deleted, so
# this source has no route at all. Kept rather than destroyed -- deleting the source
# discards its webhook secret, and the field-mapping attributes below are the
# only worked example of a grafana-type source in this file. Do not point
# anything at it without giving it a route again.
alerts_source_grafana = rootly.AlertsSource(
    "grafana",
    # Listed in the order the API returns them, which is not the order most
    # other sources use; any other order plans an update rewriting all three.
    alert_source_fields_attributes=[
        {
            "alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6",
            "templateBody": "{{ alert.description }}",
        },
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
        {
            "alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834",
            "templateBody": "{{ alert.data.title }}",
        },
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    deduplication_key_kind="payload",
    name="Grafana",
    secret=Output.secret(rootly_secrets["alert_source_secrets"]["grafana"]),
    source_type="grafana",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/grafana_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

alerts_source_grafana_prometheus_ci = rootly.AlertsSource(
    "grafana-prometheus-ci",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {"alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6"},
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    # Deliberately left at High, not Low. Demoting to Low is unsafe as a
    # belt-and-braces fallback here: on the Default Escalation Policy's Low
    # Urgency path (notification_type=quiet), at least one on-call
    # engineer's personal notification rules have quiet/audible inverted --
    # quiet triggers an immediate phone call where audible does not. If
    # W0's route rule (see the AlertRoute below) is ever disabled, CI
    # alerts falling through to the Default Escalation Policy at Low would
    # page that person harder than the current High/audible setting does.
    # Fix the inverted per-user rule first, or route-fix instead of
    # urgency-demote, before changing this. See
    # tk-make-severity-mean-something-split-warning-criti-27f976.
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    # Keyed on groupKey for the reason given on the QA source below.
    deduplicate_alerts_by_key=True,
    deduplication_key_kind="payload",
    deduplication_key_path="$.groupKey",
    name="Grafana Prometheus - CI",
    secret=Output.secret(
        rootly_secrets["alert_source_secrets"]["grafana_prometheus_ci"]
    ),
    source_type="alertmanager",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/alertmanager_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

alerts_source_grafana_prometheus_production = rootly.AlertsSource(
    "grafana-prometheus-production",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {"alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6"},
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_source_urgency_rules_attributes=[
        {
            "alertUrgencyId": "d7ed8e91-ffa9-4cc4-b524-729d14a4425b",
            "jsonPath": "$.commonLabels.severity",
            "kind": "payload",
            "operator": "is",
            "value": "warning",
        },
        # StarRocks is tiered `notify` (docs/plans/rootly-label-routing-
        # implementation-spec.md §1.2): its production Criticals post to
        # #devops-warnings through the data platform policy's Medium path and
        # page nobody. Its warnings are Low by the rule above, which that
        # policy also sends only to #devops-warnings, so the two rules agree
        # whichever Rootly applies to a StarRocks warning.
        {
            "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
            "jsonPath": "$.commonLabels.service",
            "kind": "payload",
            "operator": "is",
            "value": "starrocks",
        },
        {
            "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
            "conditionableId": "39b50c54-efa8-47fc-acc6-90f1455a8834",
            "conditionableType": "AlertField",
            "kind": "alert_field",
            "operator": "is",
            "value": "DiskUsageCritical",
        },
        # Self-healing / no-runway-required alerts: labeled severity=critical
        # in Grafana because the underlying condition genuinely is critical
        # to notice, but demoted to Medium urgency here (same tier as
        # DiskUsageCritical above) since none of these need someone paged at
        # 3am -- Kubernetes is usually already retrying/rescheduling, or
        # there's hours/days of runway before real user impact.
        *[
            {
                "alertUrgencyId": "fce5c971-6660-4ad9-90eb-e75122055f50",
                "jsonPath": "$.commonLabels.alertname",
                "kind": "payload",
                "operator": "is",
                "value": alertname,
            }
            for alertname in [
                "PodCrashLoopingCritical",
                "PodOOMKilledCritical",
                "CeleryBeatPodRestartsCritical",
                "DaemonsetReplicasMissingCritical",
                "StatefulSetReplicasMissingCritical",
                # Renamed from KubernetesJobFailedCritical: the Grafana notification
                # policy silences `alertname =~ "Kube.*"` above the severity routes,
                # so under the old name it was never delivered here at all. This
                # matcher must track that rename or production job failures bypass
                # the demotion below and page at the source's default urgency.
                "WorkloadJobFailedCritical",
                # A CronJob that has not succeeded in 6h/15d is behind, not on fire:
                # by the time either fires the schedule has already been missed for
                # hours or weeks, so there is nothing a 3am page buys.
                "ScheduledJobStaleFastCritical",
                "ScheduledJobStaleSlowCritical",
                "CertManagerClusterIssuerNotReadyProduction",
                "CertManagerCertificateNotReadyProduction",
                "CertManagerCertificateRenewalOverdueProduction",
                "CertManagerChallengePresentationFailureProduction",
                "OCWStudioContentSyncInvalidPasswordProd",
                "HPAAtMaxReplicasCritical",
            ]
        ],
        # No Dagster demotion. Dagster criticals paged Platform Engineering
        # overnight on 2026-09-10 and were demoted to Medium for it; they now
        # route to the Data Platform Escalation Policy, which defers everything
        # outside business hours, so they keep High and page the data platform
        # on-call during the day.
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    # Keyed on groupKey for the reason given on the QA source below.
    deduplicate_alerts_by_key=True,
    deduplication_key_kind="payload",
    deduplication_key_path="$.groupKey",
    name="Grafana Prometheus - Production",
    secret=Output.secret(
        rootly_secrets["alert_source_secrets"]["grafana_prometheus_production"]
    ),
    source_type="alertmanager",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/alertmanager_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

alerts_source_grafana_prometheus_qa = rootly.AlertsSource(
    "grafana-prometheus-qa",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {"alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6"},
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_urgency_id="fce5c971-6660-4ad9-90eb-e75122055f50",
    # Without a key, Rootly drops a re-sent notification only when the payload
    # is unchanged, so a long-firing group mints a new alert whenever anything
    # in it moves: a member joins, a value changes, or Grafana Cloud ships a new
    # build (appVersion). 172 of 385 QA alerts from 2026-09-01 to 10-01 were
    # opened while one for the same groupKey was still open. groupKey is
    # Alertmanager's identity for a notification group and stays fixed through
    # all of that, though an edit to the notification policy's routes or
    # group_bies does change it for groups already open. The CloudWatch
    # reasoning above runs the other way here: this source's native external
    # ID is the alertname, which is coarser than groupKey, not finer. A resolved
    # payload still closes the keyed alert, and a multi-member group stays open
    # until its last member clears. Alerts already open when the key was
    # switched on were not resolved afterwards in QA: close those by hand.
    # See tk-rootly-mints-a-new-alert-on-each-alertmanager-re-c6e1a7.
    deduplicate_alerts_by_key=True,
    deduplication_key_kind="payload",
    deduplication_key_path="$.groupKey",
    name="Grafana Prometheus - QA",
    secret=Output.secret(
        rootly_secrets["alert_source_secrets"]["grafana_prometheus_qa"]
    ),
    source_type="alertmanager",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/alertmanager_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

# As of 2026-07-22 (when this was added), CI/QA alerts had no effective
# routing to any Slack-visible destination (confirmed against the live
# Rootly account), unlike Production, which has two catch-all routes -- so
# they weren't cluttering #devops-alerts, but were most likely not reaching
# Slack anywhere either. This adds a real route for both, additive alongside
# whatever else (if anything) exists per source, per Rootly's own guidance:
# alerts fan out across every route connected to their source, so adding a
# second route here doesn't disturb any other existing routing.
#
# That route's fallback rule then shipped disabled until 2026-08-18 -- see
# the AlertRoute resources below -- so the "no effective routing" gap
# persisted well past this comment being written. It's closed now.
#
# Per Rootly support: the recommended way to target a Slack channel is via an
# EscalationPolicy whose level notifies the channel directly (as opposed to
# a Workflow, which isn't ideal for this since you can't ack/resolve through
# it, or a per-Service announcement setting). This policy is intentionally
# minimal -- one level, no schedule, no paging -- since CI/QA alerts should
# be visible in Slack, not page anyone. The one exception, QA total outages,
# pages through the QA Outages policies below.
escalation_policy_ci_qa_slack_notifications = rootly.EscalationPolicy(
    "ci-qa-slack-notifications-escalation-policy",
    name="CI/QA Slack Notifications",
    description=(
        "Posts CI/QA Grafana alerts to #devops-warnings for visibility. "
        "Not intended to page anyone -- see the single Slack-channel level."
    ),
    group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    repeat_count=1,
    opts=rootly_opts,
)

escalation_level_ci_qa_slack_notifications = rootly.EscalationLevel(
    "ci-qa-slack-notifications-escalation-level",
    escalation_policy_id=escalation_policy_ci_qa_slack_notifications.id,
    position=1,
    notification_target_params=[
        {
            "type": "slack_channel",
            "id": "C0BK6BHUCDP",  # #devops-warnings
        },
    ],
    opts=rootly_opts,
)


def mitx_qa_elasticache_route_rule(position: int) -> dict[str, Any]:
    """Build the alert route rule that sends mitx-qa ElastiCache alarms to Slack.

    "mitx-qa" is residential MITx QA (edxapp-redis-mitx-qa-*), not MITx Online.
    These alarms used to target the "MITx Online QA - Open edX - Redis" service,
    created outside this stack, whose "QA Non-Paging Escalation Policy" had zero
    levels and so notified nobody. That service and policy were deleted on
    2026-10-07. Both CloudWatch routes on the Critical source carry this rule for
    the reason given in `data_platform_route_rules`: a route without it hands
    the alarm to its fallback. Rootly delivers once when two routes resolve to
    the same policy (alert dQCXUA on 2026-09-29).

    As of 2026-10-01 the mitx-qa ElastiCache alarms have no AlarmActions, so
    nothing reaches either route yet.

    :param position: Route position of the rule.
    :returns: Alert route rule dict targeting the CI/QA Slack policy.
    """
    return {
        "conditionGroups": [
            {
                "conditions": [
                    {
                        "propertyFieldConditionType": "contains",
                        "propertyFieldName": "$.Message.AlarmName",
                        "propertyFieldType": "payload",
                        "propertyFieldValue": "mitx-qa",
                    },
                    {
                        "propertyFieldConditionType": "contains",
                        "propertyFieldName": "$.Message.AlarmName",
                        "propertyFieldType": "payload",
                        "propertyFieldValue": "elasticache",
                    },
                ],
                "position": 1,
            },
        ],
        "destinations": [
            {
                "targetId": escalation_policy_ci_qa_slack_notifications.id,
                "targetType": "EscalationPolicy",
            },
        ],
        "fallbackRule": False,
        "name": "mitx-qa elasticache AlarmName to CI/QA Slack Notifications",
        "position": position,
    }


# `AlertRouteRuleArgs` has no `enabled` field, so Pulumi cannot manage or
# detect whether the fallback rule below is toggled on. It shipped disabled
# on both this route and the QA one below (2026-07-22), which made the
# Slack diversion a no-op until 2026-08-18 -- CI/QA alerts fell through to
# the paging default policy the whole time. If CI/QA paging noise reappears,
# check which rule a recent CI/QA alert's `data.routing_rules` names (e.g.
# K4eHHA on 2026-10-01 matched the QA fallback), not `.rules[].enabled`; see
# the Service Routes comment below for why the flag is unreliable.
alert_route_grafana_prometheus_ci_slack_warnings_route = rootly.AlertRoute(
    "grafana-prometheus-ci-slack-warnings-route",
    alerts_source_ids=[alerts_source_grafana_prometheus_ci.id],
    enabled=True,
    name="Grafana Prometheus CI - Slack Warnings Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        {
            "destinations": [
                {
                    "targetId": escalation_policy_ci_qa_slack_notifications.id,
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Grafana Prometheus CI - Slack Warnings Route",
            "position": 1,
        },
    ],
    opts=rootly_opts,
)

alert_route_grafana_prometheus_qa_slack_warnings_route = rootly.AlertRoute(
    "grafana-prometheus-qa-slack-warnings-route",
    alerts_source_ids=[alerts_source_grafana_prometheus_qa.id],
    enabled=True,
    name="Grafana Prometheus QA - Slack Warnings Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        {
            "destinations": [
                {
                    "targetId": escalation_policy_ci_qa_slack_notifications.id,
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Grafana Prometheus QA - Slack Warnings Route",
            "position": 1,
        },
    ],
    opts=rootly_opts,
)

# A QA service that is down entirely pages an on-call during business hours.
# This is an exception, decided 2026-10-26, to analysis section 8.1's "QA is
# notify-not-page"; everything else from QA stays Slack-only. QA Opik's backend
# had 0 available replicas from 2026-10-05 20:20Z to 2026-10-15 ~18:15Z.
# DeploymentUnavailableWarning fired the whole time and only posted to
# #devops-warnings, where nobody acted on it. Rootly alert bvGjUS was resolved
# by hand on 2026-10-06 while Grafana kept firing.
#
# Resolving one of these by hand while Grafana still fires does not end it:
# Grafana re-sends the group on its repeat_interval (4h, alertmanager.py),
# Rootly opens a new alert for it, and that pages again.
#
# Same shape as the Data Platform Escalation Policy: the deferral path holds
# every alert that arrives outside business hours and replays it at 9am ET, so
# a QA outage never pages overnight or at the weekend. The Default policy can't
# do this. High is the only urgency that pages there, and it pages at any hour.
#
# The page waits QA_OUTAGE_PAGE_DELAY_MINUTES before it goes out, so an outage
# that clears within 20 minutes of the Rootly alert never pages. Most of the
# business-hours candidates since 2026-09-26 cleared that fast: most QA
# DeploymentUnavailableWarning alerts closed 5, 10 or 15 minutes after they
# opened. The
# extra 6 minutes are delivery: Grafana sends the resolve on the group's
# 5-minute group_interval tick (alertmanager.py), after up to a minute of rule
# evaluation, so a resolve for an outage that cleared at minute 17 can arrive
# at minute 23. The hold is the path's initial_delay, not the level's `delay`:
# a level's delay is the wait before the NEXT level ("Delay before notifying
# targets in the next Escalation Level", pulumi_rootly EscalationLevel), which
# is how the Default policy's levels read it ("unacknowledged for 5+10
# minutes", above). Rootly resolves an alert that recovers inside the initial
# delay without notifying anyone (https://rootly.com/changelog/delay-escalations;
# the API docs don't say). The Slack post through the QA Slack route is not
# delayed.
QA_OUTAGE_PAGE_DELAY_MINUTES = 26

# Rootly picks a policy's path when the alert arrives, so a deferral window that
# starts at 17:00 lets an alert arriving at 16:50 page at 17:16. Starting the
# weeknight block QA_OUTAGE_PAGE_DELAY_MINUTES early (16:34) means nothing pages
# after 17:00. The page goes out once and does not repeat, for the same reason:
# a repeat of a 16:30 page would land after 17:00. The blocks still leave no gap
# (see OFF_HOURS_DEFERRAL_WINDOW).
_qa_outage_hold_from_minute = 17 * 60 - QA_OUTAGE_PAGE_DELAY_MINUTES
QA_OUTAGE_HOLD_FROM = (
    f"{_qa_outage_hold_from_minute // 60:02d}:{_qa_outage_hold_from_minute % 60:02d}"
)
_weeknight_block, *_other_blocks = cast(
    "list[dict[str, Any]]", OFF_HOURS_DEFERRAL_WINDOW["timeBlocks"]
)
QA_OUTAGE_OFF_HOURS_WINDOW = {
    **OFF_HOURS_DEFERRAL_WINDOW,
    "timeBlocks": [
        {**_weeknight_block, "startTime": QA_OUTAGE_HOLD_FROM},
        *_other_blocks,
    ],
}
ALL_ALERT_URGENCY_IDS = [
    "5d357977-9dbe-42ad-b647-5a442cab3d96",  # High
    "fce5c971-6660-4ad9-90eb-e75122055f50",  # Medium
    "d7ed8e91-ffa9-4cc4-b524-729d14a4425b",  # Low
]


def qa_outage_escalation_policy(
    resource_name: str,
    name: str,
    group_id: Input[str],
    schedule_id: Input[str],
) -> rootly.EscalationPolicy:
    """Build a business-hours escalation policy that pages one schedule.

    :param resource_name: Pulumi resource name prefix for the policy and its parts.
    :param name: The policy's name in Rootly.
    :param group_id: The team that owns the policy.
    :param schedule_id: The on-call schedule the page goes to.
    :returns: The escalation policy.
    """
    policy = rootly.EscalationPolicy(
        resource_name,
        business_hours={
            "days": ["F", "M", "R", "T", "W"],
            "endTime": "17:00",
            "startTime": "09:00",
            "timeZone": "America/New_York",
        },
        description=(
            "QA services that are down entirely. Pages on-call during business "
            f"hours after {QA_OUTAGE_PAGE_DELAY_MINUTES} minutes, once; anything "
            f"arriving outside Mon-Fri 09:00-{QA_OUTAGE_HOLD_FROM} ET is held until "
            "the next business morning."
        ),
        group_ids=[group_id],
        name=name,
        repeat_count=1,
        opts=rootly_opts,
    )
    rootly.EscalationPath(
        f"{resource_name}-defer-off-hours",
        name="Defer outside business hours",
        escalation_policy_id=policy.id,
        path_type="deferral",
        match_mode="match-all-rules",
        after_deferral_behavior="re_evaluate",
        rules=[QA_OUTAGE_OFF_HOURS_WINDOW],
        opts=rootly_opts,
    )
    # Declared rather than left to the default path Rootly creates with the
    # policy, because that path's initial_delay can only be set after it
    # exists. Matching every urgency keeps the page independent of the QA
    # source's urgency (Medium today; the routing spec's section 6, item 3, proposes
    # Low). The default path is left with no levels.
    page_path = rootly.EscalationPath(
        f"{resource_name}-page-after-delay",
        name=f"Page after {QA_OUTAGE_PAGE_DELAY_MINUTES} minutes",
        escalation_policy_id=policy.id,
        path_type="escalation",
        match_mode="match-all-rules",
        notification_type="audible",
        position=1,
        initial_delay=QA_OUTAGE_PAGE_DELAY_MINUTES,
        repeat=False,
        repeat_count=1,
        rules=[{"ruleType": "alert_urgency", "urgencyIds": ALL_ALERT_URGENCY_IDS}],
        opts=rootly_opts,
    )
    rootly.EscalationLevel(
        f"{resource_name}-on-call-escalation-level",
        # One level and no repeat, so nothing follows this delay.
        delay=15,
        escalation_policy_id=policy.id,
        escalation_policy_path_id=page_path.id,
        notification_target_params=[
            {"id": schedule_id, "teamMembers": "all", "type": "schedule"},
            {
                "id": "GBDLJJX51",  # #devops-alerts
                "type": "slack_channel",
            },
        ],
        paging_strategy_configuration_schedule_strategy="on_call_only",
        paging_strategy_configuration_strategy="default",
        position=1,
        opts=rootly_opts,
    )
    return policy


escalation_policy_qa_outages = qa_outage_escalation_policy(
    "qa-outages-escalation-policy",
    name="QA Outages",
    group_id="9f00e9f1-2f13-470e-a856-50ab5003f260",
    schedule_id="fad27d50-f0e4-4d21-9b6d-57eb2dec648b",  # Primary On Call Schedule
)

# data-qa outages go to the data platform on-call, as data-production alerts do
# through data_platform_route_rules. A separate policy rather than the Data
# Platform Escalation Policy itself, because that policy sends Medium and Low to
# #devops-warnings only and every QA alert arrives at Medium.
escalation_policy_qa_data_platform_outages = qa_outage_escalation_policy(
    "qa-data-platform-outages-escalation-policy",
    name="QA Data Platform Outages",
    group_id=team_data_platform.id,
    schedule_id=schedule_data_platform_on_call.id,
)

# The QA rules that mean a service is down rather than degraded, all checked
# on the QA Grafana stack on 2026-10-26:
# - DeploymentUnavailableWarning: a Deployment wanting replicas has 0
#   available (eks_general.py), any QA cluster.
# - StarRocksFEAllDownWarning, StarRocksFENoLeaderWarning: no FE scraped, or
#   no leader, so StarRocks takes no DDL or loads (starrocks.py), data-qa.
# - ClickHouseKeeperLostQuorumWarning: every replicated table is read-only
#   (clickhouse.py), data-qa.
# - WitanDataTierScaledToZeroWarning: omnigraph-server declares 0 replicas,
#   which DeploymentUnavailable ignores (witan.py), operations-qa.
# DeploymentReplicasMissingWarning and StatefulSetReplicasMissingWarning fire
# on any missing replica, so they stay Slack-only. QA has no probe rules; the
# synthetic monitoring rules are production-only.
QA_OUTAGE_ALERTNAMES = [
    "DeploymentUnavailableWarning",
    "StarRocksFEAllDownWarning",
    "StarRocksFENoLeaderWarning",
    "ClickHouseKeeperLostQuorumWarning",
    "WitanDataTierScaledToZeroWarning",
]
DATA_PLATFORM_QA_GRAFANA_CLUSTERS = ["data-qa"]


def qa_outage_route_rule(
    name: str,
    position: int,
    policy: rootly.EscalationPolicy,
    clusters: list[str] | None = None,
) -> dict[str, Any]:
    """Build a QA route rule matching the outage alertnames exactly.

    `alertname` and `cluster` are grouping labels in grafana_alerting/
    alertmanager.py, so both are always in commonLabels. `is_one_of` rather
    than the `contains` used elsewhere in this file, so a sibling rule sharing
    a prefix (e.g. a future DeploymentUnavailableSomething) does not page.

    :param name: The rule's name in Rootly.
    :param position: Route position of the rule.
    :param policy: The escalation policy the rule sends to.
    :param clusters: Restrict the rule to these clusters.
    :returns: Alert route rule dict.
    """
    conditions = [
        {
            "propertyFieldConditionType": "is_one_of",
            "propertyFieldName": "$.commonLabels.alertname",
            "propertyFieldType": "payload",
            "propertyFieldValues": QA_OUTAGE_ALERTNAMES,
        },
    ]
    if clusters:
        conditions.append(
            {
                "propertyFieldConditionType": "is_one_of",
                "propertyFieldName": "$.commonLabels.cluster",
                "propertyFieldType": "payload",
                "propertyFieldValues": clusters,
            }
        )
    return {
        "conditionGroups": [{"conditions": conditions, "position": 1}],
        "destinations": [{"targetId": policy.id, "targetType": "EscalationPolicy"}],
        "fallbackRule": False,
        "name": name,
        "position": position,
    }


# A second route rather than rules ahead of the Slack route's fallback. Every
# route on a source evaluates independently (see data_platform_route_rules), so
# an outage still posts to #devops-warnings immediately at any hour, which
# keeps the deploy-timing signal section 8.1 relies on, and this route only
# adds the page. It has no fallback rule, so nothing else from QA reaches it.
# The data-qa rule comes first because the first matching rule wins.
alert_route_grafana_prometheus_qa_outage_route = rootly.AlertRoute(
    "grafana-prometheus-qa-outage-route",
    alerts_source_ids=[alerts_source_grafana_prometheus_qa.id],
    enabled=True,
    name="Grafana Prometheus QA - Outage Paging Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        qa_outage_route_rule(
            "data-qa outages to QA Data Platform Outages",
            1,
            escalation_policy_qa_data_platform_outages,
            DATA_PLATFORM_QA_GRAFANA_CLUSTERS,
        ),
        qa_outage_route_rule(
            "QA outages to QA Outages", 2, escalation_policy_qa_outages
        ),
    ],
    opts=rootly_opts,
)

alerts_source_mitol_sentry = rootly.AlertsSource(
    "mitol-sentry",
    alert_source_fields_attributes=[
        {
            "alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6",
            "templateBody": "An alert has been triggered from {{ "
            "alert.data.data.metric_alert.projects[0] }}:\n"
            "{{ alert.data.data.description_text }}",
        },
        {
            "alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc",
            "templateBody": "{{  alert.data.data.web_url }}",
        },
        {
            "alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834",
            "templateBody": "{{ alert.data.data.issue.title }}",
        },
    ],
    alert_source_urgency_rules_attributes=[
        {
            "alertUrgencyId": "d7ed8e91-ffa9-4cc4-b524-729d14a4425b",
            "jsonPath": "$.data.action",
            "kind": "payload",
            "operator": "is_not",
            "value": "critical",
        }
    ],
    alert_urgency_id="d7ed8e91-ffa9-4cc4-b524-729d14a4425b",
    deduplication_key_kind="payload",
    name="MITOL Sentry",
    secret=Output.secret(rootly_secrets["alert_source_secrets"]["mitol_sentry"]),
    source_type="sentry",
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/sentry_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_alert_source_opts,
)

alerts_source_pingdom = rootly.AlertsSource(
    "pingdom",
    alert_source_fields_attributes=[
        {
            "alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6",
            "templateBody": "Long Description: {{ alert.data.long_description }}\n"
            "\n"
            "Full URL: {{ alert.data.check_params.full_url }}\n",
        },
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
        {
            "alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834",
            "templateBody": "{{ alert.data.check_name }}: {{ alert.data.description }}",
        },
    ],
    alert_source_urgency_rules_attributes=[
        {
            "alertUrgencyId": "d7ed8e91-ffa9-4cc4-b524-729d14a4425b",
            "jsonPath": "$.importance_level",
            "kind": "payload",
            "operator": "is",
            "value": "LOW",
        },
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    deduplication_key_kind="payload",
    deduplication_key_path="$.check_id",
    name="Pingdom",
    resolution_rule_attributes={
        "conditionType": "all",
        "conditionsAttributes": [
            {
                "field": "$.current_state",
                "kind": "payload",
                "operator": "is",
                "value": "UP",
            }
        ],
        "enabled": True,
        "identifierJsonPath": "$.check_id",
        "identifierReferenceKind": "payload",
    },
    secret=Output.secret(rootly_secrets["alert_source_secrets"]["pingdom"]),
    source_type="generic_webhook",
    sourceable_attributes={
        "autoResolve": True,
        "fieldMappingsAttributes": [
            {"field": "external_id", "jsonPath": "$.check_id"},
            {"field": "state", "jsonPath": "$.current_state"},
        ],
        "resolveState": "UP",
    },
    status="connected",
    webhook_endpoint="https://webhooks.rootly.com/webhooks/incoming/generic_webhooks/notify/<TYPE>/<ID>",
    opts=rootly_pingdom_alert_source_opts,
)

alerts_source_platform_engineering_team_email_monitor = rootly.AlertsSource(
    "platform-engineering-team-email-monitor",
    alert_source_fields_attributes=[
        {"alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834"},
        {
            "alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6",
            "templateBody": "{{ alert.data.email.body }}",
        },
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    deduplication_key_kind="payload",
    email="group-974a02b70e49057837449ca67e43c279@email.rootly.com",
    name="Platform Engineering Team Email Monitor",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    secret=Output.secret(
        rootly_secrets["alert_source_secrets"][
            "platform_engineering_team_email_monitor"
        ]
    ),
    source_type="email",
    status="connected",
    opts=rootly_alert_source_opts,
)

# Google Cloud Monitoring in mitol01, fed by infrastructure/gcp. `secret` is left
# out so that Rootly generates it. The GCP stack reads it from the export below
# as the password of its notification channel.
alerts_source_google_cloud = rootly.AlertsSource(
    "google-cloud",
    alert_source_fields_attributes=[
        {
            "alertFieldId": "39b50c54-efa8-47fc-acc6-90f1455a8834",
            "templateBody": "{{ alert.data.incident.policy_name }}",
        },
        {
            "alertFieldId": "4a3add3c-5611-4dd9-ba65-4fb60b7f4fc6",
            "templateBody": "{{ alert.data.incident.documentation.content }}",
        },
        {"alertFieldId": "45a09cf3-b0f2-43cf-b596-34aaab9279dc"},
    ],
    alert_urgency_id="5d357977-9dbe-42ad-b647-5a442cab3d96",
    # Google repeats the notification while matching log entries keep arriving.
    deduplicate_alerts_by_key=True,
    deduplication_key_kind="payload",
    deduplication_key_path="$.incident.incident_id",
    name="Google Cloud",
    owner_group_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    source_type="google_cloud",
    opts=rootly_alert_source_opts,
)
export(
    "google_cloud_webhook_password", Output.secret(alerts_source_google_cloud.secret)
)

# Every alert this source sends means a possible credential compromise, so it
# pages at any hour.
alert_route_google_cloud_catch_all_route = rootly.AlertRoute(
    "google-cloud-catch-all-route",
    alerts_source_ids=[alerts_source_google_cloud.id],
    enabled=True,
    name="Google Cloud Catch-All Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                }
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Google Cloud Catch-All Route",
            "position": 1,
        },
    ],
    opts=rootly_opts,
)

alert_route_cloudwatch_catch_all_route = rootly.AlertRoute(
    "cloudwatch-catch-all-route",
    alerts_source_ids=[alerts_source_cloudwatch_critical.id],
    enabled=True,
    name="Cloudwatch Catch-All Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        *data_platform_route_rules(
            "$.Message.AlarmName", DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES, 1
        ),
        mitx_qa_elasticache_route_rule(len(DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES) + 1),
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                }
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Cloudwatch Catch-All Route",
            "position": len(DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES) + 2,
        },
    ],
    opts=rootly_opts,
)

alert_route_grafana_production_catch_all_route = rootly.AlertRoute(
    "grafana-production-catch-all-route",
    alerts_source_ids=[alerts_source_grafana_prometheus_production.id],
    enabled=True,
    name="Grafana Production Catch-All Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        # A possible compromise pages at any hour, so this comes ahead of the
        # data platform rule below, whose policy holds alerts until 09:00.
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "is_one_of",
                            "propertyFieldName": "$.commonLabels.alertname",
                            "propertyFieldType": "payload",
                            "propertyFieldValues": [
                                "AirbyteHighRiskActionCritical",
                                "OpenMetadataHighRiskActionCritical",
                                "PodLookedUpExfiltrationServiceCritical",
                            ],
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                }
            ],
            "fallbackRule": False,
            "name": "Possible compromise to Default Escalation Policy",
            "position": 1,
        },
        # `cluster` is a grouping label in grafana_alerting/alertmanager.py, so
        # it reaches commonLabels for any rule that aggregates by it. Every
        # data-production rule does (dagster_*, clickhouse, eks_general).
        *data_platform_route_rules(
            "$.commonLabels.cluster", DATA_PLATFORM_GRAFANA_CLUSTERS, 2
        ),
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                }
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Grafana Production Catch-All Route",
            "position": len(DATA_PLATFORM_GRAFANA_CLUSTERS) + 2,
        },
    ],
    opts=rootly_opts,
)

alert_route_pingdom_catch_all_route = rootly.AlertRoute(
    "pingdom-catch-all-route",
    alerts_source_ids=[alerts_source_pingdom.id],
    enabled=True,
    name="Pingdom Catch-All Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        *data_platform_route_rules("$.check_name", DATA_PLATFORM_PINGDOM_CHECKS, 1),
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                }
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Pingdom Catch-All Route",
            "position": len(DATA_PLATFORM_PINGDOM_CHECKS) + 1,
        },
    ],
    opts=rootly_opts,
)

alert_route_platform_engineering_team_email_monitor_route = rootly.AlertRoute(
    "platform-engineering-team-email-monitor-route",
    alerts_source_ids=[alerts_source_platform_engineering_team_email_monitor.id],
    enabled=True,
    name="Platform Engineering Team Email Monitor Route",
    owning_team_ids=["9f00e9f1-2f13-470e-a856-50ab5003f260"],
    rules=[
        {
            "destinations": [
                {
                    "targetId": "9f00e9f1-2f13-470e-a856-50ab5003f260",
                    "targetType": "Group",
                }
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Platform Engineering Team Email Monitor Route",
            "position": 1,
        }
    ],
    opts=rootly_opts,
)

# Service Routes adopted from Rootly. Unlike the Catch-All routes above -- whose
# single fallback rule just hands everything to one escalation policy -- these
# carry the payload-to-service mappings that decide which team actually owns an
# alert, so they are the routing config most worth keeping under review.
#
# Caveat on individual rules: the provider models a rule as exactly
# (condition_groups, destinations, fallback_rule, name, position). Rootly's API
# also returns a per-rule "enabled" flag, but there is no Pulumi field for it.
# Every rule recreated by an apply reads enabled=false, yet still matches: the
# 2026-09-18 apply recreated this route's rules, and alert zvGhEm on 2026-10-01
# was routed by rule f2e388ed (ol-etl-db-production), which reads
# enabled=false. Check alert attribution, not the flag, before calling a rule
# dead.
alert_route_cloudwatch_service_route = rootly.AlertRoute(
    "cloudwatch-service-route",
    alerts_source_ids=[
        alerts_source_cloudwatch_critical.id,
        alerts_source_cloudwatch_warning.id,
    ],
    enabled=True,
    name="Cloudwatch Service Route",
    owning_team_ids=[
        "9f00e9f1-2f13-470e-a856-50ab5003f260",
    ],
    rules=[
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "learn-ai",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "dfc02e84-e281-43a6-b340-0e7cadd62036",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "learn-ai AlarmName to MIT Learn AI - Django Webapp",
            "position": 1,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "rds",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "7b46658d-cd59-4c49-970b-9e9dc8998a7e",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn rds AlarmName to MIT Learn - Postgres",
            "position": 2,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "elasticache",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "0e8c091d-274d-4687-bb70-d85c5600e90b",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn elasticache AlarmName to MIT Learn - Redis",
            "position": 3,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "c144023f-00c1-48dd-9e38-ad4c302207e3",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn AlarmName to MIT Learn - Django Webapp",
            "position": 4,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "elasticache",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "24abd4d9-4aac-4ea0-afc6-eb2106cc52fd",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline elasticache AlarmName to MITx Online Open edX Redis",
            "position": 5,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "edxapp",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline edxapp AlarmName to MITx Online Open edX LMS Webapp",
            "position": 6,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "db3e4db5-fa3f-4239-a0f4-aa558847df66",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline AlarmName to MITx Online - Django Webapp",
            "position": 7,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xpro",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "elasticache",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "aa801b70-0496-4d9e-b889-e5ad99f2237b",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xpro elasticache AlarmName to MIT XPro Open edX Redis",
            "position": 8,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.Message.AlarmName",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xpro",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "0d45ed4d-bd52-4488-9953-f739f18bbdaf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xpro AlarmName to MIT XPro Django Webapp",
            "position": 9,
        },
        mitx_qa_elasticache_route_rule(10),
        # None of the alarm names above contain these, so after them is safe.
        *data_platform_route_rules(
            "$.Message.AlarmName", DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES, 11
        ),
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Cloudwatch Service Route",
            "position": 11 + len(DATA_PLATFORM_CLOUDWATCH_ALARM_NAMES),
        },
    ],
    opts=rootly_imported_route_opts("61d2fb04-f85f-4d9c-a1bc-1a6afad7ca0f"),
)

alert_route_grafana_production_service_route = rootly.AlertRoute(
    "grafana-production-service-route",
    alerts_source_ids=[alerts_source_grafana_prometheus_production.id],
    enabled=True,
    name="Grafana Production Service Route",
    owning_team_ids=[
        "9f00e9f1-2f13-470e-a856-50ab5003f260",
    ],
    rules=[
        # Moved off the retired Grafana Service Route, whose alert source
        # nothing feeds any more. The MIT Learn synthetic monitoring rules
        # route through alertmanager.py's policy tree to this source instead,
        # and they emit exactly the `service`/`ol_component` pair these two
        # match on. Before the move they matched nothing and MIT Learn - API
        # and MIT Learn - NextJS were among the Rootly services no rule
        # targeted.
        #
        # These sit ahead of the `namespace`-keyed rules below because
        # conditions are `contains` and the first match wins: a narrow rule
        # placed after a broad one never runs.
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.ol_component",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "api",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "3ad10823-4726-4207-9e99-0d81e87b0473",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn service + api component to MIT Learn - API",
            "position": 1,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.ol_component",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "nextjs",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "b2389961-09be-4167-a304-a2ee1ef9af1b",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn service + nextjs component to MIT Learn - NextJS",
            "position": 2,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "learn-ai",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "dfc02e84-e281-43a6-b340-0e7cadd62036",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "learn-ai namespace to MIT Learn AI - Django Webapp",
            "position": 3,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitlearn",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "c144023f-00c1-48dd-9e38-ad4c302207e3",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitlearn namespace to MIT Learn - Django Webapp",
            "position": 4,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline-openedx",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline-openedx namespace to MITx Online Open edX LMS Webapp",
            "position": 5,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "db3e4db5-fa3f-4239-a0f4-aa558847df66",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline namespace to MITx Online - Django Webapp",
            "position": 6,
        },
        # The other Open edX namespaces on EKS. The workload rules
        # (Deployment*, StatefulSet*, Pod*, WorkloadJobFailed*) and
        # EdxappTrackingLog* carry `cluster` and `namespace` but not the
        # `service`/`environment` labels the `openedx service + ... env` rules
        # below match on, so their alerts reached Rootly with no service: 3
        # from xpro-openedx, 13 from mitx-openedx and 2 from
        # mitx-staging-openedx between 2026-10-15 and 2026-12-16, including
        # pqmXi9. Both target services escalate through the same Default
        # Escalation Policy as the fallback, so this changes attribution, not
        # who gets paged.
        #
        # No earlier rule's value occurs in these namespace names, so none of
        # them is claimed first. mitx-staging-openedx is a production
        # deployment of residential MITx (see grafana_alerting/metric_rules/
        # vector_edxapp_tracking.py), so it goes to the same service as
        # mitx-openedx. It needs a rule of its own because
        # "mitx-staging-openedx" does not contain "mitx-openedx".
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xpro-openedx",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "f42f1288-eca1-4bd4-b474-8a6bb96486fb",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xpro-openedx namespace to MIT XPro Open edX LMS Webapp",
            "position": 7,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitx-openedx",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitx-openedx namespace to MITx Residential Open edX LMS Webapp",
            "position": 8,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.namespace",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitx-staging-openedx",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitx-staging-openedx namespace to MITx Residential Open edX LMS Webapp",  # noqa: E501
            "position": 9,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "openedx",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.environment",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xpro-",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "f42f1288-eca1-4bd4-b474-8a6bb96486fb",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "openedx service + xpro- env to MIT XPro Open edX LMS Webapp",
            "position": 10,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "openedx",
                        },
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.environment",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitx-",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "openedx service + mitx- env to MITx Residential Open edX LMS Webapp",  # noqa: E501
            "position": 11,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "openedx",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "openedx service label to MITx Online Open edX LMS Webapp",
            "position": 12,
        },
        # Every rule in grafana_alerting/metric_rules/clickhouse.py carries
        # service="clickhouse". No rule above matches that value, so position
        # does not matter beyond sitting ahead of the fallback.
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "clickhouse",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": service_llmops_clickhouse.id,
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "clickhouse service label to LLMOps - ClickHouse",
            "position": 13,
        },
        # Same shape for grafana_alerting/metric_rules/starrocks.py, whose
        # rules all carry service="starrocks".
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.commonLabels.service",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "starrocks",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": service_data_platform_starrocks.id,
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "starrocks service label to Data Platform - StarRocks",
            "position": 14,
        },
        # Everything else on data-production. After the ClickHouse and
        # StarRocks rules so their alerts keep their service attribution (both
        # services use the same policy). No earlier rule matches a data-production
        # namespace: they are airbyte, clickhouse, dagster, jupyter-data,
        # marimo, ol-analytics, open-metadata, opik, qdrant, starrocks,
        # superset, and cluster system namespaces as of 2026-09-18.
        *data_platform_route_rules(
            "$.commonLabels.cluster", DATA_PLATFORM_GRAFANA_CLUSTERS, 15
        ),
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Grafana Production Service Route",
            "position": 15 + len(DATA_PLATFORM_GRAFANA_CLUSTERS),
        },
    ],
    opts=rootly_imported_route_opts("e7b002f8-e13f-4b63-b0df-af1c78aee890"),
)

alert_route_pingdom_service_route = rootly.AlertRoute(
    "pingdom-service-route",
    alerts_source_ids=[alerts_source_pingdom.id],
    enabled=True,
    name="Pingdom Service Route",
    owning_team_ids=[
        "9f00e9f1-2f13-470e-a856-50ab5003f260",
    ],
    rules=[
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "learn-ai api",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "2c92b8b0-df02-4369-a876-72a895524773",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "learn-ai api Checks to MIT Learn AI - API",
            "position": 1,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "learn-ai frontend",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "dfc02e84-e281-43a6-b340-0e7cadd62036",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "learn-ai frontend Checks to MIT Learn AI - Django Webapp",
            "position": 2,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Learn AI API",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "2c92b8b0-df02-4369-a876-72a895524773",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Learn AI API Checks to MIT Learn AI - API",
            "position": 3,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Learn API",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "3ad10823-4726-4207-9e99-0d81e87b0473",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Learn API Checks to MIT Learn - API",
            "position": 4,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MIT Learn Open edX",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MIT Learn Open edX Checks to MITx Online Open edX LMS Webapp",
            "position": 5,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx Online QA",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx Online QA edX Checks to MITx Online Open edX LMS Webapp",
            "position": 6,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx Online RC",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "db3e4db5-fa3f-4239-a0f4-aa558847df66",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx Online RC Checks to MITx Online Django Webapp",
            "position": 7,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx Online Production edX",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "6ee39557-47af-40e9-a4f7-eccee9406ecf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx Online Production edX Checks to MITx Online Open edX LMS Webapp",  # noqa: E501
            "position": 8,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx Online Production",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "db3e4db5-fa3f-4239-a0f4-aa558847df66",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx Online Production Checks to MITx Online Django Webapp",
            "position": 9,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx QA CMS",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "0f046ecc-a5eb-4cdf-aba2-6922001ad774",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx QA CMS Checks to MITx Online Open edX CMS Webapp",
            "position": 10,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx production LMS",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx production LMS Checks to MITx Residential Open edX LMS Webapp",  # noqa: E501
            "position": 11,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "MITx production login",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "MITx production login Checks to MITx Residential Open edX LMS Webapp",  # noqa: E501
            "position": 12,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Learn Production",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "c144023f-00c1-48dd-9e38-ad4c302207e3",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Learn Production Checks to MIT Learn Django Webapp",
            "position": 13,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Learn QA",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "c144023f-00c1-48dd-9e38-ad4c302207e3",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Learn QA Checks to MIT Learn Django Webapp",
            "position": 14,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xPro CMS",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "fa1c967f-d271-443f-b2bf-011cc78f5f20",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xPro CMS Checks to MIT XPro Open edX CMS Webapp",
            "position": 15,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xPro LMS",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "f42f1288-eca1-4bd4-b474-8a6bb96486fb",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xPro LMS Checks to MIT XPro Open edX LMS Webapp",
            "position": 16,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "xPro",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "0d45ed4d-bd52-4488-9953-f739f18bbdaf",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "xPro Checks to MIT XPro Django Webapp",
            "position": 17,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "SSO",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "503028e7-d65f-44b6-8968-b9795ccc41c2",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "SSO Checks to Keycloak SSO Webapp",
            "position": 18,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Bootcamp",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "dc51f8d3-56fb-4ee3-b921-c9fdda79ea9c",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Bootcamp Checks to Bootcamp Django Webapp",
            "position": 19,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "ODL Video",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "defb1faa-e8a4-4fe5-8f03-4103667592f1",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "ODL Video Checks to ODL Video Django Webapp",
            "position": 20,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Airbyte",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": service_airbyte_webapp.id,
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Airbyte Checks to Airbyte Webapp",
            "position": 21,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Dagster",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": service_dagster_webapp.id,
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "Dagster Checks to Dagster Webapp",
            "position": 22,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.check_name",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "Open Discussions",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "9f00e9f1-2f13-470e-a856-50ab5003f260",
                    "targetType": "Group",
                },
            ],
            "fallbackRule": False,
            "name": "Open Discussions Checks to Platform Engineering Team (Non-Paging)",
            "position": 23,
        },
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Pingdom Service Route",
            "position": 24,
        },
    ],
    opts=rootly_imported_route_opts("548c23ea-bcc9-4a83-823e-1563aef5aa14"),
)

alert_route_sentry_service_route = rootly.AlertRoute(
    "sentry-service-route",
    alerts_source_ids=[alerts_source_mitol_sentry.id],
    enabled=True,
    name="Sentry Service Route",
    owning_team_ids=[
        "9f00e9f1-2f13-470e-a856-50ab5003f260",
    ],
    rules=[
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.data.metric_alert.projects[0]",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "openedx-residential",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "bdbf5e32-61dd-4184-9af6-f4c163e097d0",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "openedx-residential project to MITx Residential Open edX LMS Webapp",  # noqa: E501
            "position": 1,
        },
        {
            "conditionGroups": [
                {
                    "conditions": [
                        {
                            "propertyFieldConditionType": "contains",
                            "propertyFieldName": "$.data.metric_alert.projects[0]",
                            "propertyFieldType": "payload",
                            "propertyFieldValue": "mitxonline",
                        },
                    ],
                    "position": 1,
                },
            ],
            "destinations": [
                {
                    "targetId": "db3e4db5-fa3f-4239-a0f4-aa558847df66",
                    "targetType": "Service",
                },
            ],
            "fallbackRule": False,
            "name": "mitxonline project to MITx Online - Django Webapp",
            "position": 2,
        },
        {
            "destinations": [
                {
                    "targetId": "96629210-cc41-4e57-b059-b182a0f01c5b",
                    "targetType": "EscalationPolicy",
                },
            ],
            "fallbackRule": True,
            "name": "Fallback Rule for Sentry Service Route",
            "position": 3,
        },
    ],
    opts=rootly_imported_route_opts("57544c42-bef8-40f2-99bb-9e5041c0927f"),
)
