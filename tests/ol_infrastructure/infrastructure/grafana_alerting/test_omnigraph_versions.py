"""Tests for the omnigraph version-census alert expressions.

The census prints a 0.18 root's ULID as its own ``incarnation`` field, which
changes on a cutover. Every aggregation has to fold it away so the alert
identity is ``(cluster, graph)`` on both root layouts.
"""

import pytest

from ol_infrastructure.infrastructure.grafana_alerting.log_rules import (
    omnigraph_versions,
)


@pytest.mark.parametrize(
    "expr",
    [
        omnigraph_versions._plan_budget_expr(omnigraph_versions._PROD_CLUSTERS),
        omnigraph_versions._daily_growth_expr(omnigraph_versions._PROD_CLUSTERS),
    ],
)
def test_every_aggregation_keys_on_cluster_and_graph_only(expr: str) -> None:
    """An aggregation keyed on any other label would split on the incarnation."""
    assert expr.count("max by (") == expr.count("max by (cluster, graph) (")
    assert expr.count("max by (cluster, graph) (") >= 1
    assert "incarnation" not in expr


def test_the_budget_leaves_out_the_manifests_cleanup_never_deletes() -> None:
    """Counting them would fire on every graph in the end, cleaned or not."""
    expr = omnigraph_versions._plan_budget_expr(omnigraph_versions._PROD_CLUSTERS)
    assert "unwrap table_versions [" in expr
    assert "unwrap versions [" not in expr
