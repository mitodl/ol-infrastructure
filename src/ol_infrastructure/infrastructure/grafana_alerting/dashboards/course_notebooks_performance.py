"""Where a learner's time goes on the course notebooks (nb.learn.mit.edu).

Built for the question behind complaints like "the notebooks are slow": is it
starting the server, the hub, the notebook server's API, or a pod short of
memory? Scoped to namespace="jupyter", the course-notebook hub in the
applications cluster; the data-platform hub (jupyterhub_data) runs in
namespace jupyter-data and is not on this dashboard.

WHY MOSTLY LOGS: JupyterHub's /hub/metrics endpoint is not scraped, so there
are no jupyterhub_* series in Mimir. What the hub does log is enough for the
two questions that matter most:
  - spawn time: "User <name> took 5.329 seconds to start"
  - every hub request: "log:192] 200 GET /hub/spawn/... (user@ip) 85.52ms"
The single-user servers' own API (open, save, start kernel) is read from the
APISIX access log instead, because it is the only place those requests are
timed.

WHAT IS NOT HERE AND WHY:
  - Static asset delivery. Production sets fastly_cutover: true, so
    notebook_core.js and the rest of /static/ come from Fastly and no longer
    reach APISIX (298 /static/ requests in an hour, against 23,792 for
    /api/contents, on 2026-12-07). The old UI dashboard's "notebook_core JS
    load time" panel now measures almost nothing.
  - CPU throttling. Notebook containers have a 4 GiB memory limit and no CPU
    limit, so they are never CFS-throttled. Memory is the resource they run
    out of.

COST: the APISIX access-log panel scans every applications-cluster gateway
log line in range, about 2 GB per 6h, on each refresh. It is one panel and the
dashboard refreshes every 5 minutes for that reason. Do not add more panels
over that stream; derive a metric with an Alloy stage.metrics block instead.
"""

from collections.abc import Callable
from typing import Any

from pulumi import Input, ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    core_portfolio_performance as portfolio,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    LOKI_DATASOURCE_REF,
    with_source_selector,
)

_HUB_LOG = portfolio.HUB_LOG

# Hub request log line, parsed into status, a coarse path (/hub/<first
# segment>) and its duration in ms. /progress is an event stream held open
# for the whole spawn, so its "duration" is the spawn time, not a slow hub.
_HUB_REQUESTS = (
    f"{_HUB_LOG} !~ `/progress` "
    r"| regexp `log:\d+\] (?P<status>\d{3}) (?P<method>[A-Z]+) "
    r"(?P<path>/hub/[a-z]+)\S* .* (?P<ms>[0-9.]+)ms$` "
    '| ms!=""'
)

# The hub's own wording for a spawn that did not finish: an exception in the
# spawner, the start timeout, or the server not answering its HTTP check.
_SPAWN_FAILURES = (
    f"{_HUB_LOG} "
    "|~ `Unhandled error starting|failed to start in [0-9]+ seconds|"
    "didn't respond in [0-9]+ seconds`"
)

# Notebook-server API calls as the gateway logs them. The course hub is
# nb.<env> (origin-nb.<env> behind Fastly) in every environment; the host
# prefix keeps out the authoring hub (authoring.nb.<env>), which serves the
# same /user/ API on the same cluster. Status 101 is a kernel websocket, logged
# when it closes, so its upstream time is the session length, not latency.
_NB_API = (
    '{service_name="apache-apisix", k8s_cluster_name=~"applications-.*"} '
    '|~ "/user/[^/ ]+/api/(kernels|contents|sessions)" '
    '| logfmt | host=~"(origin-)?nb\\\\..+" | status!="101" '
    '| upstream_response_time=~"[0-9.]+" '
    "| label_format op=`{{ .request_method }} "
    '{{ if contains "/api/kernels" .request_uri }}kernels'
    '{{ else if contains "/api/sessions" .request_uri }}sessions'
    "{{ else }}contents{{ end }}`"
)

_SPAWN_SECONDS = portfolio.SPAWN_SECONDS
_loki_stat = portfolio.loki_stat

_USER_POD = 'namespace="jupyter", pod=~"jupyter-.+"'
_NOTEBOOK = f'{_USER_POD}, container="notebook"'


def _dashboard_json(
    timeseries_panel: Callable[..., dict[str, Any]],
    stat_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    spawn_stats = [
        ("Start time p50", f"quantile_over_time(0.50, {_SPAWN_SECONDS} [$__range])"),
        ("Start time p95", f"quantile_over_time(0.95, {_SPAWN_SECONDS} [$__range])"),
        ("Slowest start", f"max_over_time({_SPAWN_SECONDS} [$__range])"),
    ]
    return {
        "uid": portfolio.NOTEBOOKS_DASHBOARD_UID,
        "title": "Course Notebooks Performance",
        "description": (
            "nb.learn.mit.edu: server start time, hub responsiveness, "
            "notebook API latency and user-pod memory. Read from hub and "
            "gateway logs because JupyterHub's own metrics are not scraped."
        ),
        "tags": ["apm", "performance", "jupyterhub", "notebooks"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "time": {"from": "now-6h", "to": "now"},
        "refresh": "5m",
        "links": [
            {
                "title": "Core Portfolio Performance",
                "type": "link",
                "url": f"/d/{portfolio.DASHBOARD_UID}",
                "icon": "dashboard",
            },
        ],
        "templating": {"list": []},
        "panels": [
            row_panel(title="Starting a server", y=0),
            *[
                _loki_stat(
                    stat_panel,
                    title=title,
                    expr=f"{expr} by ()",
                    grid_pos={"h": 4, "w": 4, "x": 4 * i, "y": 1},
                    unit="s",
                    decimals=1,
                )
                for i, (title, expr) in enumerate(spawn_stats)
            ],
            _loki_stat(
                stat_panel,
                title="Servers started",
                expr=(
                    f'sum(count_over_time({_HUB_LOG} |= "seconds to start" [$__range]))'
                ),
                grid_pos={"h": 4, "w": 4, "x": 12, "y": 1},
                decimals=0,
            ),
            _loki_stat(
                stat_panel,
                title="Failed starts",
                expr=f"sum(count_over_time({_SPAWN_FAILURES} [$__range])) or vector(0)",
                grid_pos={"h": 4, "w": 4, "x": 16, "y": 1},
                decimals=0,
            ),
            stat_panel(
                title="User servers running",
                expr=(f'sum(kube_pod_status_phase{{{_USER_POD}, phase="Running"}})'),
                grid_pos={"h": 4, "w": 4, "x": 20, "y": 1},
                decimals=0,
            ),
            timeseries_panel(
                title="Server start time",
                datasource_ref=LOKI_DATASOURCE_REF,
                queries=[
                    {
                        "expr": (
                            f"quantile_over_time({q}, {_SPAWN_SECONDS} [30m]) by ()"
                        ),
                        "legend_format": label,
                    }
                    for q, label in [(0.5, "p50"), (0.95, "p95")]
                ]
                + [
                    {
                        "expr": f"max_over_time({_SPAWN_SECONDS} [30m]) by ()",
                        "legend_format": "max",
                    }
                ],
                grid_pos={"h": 8, "w": 16, "x": 0, "y": 5},
                unit="s",
                legend_calc="max",
                description=(
                    "Click to the server answering, as the hub logs it. "
                    "5-10 s is normal on a warm node. A jump to 60 s+ "
                    "usually means no node had room and the pod waited for "
                    "cluster-autoscaler; check Pending pods below."
                ),
            ),
            timeseries_panel(
                title="Failed starts",
                datasource_ref=LOKI_DATASOURCE_REF,
                expr=f"sum(count_over_time({_SPAWN_FAILURES} [$__interval]))",
                legend_format="failed starts",
                grid_pos={"h": 8, "w": 8, "x": 16, "y": 5},
                decimals=0,
                description=(
                    "Hub log lines for a spawner exception, the start "
                    "timeout, or a server that never answered."
                ),
            ),
            row_panel(title="Hub", y=13),
            timeseries_panel(
                title="Hub request p95 by path",
                datasource_ref=LOKI_DATASOURCE_REF,
                expr=(
                    f"quantile_over_time(0.95, {_HUB_REQUESTS} | unwrap ms "
                    "[$__auto]) by (path)"
                ),
                legend_format="{{path}}",
                grid_pos={"h": 8, "w": 12, "x": 0, "y": 14},
                unit="ms",
                legend_calc="max",
                description=(
                    "Time the hub itself took, from its request log. "
                    "/hub/api includes the users' activity reports and the "
                    "culler; /progress is excluded because it is held open "
                    "for the whole spawn."
                ),
            ),
            timeseries_panel(
                title="Hub 5xx responses by path",
                datasource_ref=LOKI_DATASOURCE_REF,
                expr=(
                    f'sum by (path) (count_over_time({_HUB_REQUESTS} | status=~"5.." '
                    "[$__interval]))"
                ),
                legend_format="{{path}}",
                grid_pos={"h": 8, "w": 12, "x": 12, "y": 14},
                decimals=0,
                description=(
                    "A burst on /hub/user is the hub answering for a user "
                    "server that has gone away: the learner sees their "
                    "notebook disconnect."
                ),
            ),
            row_panel(title="Inside the notebook", y=22),
            timeseries_panel(
                title="Notebook API p95 server time (open, save, kernels)",
                datasource_ref=LOKI_DATASOURCE_REF,
                expr=(
                    f"quantile_over_time(0.95, {_NB_API} "
                    "| unwrap upstream_response_time [$__auto]) by (op)"
                ),
                legend_format="{{op}}",
                grid_pos={"h": 8, "w": 16, "x": 0, "y": 23},
                unit="s",
                legend_calc="max",
                description=(
                    "Upstream time from the APISIX access log, so the "
                    "learner's own network is excluded. PUT contents is a "
                    "save, POST kernels a kernel start. This panel scans the "
                    "whole gateway log stream (about 2 GB per 6h); keep the "
                    "range short. A request APISIX retried against a second "
                    "upstream logs comma-separated times and is left out; "
                    "none occurred in the 24h to 2026-12-08."
                ),
            ),
            timeseries_panel(
                title="Gateway 5xx for nb.learn",
                expr=(
                    "sum by (code) (rate(apisix_http_status"
                    '{route=~"jupyter_.*", code=~"5.."}[$__rate_interval]))'
                ),
                legend_format="{{code}}",
                grid_pos={"h": 8, "w": 8, "x": 16, "y": 23},
                unit="reqps",
                legend_calc="max",
                description=(
                    "502/504 here with nothing in the hub's 5xx means the "
                    "gateway could not reach the proxy or a user server."
                ),
            ),
            row_panel(title="Capacity", y=31),
            timeseries_panel(
                title="User servers running and pending",
                queries=[
                    {
                        "expr": (
                            "sum(kube_pod_status_phase"
                            f'{{{_USER_POD}, phase="Running"}})'
                        ),
                        "legend_format": "running",
                    },
                    {
                        "expr": (
                            "sum(kube_pod_status_phase"
                            f'{{{_USER_POD}, phase="Pending"}})'
                        ),
                        "legend_format": "pending",
                    },
                ],
                grid_pos={"h": 8, "w": 8, "x": 0, "y": 32},
                legend_calc="max",
                decimals=0,
                description=(
                    "Pending for more than a minute means the pod is waiting "
                    "for a node, and that wait is in the learner's start time."
                ),
            ),
            timeseries_panel(
                title="Memory used / limit, top 10 user servers",
                expr=(
                    "topk(10, max by (pod) (container_memory_working_set_bytes"
                    f"{{{_NOTEBOOK}}}) / max by (pod) "
                    "(kube_pod_container_resource_limits"
                    f'{{{_NOTEBOOK}, resource="memory"}}))'
                ),
                legend_format="{{pod}}",
                grid_pos={"h": 8, "w": 8, "x": 8, "y": 32},
                unit="percentunit",
                legend_calc="max",
                description=(
                    "Near 100% the kernel is killed and the learner loses "
                    "their in-memory state; before that, the page cache is "
                    "squeezed and file I/O slows down."
                ),
            ),
            timeseries_panel(
                title="Restarts and OOM kills",
                queries=[
                    {
                        "expr": (
                            "sum(increase(kube_pod_container_status_restarts_total"
                            f"{{{_NOTEBOOK}}}[$__rate_interval]))"
                        ),
                        "legend_format": "restarts",
                    },
                    {
                        "expr": (
                            "count(kube_pod_container_status_last_terminated_reason"
                            f'{{{_NOTEBOOK}, reason="OOMKilled"}}) or vector(0)'
                        ),
                        "legend_format": "pods last killed by OOM",
                    },
                ],
                grid_pos={"h": 8, "w": 8, "x": 16, "y": 32},
                legend_calc="max",
                decimals=0,
            ),
            timeseries_panel(
                title="CPU, top 10 user servers",
                expr=(
                    "topk(10, sum by (pod) (rate(container_cpu_usage_seconds_total"
                    f"{{{_NOTEBOOK}}}[$__rate_interval])))"
                ),
                legend_format="{{pod}}",
                grid_pos={"h": 8, "w": 24, "x": 0, "y": 40},
                legend_calc="max",
                description=(
                    "Cores used. There is no CPU limit, so a busy kernel "
                    "competes with its neighbours on the node instead of "
                    "being throttled."
                ),
            ),
        ],
    }


def create(
    folder_uid: Input[str],
    timeseries_panel: Callable[..., dict[str, Any]],
    stat_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
    create_dashboard: Callable[
        [str, Input[str], dict[str, Any], ResourceOptions], None
    ],
    resource_opts: ResourceOptions,
) -> None:
    """Create the course-notebooks performance dashboard."""
    create_dashboard(
        "course-notebooks-performance-dashboard",
        folder_uid,
        with_source_selector(_dashboard_json(timeseries_panel, stat_panel, row_panel)),
        resource_opts,
    )
