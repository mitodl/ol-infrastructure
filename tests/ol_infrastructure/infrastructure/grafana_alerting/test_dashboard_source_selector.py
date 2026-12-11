"""Every dashboard reads Cloud or the telemetry archive through a dropdown.

`base._create_dashboard` applies `datasources.with_source_selector` to each
dashboard, so these tests render the dashboards the way Pulumi receives them.
A panel left on a fixed Cloud UID ignores the dropdown, and a log selector on a
Cloud-only label renders the archive panel empty; both read as "no data"
rather than as an error.
"""

import json
import re
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest

from ol_infrastructure.infrastructure.grafana_alerting.dashboards import base
from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    LOKI_DATASOURCE_REF,
    MIMIR_DATASOURCE_REF,
)

_VARIABLE_UIDS = {"prometheus": "${metrics_source}", "loki": "${logs_source}"}
_CLOUD_UIDS = {
    "prometheus": MIMIR_DATASOURCE_REF["uid"],
    "loki": LOKI_DATASOURCE_REF["uid"],
}


def _render() -> dict[str, dict[str, Any]]:
    with (
        mock.patch.object(base, "Dashboard") as dashboard,
        mock.patch.object(base, "Folder"),
    ):
        base.create(mock.Mock())
    return {
        call.args[0]: json.loads(call.kwargs["config_json"])
        for call in dashboard.call_args_list
    }


DASHBOARDS = _render()


def _nodes(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)


def _variables(dashboard: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {v["name"]: v for v in dashboard.get("templating", {}).get("list", [])}


def test_renders_every_dashboard() -> None:
    """A dashboard created outside _create_dashboard would skip the selector."""
    assert len(DASHBOARDS) >= 12


@pytest.mark.parametrize("name", sorted(DASHBOARDS))
def test_no_query_is_pinned_to_a_cloud_uid(name: str) -> None:
    """A panel left on a fixed Cloud UID ignores the archive selection."""
    pinned = [
        node
        for node in _nodes(DASHBOARDS[name])
        if node.get("uid") in _CLOUD_UIDS.values()
    ]
    assert pinned == []


@pytest.mark.parametrize("name", sorted(DASHBOARDS))
def test_dropdowns_match_the_sources_used_and_default_to_cloud(name: str) -> None:
    """The archive has gaps by design; nobody should land on it by default."""
    rendered = json.dumps(DASHBOARDS[name])
    variables = _variables(DASHBOARDS[name])
    for ds_type, uid in _VARIABLE_UIDS.items():
        variable = variables.get(uid[2:-1])
        if uid not in rendered:
            assert variable is None
            continue
        assert variable is not None
        assert variable["current"]["value"] == _CLOUD_UIDS[ds_type]
        assert variable["hide"] == 0


@pytest.mark.parametrize(
    "name", ["clickhouse-operator-dashboard", "clickhouse-keeper-dashboard"]
)
def test_vendored_clickhouse_datasource_is_the_shared_dropdown(name: str) -> None:
    """Upstream hides DS_PROMETHEUS and lets it fall to the default datasource."""
    variable = _variables(DASHBOARDS[name])["DS_PROMETHEUS"]
    assert variable["hide"] == 0
    assert variable["current"]["value"] == MIMIR_DATASOURCE_REF["uid"]
    assert "archive" in variable["regex"]


def test_source_dropdowns_offer_cloud_and_archive_only() -> None:
    """Datasource names as they are on the QA and Production stacks, 2026-12-08."""
    variables = _variables(DASHBOARDS["core-portfolio-performance-dashboard"])
    regexes = {
        v["query"]: re.compile(v["regex"].strip("/"))
        for v in variables.values()
        if v["type"] == "datasource"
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
        for ds_name in offered[ds_type]:
            assert regex.fullmatch(ds_name), ds_name
        for ds_name in hidden[ds_type]:
            assert not regex.fullmatch(ds_name), ds_name


# Stream labels both backends index. The archive ingests logs over OTLP and
# names the Kubernetes ones k8s_*; Cloud's collectors use the short names.
_SHARED_STREAM_LABELS = {"service_name", "service_namespace", "k8s_cluster_name"}
# The short and k8s_ name for one label, together, each also matching "" so the
# label the backend lacks passes. Either alone matches every container on the
# backend that lacks it.
_DUAL_MATCHER = re.compile(r'container=~"([^"|]+)\|", k8s_container_name=~"\1\|"')


def _log_queries(dashboard: dict[str, Any]) -> Iterator[str]:
    for node in _nodes(dashboard):
        if node.get("datasource", {}) == {"type": "loki", "uid": "${logs_source}"}:
            query = node.get("expr") or node.get("query")
            if isinstance(query, str):
                yield query


@pytest.mark.parametrize("name", sorted(DASHBOARDS))
def test_log_selectors_match_on_cloud_and_archive(name: str) -> None:
    """A Cloud-only label such as `namespace` renders the archive panel empty."""
    for query in _log_queries(DASHBOARDS[name]):
        for selector in re.findall(r"\{([^{}]*=[^{}]*)\}", query):
            if "{{" in selector or " ." in selector:
                continue  # a label_format template, not a stream selector
            rest = _DUAL_MATCHER.sub("", selector)
            labels = set(re.findall(r"(\w+)\s*[=!]~?", rest))
            assert labels <= _SHARED_STREAM_LABELS, (labels, query)
        # label_values({...}, <label>): the label listed must be shared too.
        for label in re.findall(r"label_values\(\{[^}]*\},\s*(\w+)\)", query):
            assert label in _SHARED_STREAM_LABELS, query
