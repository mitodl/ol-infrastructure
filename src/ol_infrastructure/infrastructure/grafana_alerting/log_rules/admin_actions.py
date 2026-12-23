"""Alert on the OpenMetadata, Airbyte and Studio actions the December 2026 attacker used.

Ordinary use rarely or never makes these requests. In the 21 days to 2026-12-19 18:00
UTC, Production had none of the listed Airbyte requests and one of the listed
OpenMetadata requests (a bot written by a script). In the two days to 2026-12-21 04:00
UTC it had 42 and 690. Production Studios started at most 4 imports in an hour in the
two weeks to 2026-12-23. QA's MITx Online Studio started 133 in an hour on 2026-12-20.

What the logs can't show:

- Who made the request. OpenMetadata and the gateway log an address, and Studio
  logs the course.
- Airbyte requests that don't go through APISIX. Airbyte's own server logs no
  requests, so a call from another pod is not seen.

Requests answered 401, and the gateway's redirects to login, are left out: they are
strangers probing the public hosts. A 403 counts, because it is somebody signed in
trying an action they aren't allowed.

saas/rootly's Grafana Production Catch-All Route matches the OpenMetadata and Airbyte
Critical names. Without that, its data platform rule would hold them until 09:00.
"""

from collections.abc import Callable

from pulumi import Input, ResourceOptions
from pulumiverse_grafana import alerting

STUDIO_IMPORTS_PER_HOUR = 10

_NON_PROD_CLUSTERS = 'cluster=~".*-(ci|qa)"'
_PROD_CLUSTERS = 'cluster=~".*-production"'

_OPENMETADATA_ACTIONS = "automations/workflows|bots|users/generateToken"

_AIRBYTE_ACTIONS = (
    "(?:source|destination)_definitions/create(?:_custom)?"
    "|connector_builder_projects/(?:create|publish)"
    "|secret_storage/(?:create|delete|migrate|update)"
    "|dataplanes/token"
)
# Staff change these in the UI, which is on another host. The attacker used the API host.
_AIRBYTE_API_HOST_ACTIONS = (
    "(?:source|destination)_definitions/update"
    "|(?:sources|destinations)/(?:create|partial_update|update)"
)


def openmetadata_expr(cluster_matchers: str) -> str:
    """Count automation workflow, bot and bot token writes, from OpenMetadata's log.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per cluster and action.
    :rtype: str
    """
    request = (
        r'"method":"(?:PATCH|POST|PUT)".*'
        rf'"uri":"/api/v1/(?P<action>{_OPENMETADATA_ACTIONS})[/?"]'
    )
    return (
        "sum by (cluster, action) (count_over_time("
        f'{{namespace="open-metadata", container="openmetadata", {cluster_matchers}}}'
        f' |~ `{request}` != `"status":401` | regexp `{request}` [10m])) > 0'
    )


def _airbyte_requests(cluster_matchers: str, host: str, actions: str) -> str:
    request = (
        rf" host={host}\S* .*"
        rf' request_uri="/(?:api/)?v1/(?P<action>{actions})[/?"]'
    )
    return (
        "sum by (cluster, action) (count_over_time("
        f'{{namespace="operations", container="apisix", {cluster_matchers}}}'
        f" |~ `{request}` !~ ` status=(?:302|401) ` | regexp `{request}` [10m])) > 0"
    )


def airbyte_expr(cluster_matchers: str) -> str:
    """Count connector definition, secret store and dataplane writes at the gateway.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per cluster and action.
    :rtype: str
    """
    any_host = _airbyte_requests(cluster_matchers, "(?:api-)?airbyte", _AIRBYTE_ACTIONS)
    api_host = _airbyte_requests(
        cluster_matchers, "api-airbyte", _AIRBYTE_API_HOST_ACTIONS
    )
    return f"({any_host}) or ({api_host})"


def rejected_archive_expr(cluster_matchers: str) -> str:
    """Count course archives Studio refused as unsafe.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per Studio.
    :rtype: str
    """
    return (
        "sum by (cluster, namespace) (count_over_time("
        f'{{container="cms-edxapp", {cluster_matchers}}}'
        " |= `Unsafe archive file` [10m])) > 0"
    )


def import_burst_expr(cluster_matchers: str) -> str:
    """Find a Studio that started more imports in an hour than people do.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per Studio over the limit.
    :rtype: str
    """
    return (
        "sum by (cluster, namespace) (count_over_time("
        f'{{container="cms-edxapp", {cluster_matchers}}}'
        " |= `contentstore.tasks.import_olx[` |= `] received` [1h]))"
        f" > {STUDIO_IMPORTS_PER_HOUR}"
    )


_INCIDENT_NOTE = (
    " The December 2026 attacker did this. Treat it as a possible compromise until"
    " somebody on the team says it was them."
)
_RULES: tuple[tuple[str, Callable[[str], str], dict[str, str]], ...] = (
    (
        "OpenMetadataHighRiskAction",
        openmetadata_expr,
        {
            "summary": (
                "{{ $labels.action }} changed or attempted in OpenMetadata on"
                " {{ $labels.cluster }}"
            ),
            "description": (
                "Somebody wrote to /api/v1/{{ $labels.action }}. An automation"
                " workflow (a connection test) runs a pod that fetches a URL the"
                " caller chooses, and a bot token signs in as that bot."
                + _INCIDENT_NOTE
                + " Pulumi also makes these requests when it creates a bot or its token."
                ' Find the requests: search Loki for {cluster="{{ $labels.cluster'
                ' }}", namespace="open-metadata", container="openmetadata"} |='
                ' "{{ $labels.action }}", then match the time and path in the'
                " Traefik log to get the caller's address."
            ),
        },
    ),
    (
        "AirbyteHighRiskAction",
        airbyte_expr,
        {
            "summary": (
                "{{ $labels.action }} called or attempted in Airbyte on"
                " {{ $labels.cluster }}"
            ),
            "description": (
                "A custom connector definition runs any image the caller names, a"
                " changed source or destination can send its credentials elsewhere,"
                " and the secret store and dataplane calls hand out credentials."
                + _INCIDENT_NOTE
                + ' Find the requests: search Loki for {cluster="{{ $labels.cluster'
                ' }}", namespace="operations", container="apisix"} |='
                ' "{{ $labels.action }}". client= is the caller\'s address.'
            ),
        },
    ),
    (
        "StudioUnsafeArchiveRejected",
        rejected_archive_expr,
        {
            "summary": (
                "Studio in {{ $labels.namespace }} on {{ $labels.cluster }} refused"
                " an unsafe course archive"
            ),
            "description": (
                "A course import held a file Studio won't extract, such as a link or"
                " a path outside the course."
                + _INCIDENT_NOTE
                + ' Find the course: search Loki for {cluster="{{ $labels.cluster'
                ' }}", namespace="{{ $labels.namespace }}", container="cms-edxapp"}'
                ' |= "Unsafe archive file". Its import task in Studio\'s admin names'
                " the user. Keep the uploaded archive."
            ),
        },
    ),
    (
        "StudioImportBurst",
        import_burst_expr,
        {
            "summary": (
                "{{ $values.B.Value }} course imports in an hour in"
                " {{ $labels.namespace }} on {{ $labels.cluster }}"
            ),
            "description": (
                f"More than {STUDIO_IMPORTS_PER_HOUR} course imports started in an"
                " hour. People start a few." + _INCIDENT_NOTE + " Find the courses:"
                ' search Loki for {cluster="{{ $labels.cluster }}",'
                ' namespace="{{ $labels.namespace }}", container="cms-edxapp"} |='
                ' "Course import". The import tasks in Studio\'s admin name the user.'
            ),
        },
    ),
)


def create(
    folder_uid: Input[str],
    rd: Callable[[str], list[alerting.RuleGroupRuleDataArgs]],
    resource_opts: ResourceOptions,
) -> None:
    """Create a Warning and a Critical rule for each high-risk action."""
    alerting.RuleGroup(
        "loki-high-risk-admin-actions",
        name="high-risk-admin-actions",
        folder_uid=folder_uid,
        interval_seconds=60,
        rules=[
            alerting.RuleGroupRuleArgs(
                name=f"{name}{severity.title()}",
                condition="C",
                for_="0m",
                no_data_state="OK",
                exec_err_state=exec_err_state,
                labels={"severity": severity, "environment": environment},
                annotations=annotations,
                datas=rd(expr(clusters)),
            )
            for name, expr, annotations in _RULES
            for severity, environment, clusters, exec_err_state in (
                ("warning", "non-production", _NON_PROD_CLUSTERS, "OK"),
                ("critical", "production", _PROD_CLUSTERS, "KeepLast"),
            )
        ],
        opts=resource_opts,
    )
