"""One screen answering "is any core-portfolio app slow right now?".

Covers MIT Learn, MITx Online (the Django app and its Open edX LMS/CMS), Learn
AI and the course notebooks (nb.learn.mit.edu). Detail lives elsewhere: per-
endpoint RED in `service_red`, notebook startup and capacity in
`course_notebooks_performance`.

WHY THE GATEWAY AND NOT EACH APP'S OWN METER: APISIX sits in front of all five,
so `apisix_http_latency_*` is the one latency source every app has. edxapp sets
OTEL_METRICS_EXPORTER=none and JupyterHub exports no metrics at all, so an
OTel-only view would leave out two of the five. `type="request"` is measured
from the first request byte to the last response byte the client accepted, so
it includes a slow client's download time; that is the latency the user sees.
The OTel row below it is server time only, for the three Django apps that emit
it.

WHY WEEK-OVER-WEEK RATHER THAN A FIXED THRESHOLD: the apps' normal p95 differ
by 150x. Measured 2026-12-07 over 24h at the gateway: course notebooks 32 ms,
MIT Learn 215 ms, MITx Online 581 ms, Open edX 1.9 s, Learn AI 4.7 s (an LLM
response, streamed). No single latency threshold is meaningful for all of
them, and per-app SLOs have not been agreed. The ratio of p95 now to p95 at the
same time last week is comparable across apps and absorbs the weekly traffic
cycle, so "1.5x slower than last Monday afternoon" is what turns a cell red.

Route prefixes are `<namespace>_` as the APISIX ingress controller names them,
the same in every environment, so the dashboard needs no per-stack branching.
"""

from collections.abc import Callable
from typing import Any

from pulumi import Input, ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    LOKI_DATASOURCE_REF,
    with_source_selector,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.promql import (
    bucket_quantile,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.promql import (
    quantile as otel_quantile,
)

DASHBOARD_UID = "core-portfolio-performance"
NOTEBOOKS_DASHBOARD_UID = "course-notebooks-performance"

# (display name, APISIX route prefix). The prefix is matched as `<prefix>_.*`,
# so "mitxonline" does not also catch "mitxonline-openedx".
APPS: list[tuple[str, str]] = [
    ("MIT Learn", "mitlearn"),
    ("MITx Online", "mitxonline"),
    ("MITx Online Open edX", "mitxonline-openedx"),
    ("Learn AI", "learn-ai"),
    ("Course notebooks", "jupyter"),
]

OTEL_SERVICES = "learn-webapp|mitxonline-webapp|learn-ai-webapp"

_ROUTES = f'route=~"({"|".join(prefix for _, prefix in APPS)})_.*"'

# The course hub's container. Cloud labels it `container`, the archive
# `k8s_container_name`; an absent label matches "", so this selects the hub on
# either backend and nothing else in the pod (see with_source_selector).
HUB_LOG = (
    '{service_namespace="jupyter", service_name="jupyterhub", '
    'container=~"hub|", k8s_container_name=~"hub|"}'
)

# Spawn time as JupyterHub logs it: "User <name> took 5.329 seconds to start".
SPAWN_SECONDS = (
    f'{HUB_LOG} |= "seconds to start" '
    "| regexp `took (?P<spawn>[0-9.]+) seconds to start` | unwrap spawn"
)

_WOW_STEPS: list[dict[str, Any]] = [
    {"color": "green", "value": None},
    {"color": "yellow", "value": 1.25},
    {"color": "red", "value": 1.5},
]
_5XX_STEPS: list[dict[str, Any]] = [
    {"color": "green", "value": None},
    {"color": "yellow", "value": 0.01},
    {"color": "red", "value": 0.05},
]


def by_app(expr: str) -> str:
    """Add an `app` label holding the display name, derived from `route`.

    label_replace's regex is fully anchored and its replacement here has no
    capture group, so each call stamps one literal name onto the routes of
    one app and leaves every other series untouched.
    """
    for name, prefix in APPS:
        expr = f'label_replace({expr}, "app", "{name}", "route", "{prefix}_.*")'
    return expr


def edge_quantile(quantile: float) -> str:
    """Gateway request-time quantile per app, in ms."""
    rate = by_app(
        f'rate(apisix_http_latency_bucket{{type="request", {_ROUTES}}}[$__rate_interval])'
    )
    return bucket_quantile(quantile, rate, by="app")


def edge_p95_vs_last_week() -> str:
    """p95 over the last 30m divided by the same 30m one week earlier.

    A fixed 30m window rather than $__rate_interval: at a 1m step a short
    window makes the ratio of two noisy quantiles noisier still.
    """
    now = by_app(f'rate(apisix_http_latency_bucket{{type="request", {_ROUTES}}}[30m])')
    week_ago = by_app(
        f'rate(apisix_http_latency_bucket{{type="request", {_ROUTES}}}[30m] offset 1w)'
    )
    return (
        f"{bucket_quantile(0.95, now, by='app')} / "
        f"{bucket_quantile(0.95, week_ago, by='app')}"
    )


def edge_request_rate() -> str:
    """Gateway requests per second per app."""
    return (
        "sum by (app) ("
        + by_app(f"rate(apisix_http_status{{{_ROUTES}}}[$__rate_interval])")
        + ")"
    )


def edge_5xx_ratio() -> str:
    """5xx share of requests, 0 rather than absent for an app with no 5xx.

    `or (all * 0)` fills the numerator per app; `or vector(0)` would not, as
    an unlabelled 0 cannot match a `by (app)` denominator.
    """
    errors = (
        "sum by (app) ("
        + by_app(
            f'rate(apisix_http_status{{code=~"5..", {_ROUTES}}}[$__rate_interval])'
        )
        + ")"
    )
    total = edge_request_rate()
    return f"({errors} or ({total} * 0)) / {total}"


def _with_thresholds(
    panel: dict[str, Any], steps: list[dict[str, Any]]
) -> dict[str, Any]:
    panel["fieldConfig"]["defaults"]["thresholds"] = {
        "mode": "absolute",
        "steps": steps,
    }
    return panel


def _log_scale(panel: dict[str, Any]) -> dict[str, Any]:
    defaults = panel["fieldConfig"]["defaults"]
    defaults["custom"]["scaleDistribution"] = {"type": "log", "log": 10}
    # A log axis has no 0; the helper's min=0 would leave it blank.
    del defaults["min"]
    return panel


def _color_table_column(
    panel: dict[str, Any], title: str, steps: list[dict[str, Any]]
) -> None:
    for override in panel["fieldConfig"]["overrides"]:
        if override["matcher"]["options"] == title:
            override["properties"] += [
                {"id": "thresholds", "value": {"mode": "absolute", "steps": steps}},
                {
                    "id": "custom.cellOptions",
                    "value": {"type": "color-background", "mode": "basic"},
                },
            ]


def loki_stat(stat_panel: Callable[..., dict[str, Any]], **kwargs: Any) -> Any:
    """Build a stat panel on Loki, which reads `queryType`, not `instant`."""
    panel = stat_panel(datasource_ref=LOKI_DATASOURCE_REF, **kwargs)
    panel["targets"][0]["queryType"] = "instant"
    return panel


def _dashboard_json(
    timeseries_panel: Callable[..., dict[str, Any]],
    stat_panel: Callable[..., dict[str, Any]],
    table_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    summary = table_panel(
        title="Core portfolio at the gateway",
        join_field="app",
        sort_by="p95 vs last week",
        columns=[
            {
                "expr": edge_request_rate(),
                "title": "Requests/sec",
                "unit": "reqps",
            },
            {"expr": edge_quantile(0.50), "title": "p50", "unit": "ms"},
            {"expr": edge_quantile(0.95), "title": "p95", "unit": "ms"},
            {
                "expr": edge_p95_vs_last_week(),
                "title": "p95 vs last week",
                "unit": "suffix:x",
            },
            {"expr": edge_5xx_ratio(), "title": "5xx ratio", "unit": "percentunit"},
        ],
        grid_pos={"h": 7, "w": 18, "x": 0, "y": 1},
        description=(
            "Latency is APISIX request time: first byte in to last byte "
            "out, including the client's download. 'p95 vs last week' "
            "compares the last 30 minutes with the same 30 minutes a week "
            "ago; yellow at 1.25x, red at 1.5x. The apps' normal p95 "
            "differ by 150x (Learn AI streams LLM answers), so the ratio, "
            "not the absolute value, is what is comparable across rows."
        ),
    )
    _color_table_column(summary, "p95 vs last week", _WOW_STEPS)
    _color_table_column(summary, "5xx ratio", _5XX_STEPS)

    return {
        "uid": DASHBOARD_UID,
        "title": "Core Portfolio Performance",
        "description": (
            "Is any of MIT Learn, MITx Online, Learn AI or the course "
            "notebooks slower or failing more than usual? Gateway latency "
            "and errors for all of them, server latency for the Django apps, "
            "and notebook startup time."
        ),
        "tags": ["apm", "performance", "portfolio"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "time": {"from": "now-24h", "to": "now"},
        "refresh": "5m",
        "links": [
            {
                "title": "Service RED (per endpoint)",
                "type": "link",
                "url": "/d/otel-service-red",
                "icon": "dashboard",
            },
            {
                "title": "Course Notebooks Performance",
                "type": "link",
                "url": f"/d/{NOTEBOOKS_DASHBOARD_UID}",
                "icon": "dashboard",
            },
        ],
        "templating": {"list": []},
        "panels": [
            row_panel(title="Right now", y=0),
            summary,
            _with_thresholds(
                loki_stat(
                    stat_panel,
                    title="Notebook server start, p95 (last 1h)",
                    expr=f"quantile_over_time(0.95, {SPAWN_SECONDS} [1h]) by ()",
                    grid_pos={"h": 7, "w": 6, "x": 18, "y": 1},
                    unit="s",
                    decimals=1,
                ),
                [
                    {"color": "green", "value": None},
                    {"color": "yellow", "value": 15},
                    {"color": "red", "value": 30},
                ],
            ),
            row_panel(title="Gateway latency and errors", y=8),
            timeseries_panel(
                title="p95 vs same time last week",
                expr=edge_p95_vs_last_week(),
                legend_format="{{app}}",
                grid_pos={"h": 8, "w": 12, "x": 0, "y": 9},
                unit="suffix:x",
                legend_calc="max",
                description=(
                    "1.0 is last week's speed. A line above 1.5 for more than "
                    "a few points is worth opening the app's own dashboard "
                    "for; a single spike usually is one slow request in a "
                    "quiet 30 minutes. A gap means last week has no data to "
                    "compare with, as when the applications cluster's "
                    "gateway metrics were missing 2026-11-28 to 2026-12-07."
                ),
            ),
            _log_scale(
                timeseries_panel(
                    title="p95 latency",
                    expr=edge_quantile(0.95),
                    legend_format="{{app}}",
                    grid_pos={"h": 8, "w": 12, "x": 12, "y": 9},
                    unit="ms",
                    legend_calc="max",
                    description=(
                        "Log scale: Learn AI and Open edX sit one to two orders "
                        "of magnitude above the notebooks."
                    ),
                )
            ),
            timeseries_panel(
                title="5xx ratio",
                expr=edge_5xx_ratio(),
                legend_format="{{app}}",
                grid_pos={"h": 8, "w": 12, "x": 0, "y": 17},
                unit="percentunit",
            ),
            timeseries_panel(
                title="Requests per second",
                expr=edge_request_rate(),
                legend_format="{{app}}",
                grid_pos={"h": 8, "w": 12, "x": 12, "y": 17},
                unit="reqps",
                legend_calc="mean",
            ),
            row_panel(title="Server time (OpenTelemetry, Django apps)", y=25),
            timeseries_panel(
                title="Server p95 by service",
                expr=otel_quantile(
                    0.95, f'service_name=~"{OTEL_SERVICES}"', by="service_name"
                ),
                legend_format="{{service_name}}",
                grid_pos={"h": 8, "w": 24, "x": 0, "y": 26},
                unit="ms",
                legend_calc="max",
                description=(
                    "Time inside Django, from each app's own meter. If the "
                    "gateway p95 above rose and this did not, the time went "
                    "to the network, the client or the gateway rather than "
                    "the app. Per-endpoint breakdown: Service RED dashboard. "
                    "learn-webapp is unreliable here until its two granian "
                    "workers report distinct service.instance.id values: they "
                    "share one series, so rate() reads every switch between "
                    "them as a counter reset."
                ),
            ),
            row_panel(title="Course notebooks", y=34),
            timeseries_panel(
                title="Notebook server start time",
                datasource_ref=LOKI_DATASOURCE_REF,
                queries=[
                    {
                        "expr": (
                            f"quantile_over_time(0.50, {SPAWN_SECONDS} [30m]) by ()"
                        ),
                        "legend_format": "p50",
                    },
                    {
                        "expr": (
                            f"quantile_over_time(0.95, {SPAWN_SECONDS} [30m]) by ()"
                        ),
                        "legend_format": "p95",
                    },
                ],
                grid_pos={"h": 8, "w": 24, "x": 0, "y": 35},
                unit="s",
                legend_calc="max",
                description=(
                    "From JupyterHub's 'took N seconds to start' log line: "
                    "click to the moment the user's server answers. The "
                    "gateway rows above cannot see this, because the wait "
                    "happens inside the hub's spawn, not in a slow request. "
                    "Startup, capacity and in-notebook detail: Course "
                    "Notebooks Performance dashboard."
                ),
            ),
        ],
    }


def create(
    folder_uid: Input[str],
    timeseries_panel: Callable[..., dict[str, Any]],
    stat_panel: Callable[..., dict[str, Any]],
    table_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
    create_dashboard: Callable[
        [str, Input[str], dict[str, Any], ResourceOptions], None
    ],
    resource_opts: ResourceOptions,
) -> None:
    """Create the core-portfolio performance overview dashboard."""
    create_dashboard(
        "core-portfolio-performance-dashboard",
        folder_uid,
        with_source_selector(
            _dashboard_json(timeseries_panel, stat_panel, table_panel, row_panel)
        ),
        resource_opts,
    )
