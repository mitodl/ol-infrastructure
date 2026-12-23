"""Alert on the OpenMetadata, Airbyte and Studio actions the December 2026 attacker used.

Ordinary use rarely or never makes these requests. In the 21 days to 2026-12-19 18:00
UTC, Production had none of the listed Airbyte requests and two of the listed
OpenMetadata requests (a script creating a user and its bot). In the two days to
2026-12-21 04:00 UTC it had 41 and 674. Production Studios started at most 4 imports
in an hour in the two weeks to 2026-12-23. QA's MITx Online Studio started 133 in an
hour on 2026-12-20, which was the attacker. Before 2026-12-19 no QA Studio started more
than 3 in an hour that month.

What the rules can't see:

- Who made the request. OpenMetadata and the gateway log an address, and Studio
  logs the course, so the import limit is per Studio and not per account.
- Airbyte requests that don't go through APISIX. Airbyte's own server logs no
  requests, so a call from another pod is not seen.
- A link in a course archive, on a Studio without the patch that refuses every link.
  Upstream refuses only the ones that point outside the course.

Strangers probe the public hosts, so requests that show no sign-in are left out: the
ones the gateway answers itself (a redirect to login, or a path airbyte/__main__.py
blocks) and the ones answered 401, 404, 405, 415 or 502 to 504. A 403 from the
application counts. AirbyteBlockedActionWarning covers every path the gateway blocks,
which includes creating a custom connector. It never pages, because anybody can set it
off.

saas/rootly's Grafana Production Catch-All Route matches the OpenMetadata and Airbyte
Critical names. Without that, its data platform rule would hold them until 09:00.
"""

from collections.abc import Callable

from pulumi import Input, ResourceOptions
from pulumiverse_grafana import alerting

STUDIO_IMPORTS_PER_HOUR = 10

_ALL_CLUSTERS = 'cluster=~".*-(ci|qa|production)"'
_NON_PROD_CLUSTERS = 'cluster=~".*-(ci|qa)"'
_PROD_CLUSTERS = 'cluster=~".*-production"'

_UNAUTHENTICATED_STATUSES = "(?:40[145]|415|50[234])"

_OPENMETADATA_ACTIONS = "automations/workflows|bots|users/generateToken"
_AIRBYTE_ACTIONS = (
    "(?:source|destination)_definitions/create_custom"
    "|connector_builder_projects/(?:create|publish)"
    "|secret_storage/(?:create|delete|migrate|update)"
    "|dataplanes/token"
)
# Staff change these in the UI, which is on another host. The attacker used the API host.
_AIRBYTE_API_HOST_ACTIONS = (
    "(?:source|destination)_definitions/update"
    "|(?:sources|destinations)/(?:create|partial_update|update)"
)


def _openmetadata_requests(cluster_matchers: str, methods: str, path: str) -> str:
    request = rf'"method":"(?:{methods})".*"uri":"/api/v1/{path}'
    return (
        "sum by (cluster, action) (count_over_time("
        f'{{namespace="open-metadata", container="openmetadata", {cluster_matchers}}}'
        f' |~ `{request}` !~ `"status":{_UNAUTHENTICATED_STATUSES}`'
        f" | regexp `{request}` [10m])) > 0"
    )


def openmetadata_expr(cluster_matchers: str) -> str:
    """Count automation workflow, bot, bot token and user writes.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per cluster and action.
    :rtype: str
    """
    actions = _openmetadata_requests(
        cluster_matchers,
        "PATCH|POST|PUT",
        rf'(?P<action>{_OPENMETADATA_ACTIONS})[/?"]',
    )
    # Creating a user can create a bot with a token. Paths below /users are ordinary.
    users = _openmetadata_requests(
        cluster_matchers, "POST|PUT", r'(?P<action>users)[?"]'
    )
    return f"({actions}) or ({users})"


# Every path that airbyte/__main__.py's deny routes refuse. A test compares the two.
_AIRBYTE_BLOCKED_PATHS = (
    "api/v1/(?P<action>"
    "(?:source|destination)_definitions/create_custom"
    "|(?:actor|declarative_source)_definitions"
    "|connector_builder_(?:projects|assist)"
    "|notifications/try"
    "|instance_configuration/setup"
    "|(?:dataplanes|service_accounts)/token"
    ")",
    "api/public/v1/workspaces/[^/]+/(?P<action>definitions)",
    "(?P<action>api/login|api/oauth/access_token|scim)",
)

# The gateway's access log puts the caller's headers after the fields read here. nginx
# escapes a quote in a value, so a pattern that starts at the start of the line and
# counts quotes can't reach them. Without that, a User-Agent of " upstream_status=200 "
# pages for a blocked request, and " status=401 " hides a real one.
_PATH_END = r'(?:[/?][^"]*)?'
_LINE_START = r'^time_local="[^"]*" [^"]*'
_ANSWERED_BY_AIRBYTE = r' status=\d+ upstream_addr=[^"]* upstream_status=\d'
_BLOCKED_BY_GATEWAY = " status=403 upstream_addr=- "


def _airbyte_requests(
    cluster_matchers: str, host: str, path: str, answer: str = _ANSWERED_BY_AIRBYTE
) -> str:
    request = (
        rf'{_LINE_START}\bhost={host}\S* [^"]*'
        r'\brequest_method=(?:DELETE|PATCH|POST|PUT) [^"]*'
        rf'\brequest_uri="/{path}"{answer}'
    )
    unauthenticated = (
        rf'{_LINE_START}\brequest_uri="[^"]*" status={_UNAUTHENTICATED_STATUSES} '
    )
    return (
        "sum by (cluster, action) (count_over_time("
        f'{{namespace="operations", container="apisix", {cluster_matchers}}}'
        f" |~ `{request}` !~ `{unauthenticated}` | regexp `{request}` [10m])) > 0"
    )


def airbyte_expr(cluster_matchers: str) -> str:
    """Count connector, secret store, dataplane and source writes at the gateway.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per cluster and action.
    :rtype: str
    """
    return " or ".join(
        f"({_airbyte_requests(cluster_matchers, host, path)})"
        for host, path in (
            (
                "(?:api-)?airbyte",
                rf"(?:api/)?v1/(?P<action>{_AIRBYTE_ACTIONS}){_PATH_END}",
            ),
            (
                "api-airbyte",
                rf"(?:api/)?v1/(?P<action>{_AIRBYTE_API_HOST_ACTIONS}){_PATH_END}",
            ),
            # The public API. Dagster only reads these paths.
            (
                "(?:api-)?airbyte",
                f"api/public/v1/(?P<action>sources|destinations){_PATH_END}",
            ),
        )
    )


def airbyte_blocked_expr(cluster_matchers: str) -> str:
    """Count writes to the Airbyte paths the gateway refuses.

    :param cluster_matchers: LogQL matchers on the ``cluster`` label.
    :returns: A LogQL expression that returns a row per cluster and action.
    :rtype: str
    """
    return " or ".join(
        "("
        + _airbyte_requests(
            cluster_matchers, "(?:api-)?airbyte", f'{path}[^"]*', _BLOCKED_BY_GATEWAY
        )
        + ")"
        for path in _AIRBYTE_BLOCKED_PATHS
    )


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
                + " Pulumi also makes these requests when it creates a user, a bot or its token."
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
        ]
        + [
            alerting.RuleGroupRuleArgs(
                name="AirbyteBlockedActionWarning",
                condition="C",
                for_="0m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning"},
                annotations={
                    "summary": (
                        "The gateway refused {{ $labels.action }} in Airbyte on"
                        " {{ $labels.cluster }}"
                    ),
                    "description": (
                        "Somebody called an Airbyte path that the gateway blocks,"
                        " because the December 2026 attacker used it. The call"
                        " didn't reach Airbyte. Nothing of ours calls these paths,"
                        " but a stranger can. Find the caller's address (client=):"
                        ' search Loki for {cluster="{{ $labels.cluster }}",'
                        ' namespace="operations", container="apisix"} |='
                        ' "{{ $labels.action }}" |= "status=403".'
                    ),
                },
                datas=rd(airbyte_blocked_expr(_ALL_CLUSTERS)),
            )
        ],
        opts=resource_opts,
    )
