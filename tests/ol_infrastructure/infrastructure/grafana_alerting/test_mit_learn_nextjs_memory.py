"""Tests for the MIT Learn Next.js memory and leak-triage dashboard.

A wrong selector here renders "No data" rather than an error, which on a leak
dashboard reads the same as "this bucket is not growing".
"""

from typing import Any

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import (
    base,
    mit_learn_nextjs_memory,
)


def _dashboard() -> dict[str, Any]:
    return mit_learn_nextjs_memory._dashboard_json(
        base._timeseries_panel,
        base._row_panel,
    )


def _queried_panels() -> list[dict[str, Any]]:
    return [panel for panel in _dashboard()["panels"] if panel["type"] != "row"]


def _exprs(panel: dict[str, Any]) -> list[str]:
    return [target["expr"] for target in panel["targets"]]


def test_every_query_is_scoped_to_the_nextjs_pods() -> None:
    """OTel series filter on service_name and instance; cAdvisor ones on pod."""
    panels = _queried_panels()

    assert panels
    for panel in panels:
        for expr in _exprs(panel):
            assert (
                'service_name="learn-nextjs", instance=~"$pod"' in expr
                or 'container="nextjs-app", pod=~"$pod"' in expr
            ), expr


def test_the_native_residual_subtracts_everything_v8_accounts_for() -> None:
    """V8's own malloc is in neither heap nor external, so it is subtracted too."""
    expr = mit_learn_nextjs_memory.NATIVE_RESIDUAL_EXPR

    rss, heap, external, malloced = expr.split(" - on(instance) ")
    assert rss.startswith("process_memory_usage_bytes{")
    assert heap.startswith(
        "sum by (instance) (v8js_memory_heap_space_physical_size_bytes{"
    )
    assert external.startswith("ol_nodejs_memory_external_bytes{")
    assert malloced.startswith("ol_v8js_memory_malloced_bytes{")


def test_the_container_panel_shows_rss_beside_the_working_set() -> None:
    """The split panels divide RSS, so growth outside RSS must be visible."""
    panel = next(
        p for p in _queried_panels() if p["title"] == "Container working set vs limit"
    )

    assert any(expr.startswith("process_memory_usage_bytes{") for expr in _exprs(panel))


def test_gauge_panels_do_not_sum_their_legend() -> None:
    """Summing a byte gauge across the window gives a meaningless total."""
    for panel in _queried_panels():
        if panel["fieldConfig"]["defaults"]["unit"] == "bytes":
            assert panel["options"]["legend"]["calcs"] == ["max"], panel["title"]


def test_all_pods_matches_before_the_runtime_metrics_exist() -> None:
    """Without allValue, an empty pod list would blank the cAdvisor panel too."""
    (pod,) = _dashboard()["templating"]["list"]

    assert pod["name"] == "pod"
    assert pod["allValue"] == ".*"


def test_panels_do_not_overlap() -> None:
    occupied: set[tuple[int, int]] = set()
    for panel in _dashboard()["panels"]:
        pos = panel["gridPos"]
        cells = {
            (x, y)
            for x in range(pos["x"], pos["x"] + pos["w"])
            for y in range(pos["y"], pos["y"] + pos["h"])
        }
        assert not occupied & cells, panel["title"]
        occupied |= cells
