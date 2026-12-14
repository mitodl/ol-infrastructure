"""Tests for the MIT Learn Next.js heap-floor alert expression.

A metric name that drifts from what the dashboard reads makes the rule read
no data, which `no_data_state="OK"` turns into silence rather than an error.
"""

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    base as dashboard_base,
)
from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    mit_learn_nextjs_memory as dashboard,
)
from ol_infrastructure.infrastructure.grafana_alerting.metric_rules import (
    mit_learn_nextjs_memory as rule,
)


def _dashboard_exprs() -> list[str]:
    panels = dashboard._dashboard_json(
        dashboard_base._timeseries_panel, dashboard_base._row_panel
    )["panels"]
    return [
        target["expr"]
        for panel in panels
        if panel["type"] != "row"
        for target in panel["targets"]
    ]


def test_the_rule_reads_the_metrics_the_dashboard_plots() -> None:
    """Both sides of the ratio are series the floor panel already queries."""
    exprs = "\n".join(_dashboard_exprs())

    assert f"{rule.FLOOR_METRIC}{{" in exprs
    assert f"{rule.LIMIT_METRIC}{{" in exprs


def test_the_ratio_is_floor_over_limit_per_pod() -> None:
    """Floor is the numerator, matched one-to-one on the pod's instance."""
    ratio, threshold = rule.FLOOR_RATIO_EXPR.rsplit(" > ", 1)
    floor, limit = ratio.split(" / on(instance) ")

    assert float(threshold) == rule.FLOOR_RATIO_THRESHOLD
    assert floor.startswith("max by (instance) (")
    assert limit.startswith("max by (instance) (")
    assert rule.FLOOR_METRIC in floor
    assert rule.LIMIT_METRIC in limit
    assert rule.FLOOR_RATIO_EXPR.count(rule.SERVICE_SELECTOR) == 2
