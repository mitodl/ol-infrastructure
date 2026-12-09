"""Grafana dashboards.

Every Grafana Cloud stack provisions its own Mimir and Loki datasource under
the same generic UIDs (see metric_rules/base.py and log_rules/base.py), so a
dashboard defined here renders each stack's own data once deployed there --
no per-environment branching needed.

Sub-modules
-----------
  keycloak_overview — General service-health overview (logins, JVM, HTTP,
    DB pool) across all realms.
  keycloak_olapps_realm — Holistic authentication-activity view (logins,
    registrations, token flows, per-identity-provider breakdown) for just
    the olapps realm.
  keycloak_incident_lookup — Ad-hoc single-incident investigation (event
    timeline, error trends, realm/client/IdP scoping) across all realms.
  service_red — Rate/errors/duration for the OTel-instrumented Django
    services, read from each app's own MeterProvider rather than from
    Tempo-derived spanmetrics.
  core_portfolio_performance — One screen for "is any core-portfolio app
    slow right now": gateway latency, errors and week-over-week p95 for MIT
    Learn, MITx Online (+ Open edX), Learn AI and the course notebooks.
  course_notebooks_performance — nb.learn.mit.edu server start time, hub
    and notebook-API latency, and user-pod memory, mostly from logs because
    JupyterHub's metrics are not scraped.
  mit_learn_nextjs_memory — Where the MIT Learn Next.js server's memory
    lives (JS heap floor, heap by V8 space, external, native, V8 contexts and
    handles) and its GC time, to tell a JS heap leak from a native one.
  clickhouse_altinity — Altinity's operator and Keeper dashboards for the
    shared LLMOps ClickHouse cluster, vendored as upstream JSON in vendor/.
  starrocks_overview — Service health for the StarRocks lakehouse (FE quorum,
    queries by catalog, CN capacity, shared-data S3 path), limited to the
    metric families its ServiceMonitors keep.
  user_journey — Renders one dashboard per entry in `journeys`, scoped to a
    single user-facing capability rather than to a service, and split by
    `service_version` so a release can be compared against the one before it.
  journeys — The journey definitions themselves (which endpoints a capability
    calls, in call order). Adding a capability means appending a `Journey`
    there; no change to `user_journey` or to this module is needed.
  witan_memory — Whether witan's stored memories reach sessions: how often a
    first task claim carried one, and how often agents read them unasked.

Dashboards live in per-subject folders (Keycloak, Application Performance,
ClickHouse, StarRocks, User Journeys, Witan) so an unrelated dashboard is not filed
under a service it has nothing to do with; add a new Folder in `create()`
rather than widening an existing one.
"""

import json
from typing import Any

from pulumi import Input, ResourceOptions
from pulumiverse_grafana.oss.dashboard import Dashboard
from pulumiverse_grafana.oss.folder import Folder

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    clickhouse_altinity,
    core_portfolio_performance,
    course_notebooks_performance,
    journeys,
    keycloak_incident_lookup,
    keycloak_olapps_realm,
    keycloak_overview,
    mit_learn_nextjs_memory,
    service_red,
    starrocks_overview,
    user_journey,
    witan_memory,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    LOKI_DATASOURCE_REF,
    MIMIR_DATASOURCE_REF,
    TEMPO_DATASOURCE_REF,
    with_source_selector,
)


def _timeseries_panel(
    *,
    title: str,
    expr: str = "",
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = MIMIR_DATASOURCE_REF,
    legend_format: str = "{{identity_provider}}",
    queries: list[dict[str, Any]] | None = None,
    unit: str = "short",
    decimals: int | None = None,
    legend_calc: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Build a time-series panel model querying a shared datasource.

    Pass `queries` (a list of `{"expr": ..., "legend_format": ...}` dicts)
    instead of `expr`/`legend_format` when a panel needs more than one
    query series (e.g. p50/p95/p99 latency, or GC time+count by cause) --
    each becomes its own target, lettered A, B, C...

    `decimals` forces the displayed precision (e.g. `0` to round a
    per-minute rate to a whole number) instead of Grafana's auto-scaled
    default, which otherwise shows several decimal places for a small
    rate value.

    `description` shows as a hover tooltip (the small "i" icon in the panel
    header) -- use it to spell out what a value actually means when that
    isn't obvious from the title alone, e.g. that a count is per graph
    interval rather than a total.

    The legend's summary column defaults to a straight `sum` across the
    graph window, which is only meaningful for a genuine non-overlapping
    interval count -- e.g. a Loki `count_over_time(...[$__interval])`
    panel, where each rendered point is a distinct bucket and the buckets'
    sum equals the true total for the selected range. It is *not*
    meaningful for a `rate()`/`irate()`-derived series: each rendered
    point is a per-second rate sampled at the display resolution, so
    summing them together is rate x sample-count rather than a real
    total, and the result changes with Grafana's query
    step/`$__rate_interval` even though nothing about the underlying data
    changed -- these need an explicit reducer too. Nor is it meaningful
    for a gauge/instantaneous reading rather than an accumulating count
    -- e.g. summing a ratio produces "3282%", and summing a heap-usage
    sample across a day's worth of data points produces a "total" bytes
    figure with no physical meaning (real max heap was 2.5 GiB, not the
    1.73 TiB the naive sum reported). Ratio units (`percentunit`/
    `percent`) and durations (`s`) default to `mean` automatically since
    both are near-universally gauge- or rate-like. Pass `legend_calc`
    explicitly for any other gauge-like or rate-derived series (e.g.
    `"max"` for a memory panel to show peak usage over the window,
    `"mean"` for a sampled rate where an average is the useful summary).
    """
    if queries is None:
        queries = [{"expr": expr, "legend_format": legend_format}]
    targets = [
        {
            "datasource": datasource_ref,
            "expr": query["expr"],
            "legendFormat": query.get("legend_format", "{{legend}}"),
            "refId": chr(65 + i),
        }
        for i, query in enumerate(queries)
    ]
    defaults: dict[str, Any] = {
        "color": {"mode": "palette-classic"},
        "custom": {
            "drawStyle": "line",
            "lineWidth": 2,
            "fillOpacity": 10,
            "pointSize": 5,
        },
        "unit": unit,
        "min": 0,
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    if legend_calc is None:
        legend_calc = "mean" if unit in ("percentunit", "percent", "s") else "sum"
    return {
        "title": title,
        "description": description,
        "type": "timeseries",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": defaults,
            "overrides": [],
        },
        "options": {
            "legend": {
                "displayMode": "list",
                "placement": "bottom",
                "calcs": [legend_calc],
            },
            "tooltip": {"mode": "multi"},
        },
        "targets": targets,
    }


def _bar_gauge_panel(
    *,
    title: str,
    expr: str,
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = MIMIR_DATASOURCE_REF,
    legend_format: str = "{{identity_provider}}",
    unit: str = "short",
    decimals: int | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Build a bar-gauge panel model querying a shared datasource.

    `reduceOptions.values=True` is required so Grafana renders one bar per
    returned series (e.g. one per IP/identity-provider label) -- without
    it, Grafana's own default (`values=False`, `calcs=["lastNotNull"]`)
    collapses every series into a single reduced bar, silently defeating
    the point of a per-label breakdown panel like `topk(10, ...)`.
    """
    defaults: dict[str, Any] = {
        "color": {"mode": "palette-classic"},
        "unit": unit,
        "min": 0,
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "title": title,
        "description": description,
        "type": "bargauge",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": defaults,
            "overrides": [],
        },
        "options": {
            "displayMode": "gradient",
            "orientation": "horizontal",
            "showUnfilled": True,
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": True},
        },
        "targets": [
            {
                "datasource": datasource_ref,
                "expr": expr,
                "legendFormat": legend_format,
                "refId": "A",
                "instant": True,
            }
        ],
    }


def _stat_panel(
    *,
    title: str,
    expr: str,
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = MIMIR_DATASOURCE_REF,
    unit: str = "short",
    decimals: int | None = None,
    legend_format: str = "",
) -> dict[str, Any]:
    """Build a single-value stat panel querying a shared datasource."""
    defaults: dict[str, Any] = {
        "color": {"mode": "thresholds"},
        "unit": unit,
        "thresholds": {
            "mode": "absolute",
            "steps": [{"color": "green", "value": None}],
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "title": title,
        "type": "stat",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": defaults,
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto",
            "textMode": "auto",
            "colorMode": "value",
            "graphMode": "area",
            "justifyMode": "auto",
        },
        "targets": [
            {
                "datasource": datasource_ref,
                "expr": expr,
                "legendFormat": legend_format,
                "refId": "A",
                "instant": True,
            }
        ],
    }


def _gauge_panel(
    *,
    title: str,
    expr: str,
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = MIMIR_DATASOURCE_REF,
    unit: str = "percentunit",
    min_value: float = 0,
    max_value: float = 1,
) -> dict[str, Any]:
    """Build a radial gauge panel querying a shared datasource."""
    return {
        "title": title,
        "type": "gauge",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "thresholds"},
                "unit": unit,
                "min": min_value,
                "max": max_value,
                "thresholds": {
                    "mode": "absolute",
                    "steps": [
                        {"color": "red", "value": None},
                        {"color": "yellow", "value": 0.95},
                        {"color": "green", "value": 0.99},
                    ],
                },
            },
            "overrides": [],
        },
        "options": {
            "showThresholdLabels": False,
            "showThresholdMarkers": True,
        },
        "targets": [
            {
                "datasource": datasource_ref,
                "expr": expr,
                "refId": "A",
                "instant": True,
            }
        ],
    }


def _logs_panel(
    *,
    title: str,
    expr: str,
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = LOKI_DATASOURCE_REF,
) -> dict[str, Any]:
    """Build a raw log-line panel querying the Loki datasource."""
    return {
        "title": title,
        "type": "logs",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "options": {
            "showTime": True,
            "showLabels": False,
            "showCommonLabels": False,
            "wrapLogMessage": True,
            "prettifyLogMessage": False,
            "enableLogDetails": True,
            "dedupStrategy": "none",
            "sortOrder": "Descending",
        },
        "targets": [
            {
                "datasource": datasource_ref,
                "expr": expr,
                "refId": "A",
            }
        ],
    }


def _table_panel(
    *,
    title: str,
    join_field: str,
    columns: list[dict[str, Any]],
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = MIMIR_DATASOURCE_REF,
    description: str = "",
    sort_by: str | None = None,
) -> dict[str, Any]:
    """Build a table panel that joins several instant queries into one row set.

    Each entry in `columns` is `{"expr": ..., "title": ..., "unit": ...}`
    (`unit` optional). Every expression must aggregate down to exactly
    `join_field` -- e.g. `sum by (http_target) (...)` -- so each returned
    frame has a single label column for `joinByField` to align on. An
    expression that leaks a second label produces one row per label
    combination instead of one row per endpoint, and the join silently
    yields a mostly-empty table rather than an error.

    Prometheus table frames come back as `Time` + label columns + `Value`,
    and Grafana disambiguates the value columns across targets as
    `Value #<refId>`. The `organize` transformation below both drops the
    per-frame `Time` columns and renames each `Value #<refId>` to its
    human-readable `title`; the field overrides then attach units by that
    renamed name, which is what the override matcher sees.
    """
    targets = [
        {
            "datasource": datasource_ref,
            "expr": column["expr"],
            "refId": chr(65 + i),
            "instant": True,
            "format": "table",
        }
        for i, column in enumerate(columns)
    ]
    exclude = {"Time": True} | {f"Time {i + 1}": True for i, _ in enumerate(columns)}
    rename = {
        f"Value #{chr(65 + i)}": column["title"] for i, column in enumerate(columns)
    }
    overrides = [
        {
            "matcher": {"id": "byName", "options": column["title"]},
            "properties": [{"id": "unit", "value": column["unit"]}],
        }
        for column in columns
        if column.get("unit")
    ]
    options: dict[str, Any] = {
        "showHeader": True,
        "footer": {"show": False, "reducer": ["sum"], "countRows": False},
    }
    if sort_by is not None:
        options["sortBy"] = [{"displayName": sort_by, "desc": True}]
    return {
        "title": title,
        "description": description,
        "type": "table",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": {
                "custom": {"align": "auto", "filterable": True},
                "decimals": 2,
            },
            "overrides": overrides,
        },
        "options": options,
        "transformations": [
            {"id": "joinByField", "options": {"byField": join_field, "mode": "outer"}},
            {
                "id": "organize",
                "options": {"excludeByName": exclude, "renameByName": rename},
            },
        ],
        "targets": targets,
    }


def _traceql_timeseries_panel(
    *,
    title: str,
    queries: list[str],
    grid_pos: dict[str, Any],
    datasource_ref: dict[str, str] = TEMPO_DATASOURCE_REF,
    unit: str = "short",
    legend_calc: str = "mean",
    description: str = "",
) -> dict[str, Any]:
    """Build a time-series panel from one or more TraceQL metrics queries.

    Each entry in `queries` becomes a target lettered A, B, C... A TraceQL
    metrics query (one ending in `rate()`, `count_over_time()` or a
    `quantile_over_time()`) returns series rather than a trace list, which is
    what makes it graphable; Grafana infers that from the query itself, so
    `queryType` stays `traceql` either way.

    THE PANEL FOLLOWS THE DASHBOARD'S TIME RANGE, DELIBERATELY. Tempo rejects a
    metrics query outright past 25 hours:

        metrics query time range exceeds the maximum allowed duration of 25h0m0s

    so a dashboard ranging wider than that renders every TraceQL panel empty,
    with the error reachable only by inspecting the panel. The obvious fix is a
    panel-level `timeFrom` override pinning a 24h window. Do not add one; it
    was tried and dropped during the fix for this, because it trades a blank panel
    for a populated one answering a different question:

      - `timeFrom: "24h"` resolves to `now-24h`..`now` regardless of where the
        dashboard's window sits (`describeTextRange` in grafana-data). Select
        "Yesterday" and every Prometheus row shows yesterday while these panels
        show the last 24 hours, split by releases that may not be the ones
        under study.
      - It is inert exactly where it would have helped. `getTimeOverride`
        applies it only when the dashboard range is relative, so zoom-out,
        drag-select and (with the default "Lock time range") shared links all
        produce absolute ranges, and
        blank as before.
      - Grafana's time-override badge does not rescue either case. It marks
        "an override is configured", so it shows even when the windows agree,
        and it is absent in the absolute case where they silently diverge.

    Following the dashboard means these panels either show data for the
    selected range or show Tempo's error. Neither is wrong data. Callers keep
    the dashboard default inside the cap (see `_TEMPO_METRICS_MAX_HOURS` in
    user_journey.py) so
    the common case works without anyone touching the picker.

    Series are named by whatever the query's `by (...)` clause emits, so there
    is no legendFormat to set, unlike the Prometheus panels above.

    There is deliberately no hook here for combining targets through Grafana's
    server-side expression engine. Tempo returns an `exemplar` frame alongside
    every series frame, and the expression engine rejects the mixed frame set:
    a `$A / $B` math node over two TraceQL metrics queries fails with
    `sse.dependencyError` even though both queries return 200 on their own, and
    setting `exemplars: 0` on the targets does not suppress the extra frames
    (checked 2026-09-17 against the production stack via /api/ds/query). A
    panel that needs a ratio of two TraceQL queries has to be two panels.
    """
    targets: list[dict[str, Any]] = [
        {
            "datasource": datasource_ref,
            "query": query,
            "queryType": "traceql",
            "refId": chr(65 + i),
        }
        for i, query in enumerate(queries)
    ]
    return {
        "title": title,
        "description": description,
        "type": "timeseries",
        "datasource": datasource_ref,
        "gridPos": grid_pos,
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "palette-classic"},
                "custom": {
                    "drawStyle": "line",
                    "lineWidth": 2,
                    "fillOpacity": 10,
                    "pointSize": 5,
                },
                "unit": unit,
                "min": 0,
            },
            "overrides": [],
        },
        "options": {
            "legend": {
                "displayMode": "list",
                "placement": "bottom",
                "calcs": [legend_calc],
            },
            "tooltip": {"mode": "multi"},
        },
        "targets": targets,
    }


def _row_panel(*, title: str, y: int) -> dict[str, Any]:
    """Build a row divider panel to visually group the panels beneath it."""
    return {
        "title": title,
        "type": "row",
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "panels": [],
    }


def _create_dashboard(
    resource_name: str,
    folder_uid: Input[str],
    dashboard_json: dict[str, Any],
    resource_opts: ResourceOptions,
) -> None:
    Dashboard(
        resource_name,
        config_json=json.dumps(with_source_selector(dashboard_json)),
        folder=folder_uid,
        overwrite=True,
        opts=resource_opts,
    )


def create(resource_opts: ResourceOptions) -> None:
    """Create the dashboards folder and all Grafana dashboards."""
    dashboards_folder = Folder(
        "keycloak-dashboards-folder",
        title="Keycloak",
        uid="keycloak-dashboards",
        opts=resource_opts,
    )

    keycloak_overview.create(
        dashboards_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _gauge_panel,
        _logs_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    keycloak_olapps_realm.create(
        dashboards_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _bar_gauge_panel,
        _logs_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    keycloak_incident_lookup.create(
        dashboards_folder.uid,
        _timeseries_panel,
        _bar_gauge_panel,
        _logs_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    apm_folder = Folder(
        "application-performance-dashboards-folder",
        title="Application Performance",
        uid="application-performance-dashboards",
        opts=resource_opts,
    )

    service_red.create(
        apm_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _table_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    core_portfolio_performance.create(
        apm_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _table_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    course_notebooks_performance.create(
        apm_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    mit_learn_nextjs_memory.create(
        apm_folder.uid,
        _timeseries_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    clickhouse_folder = Folder(
        "clickhouse-dashboards-folder",
        title="ClickHouse",
        uid="clickhouse-dashboards",
        opts=resource_opts,
    )

    clickhouse_altinity.create(
        clickhouse_folder.uid,
        _create_dashboard,
        resource_opts,
    )

    starrocks_folder = Folder(
        "starrocks-dashboards-folder",
        title="StarRocks",
        uid="starrocks-dashboards",
        opts=resource_opts,
    )

    starrocks_overview.create(
        starrocks_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    # Separate from "Application Performance" on purpose: these are scoped to
    # one user-facing capability rather than to a service, so a reader looking
    # for "is the organization dashboard slow" should not have to know which
    # services it happens to be built out of.
    journeys_folder = Folder(
        "user-journey-dashboards-folder",
        title="User Journeys",
        uid="user-journey-dashboards",
        opts=resource_opts,
    )

    user_journey.create(
        journeys_folder.uid,
        journeys.JOURNEYS,
        _timeseries_panel,
        _stat_panel,
        _table_panel,
        _traceql_timeseries_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )

    witan_folder = Folder(
        "witan-dashboards-folder",
        title="Witan",
        uid="witan-dashboards",
        opts=resource_opts,
    )

    witan_memory.create(
        witan_folder.uid,
        _timeseries_panel,
        _stat_panel,
        _logs_panel,
        _row_panel,
        _create_dashboard,
        resource_opts,
    )
