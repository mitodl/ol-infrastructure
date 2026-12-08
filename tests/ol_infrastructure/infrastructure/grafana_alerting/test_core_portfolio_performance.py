"""Tests for the core-portfolio and course-notebook performance dashboards.

A wrong selector renders "No data" rather than an error, which on a
performance dashboard reads the same as "nothing is slow".
"""

import re
from typing import Any

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    base,
    core_portfolio_performance,
    course_notebooks_performance,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    LOKI_DATASOURCE_REF,
    MIMIR_DATASOURCE_REF,
    with_source_selector,
)
from tests.ol_infrastructure.infrastructure.grafana_alerting.panel_layout import (
    assert_panels_do_not_overlap,
)


def _portfolio() -> dict[str, Any]:
    return with_source_selector(
        core_portfolio_performance._dashboard_json(
            base._timeseries_panel,
            base._stat_panel,
            base._table_panel,
            base._row_panel,
        )
    )


def _notebooks() -> dict[str, Any]:
    return with_source_selector(
        course_notebooks_performance._dashboard_json(
            base._timeseries_panel,
            base._stat_panel,
            base._row_panel,
        )
    )


def _exprs(dashboard: dict[str, Any]) -> list[str]:
    return [
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    ]


def test_panels_do_not_overlap() -> None:
    """Grafana repacks overlapping panels instead of rejecting them."""
    assert_panels_do_not_overlap(_portfolio()["panels"])
    assert_panels_do_not_overlap(_notebooks()["panels"])


def test_route_prefixes_do_not_capture_each_other() -> None:
    """label_replace is anchored, so mitxonline_ must not match openedx routes."""
    names = {
        name
        for name, prefix in core_portfolio_performance.APPS
        if re.fullmatch(f"{prefix}_.*", "mitxonline-openedx_lms-route")
    }

    assert names == {"MITx Online Open edX"}


def test_every_app_gets_a_display_name() -> None:
    """An app missing from by_app() would show as a blank-named row."""
    expr = core_portfolio_performance.by_app("x")

    for name, prefix in core_portfolio_performance.APPS:
        assert f'"app", "{name}", "route", "{prefix}_.*"' in expr


def test_5xx_ratio_is_zero_not_absent_for_an_app_without_errors() -> None:
    """An absent ratio leaves the app out of the table entirely."""
    errors, _, total = core_portfolio_performance.edge_5xx_ratio().partition(" or (")

    assert 'code=~"5.."' in errors
    assert total.endswith("* 0)) / " + core_portfolio_performance.edge_request_rate())


def test_week_over_week_compares_the_same_window_a_week_apart() -> None:
    """Both sides must use the same window, or the ratio drifts from 1."""
    now, week_ago = core_portfolio_performance.edge_p95_vs_last_week().split(" / ")

    assert "[30m])" in now
    assert "[30m] offset 1w)" in week_ago


def test_no_environment_hostnames() -> None:
    """Every stack renders the same JSON; a prod hostname blanks QA's panels."""
    for expr in _exprs(_portfolio()) + _exprs(_notebooks()):
        assert "mit.edu" not in expr, expr


def test_notebook_queries_stay_on_the_course_hub() -> None:
    """jupyterhub_data runs in jupyter-data and must not mix into these."""
    for expr in _exprs(_notebooks()):
        assert (
            'namespace="jupyter"' in expr
            or 'route=~"jupyter_.*"' in expr
            or "/user/[^/ ]+/api/" in expr
        ), expr


def test_notebook_api_keeps_only_the_course_hub_host() -> None:
    """The authoring hub serves the same /user/ API on the same cluster."""
    pattern = re.search(r'host=~"([^"]+)"', course_notebooks_performance._NB_API)
    assert pattern
    # LogQL label matchers are fully anchored.
    regex = pattern.group(1).replace("\\\\", "\\")
    for host in (
        "nb.learn.mit.edu",
        "origin-nb.rc.learn.mit.edu",
        "nb.ci.learn.mit.edu",
    ):
        assert re.fullmatch(regex, host), host
    for host in ("authoring.nb.learn.mit.edu", "authoring.nb.rc.learn.mit.edu"):
        assert not re.fullmatch(regex, host), host


def test_notebook_api_drops_websockets() -> None:
    """A kernel websocket logs its whole lifetime as upstream time."""
    assert 'status!="101"' in course_notebooks_performance._NB_API


def test_loki_stats_are_instant_queries() -> None:
    """Loki ignores `instant` and would return a range instead."""
    for dashboard in (_portfolio(), _notebooks()):
        for panel in dashboard["panels"]:
            if panel["type"] != "stat":
                continue
            target = panel["targets"][0]
            if target["datasource"]["type"] == "loki":
                assert target["queryType"] == "instant", panel["title"]


def test_log_scale_panel_drops_the_zero_minimum() -> None:
    """A log axis with min 0 renders blank."""
    panel = next(p for p in _portfolio()["panels"] if p["title"] == "p95 latency")
    defaults = panel["fieldConfig"]["defaults"]

    assert defaults["custom"]["scaleDistribution"] == {"type": "log", "log": 10}
    assert "min" not in defaults


def _targets(dashboard: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        target for panel in dashboard["panels"] for target in panel.get("targets", [])
    ]


def test_every_query_follows_the_source_dropdown() -> None:
    """A panel left on a fixed Cloud UID ignores the archive selection."""
    for dashboard in (_portfolio(), _notebooks()):
        for target in _targets(dashboard):
            assert target["datasource"]["uid"] in (
                "${metrics_source}",
                "${logs_source}",
            ), target["expr"]


def test_source_dropdowns_default_to_cloud() -> None:
    """The archive has gaps by design; nobody should land on it by default."""
    for dashboard in (_portfolio(), _notebooks()):
        current = {
            variable["name"]: variable["current"]["value"]
            for variable in dashboard["templating"]["list"]
        }
        assert current == {
            "metrics_source": MIMIR_DATASOURCE_REF["uid"],
            "logs_source": LOKI_DATASOURCE_REF["uid"],
        }


def test_source_dropdowns_offer_cloud_and_archive_only() -> None:
    """Datasource names as they are on the QA and Production stacks, 2026-12-08."""
    regexes = {
        variable["query"]: re.compile(variable["regex"].strip("/"))
        for variable in _portfolio()["templating"]["list"]
    }
    offered = {
        "prometheus": [
            "grafanacloud-mitolproduction-prom",
            "grafanacloud-mitolqa-prom",
            "grafanacloud-mitolci-prom",
            "Mimir (archive, 13mo)",
            "Mimir (archive, 30d)",
        ],
        "loki": [
            "grafanacloud-mitolproduction-logs",
            "grafanacloud-mitolqa-logs",
            "Loki (archive, 13mo)",
        ],
    }
    hidden = {
        "prometheus": ["grafanacloud-usage", "grafanacloud-ml-metrics"],
        "loki": [
            "grafanacloud-mitolqa-usage-insights",
            "grafanacloud-mitolqa-alert-state-history",
        ],
    }
    for ds_type, regex in regexes.items():
        for name in offered[ds_type]:
            assert regex.fullmatch(name), name
        for name in hidden[ds_type]:
            assert not regex.fullmatch(name), name


# Stream labels both backends index. The archive ingests logs over OTLP and
# names the Kubernetes ones k8s_*; Cloud's collectors use the short names.
_SHARED_STREAM_LABELS = {"service_name", "service_namespace", "k8s_cluster_name"}
# The short and k8s_ name for one label, together, each also matching "" so the
# label the backend lacks passes. Either alone matches every container on the
# backend that lacks it.
_DUAL_MATCHER = re.compile(r'container=~"([^"|]+)\|", k8s_container_name=~"\1\|"')


def test_log_selectors_match_on_cloud_and_archive() -> None:
    """A Cloud-only label such as `namespace` renders the archive panel empty."""
    for dashboard in (_portfolio(), _notebooks()):
        for target in _targets(dashboard):
            if target["datasource"]["type"] != "loki":
                continue
            for selector in re.findall(r"\{([^{}]*=[^{}]*)\}", target["expr"]):
                if "{{" in selector or " ." in selector:
                    continue  # a label_format template, not a stream selector
                rest = _DUAL_MATCHER.sub("", selector)
                labels = set(re.findall(r"(\w+)\s*[=!]~?", rest))
                assert labels <= _SHARED_STREAM_LABELS, (labels, target["expr"])
