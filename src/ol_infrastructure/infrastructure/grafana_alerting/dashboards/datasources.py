"""Shared Grafana datasource references for the dashboards package.

Every Grafana Cloud stack provisions its own Mimir/Loki datasource under
these same generic UIDs (see metric_rules/base.py and log_rules/base.py).
The per-stack slug (e.g. grafanacloud-mitolci-prom) is only the datasource
*name*; referencing it as a UID fails with "data source not found".

Kept in its own module, rather than in base.py, so individual dashboard
sub-modules can import a specific datasource ref directly without a circular
import back through base.py (which imports every sub-module).
"""

import json
from typing import Any

MIMIR_DATASOURCE_REF = {"type": "prometheus", "uid": "grafanacloud-prom"}
LOKI_DATASOURCE_REF = {"type": "loki", "uid": "grafanacloud-logs"}

# Traces live in a per-stack Tempo instance registered the same way. Checked
# 2026-09-17 against all three stacks: the datasource *names* differ
# (grafanacloud-mitolci-traces, grafanacloud-mitolqa-traces,
# grafanacloud-mitolproduction-traces) but the UID is `grafanacloud-traces` on
# each, so a dashboard referencing it renders on whichever stack it lands in.
TEMPO_DATASOURCE_REF = {"type": "tempo", "uid": "grafanacloud-traces"}

# Dropdowns that let a reader point a dashboard at the telemetry archive
# (ADR-0014) for ranges past Cloud's 31 days. They default to Cloud, so a
# dashboard opens on the data that is complete; the archive drops data rather
# than delay Cloud, so its gaps are not outages. The regexes match datasource
# *names*: `grafanacloud-<stack>-prom|logs` and the archive's
# `Mimir|Loki (archive, <retention>)`. CI has no archive, so there the
# dropdowns hold Cloud alone.
_SOURCE_VARIABLES = {
    "prometheus": (
        "metrics_source",
        "Metrics",
        r"grafanacloud-.+-prom|Mimir \(archive.*",
    ),
    "loki": ("logs_source", "Logs", r"grafanacloud-.+-logs|Loki \(archive.*"),
}
_CLOUD_REFS = {
    MIMIR_DATASOURCE_REF["uid"]: "prometheus",
    LOKI_DATASOURCE_REF["uid"]: "loki",
}


def _point_at_variables(node: Any) -> Any:
    if isinstance(node, dict):
        if set(node) == {"type", "uid"} and node["uid"] in _CLOUD_REFS:
            return {
                "type": node["type"],
                "uid": f"${{{_SOURCE_VARIABLES[node['type']][0]}}}",
            }
        return {key: _point_at_variables(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_point_at_variables(item) for item in node]
    return node


def source_variable(ds_type: str) -> dict[str, Any]:
    """Build the Cloud/archive dropdown for one datasource type, defaulting to Cloud."""
    name, label, regex = _SOURCE_VARIABLES[ds_type]
    cloud_uid = next(uid for uid, kind in _CLOUD_REFS.items() if kind == ds_type)
    return {
        "name": name,
        "label": label,
        "type": "datasource",
        "query": ds_type,
        "regex": f"/^({regex})$/",
        "current": {"text": "Grafana Cloud", "value": cloud_uid},
        "hide": 0,
        "refresh": 1,
        "includeAll": False,
        "multi": False,
        "options": [],
    }


def with_source_selector(dashboard: dict[str, Any]) -> dict[str, Any]:
    """Make every Cloud Mimir and Loki query follow a Cloud/archive dropdown.

    Only the dropdowns a dashboard's queries use are added. Metrics carry the
    same names and labels on both backends. Log queries must select only
    labels both index: the archive receives logs over OTLP, so its streams
    carry `k8s_namespace_name` and `k8s_container_name` where Cloud's carry
    `namespace` and `container`; `service_name`, `service_namespace` and
    `k8s_cluster_name` are on both. Tempo is left alone; the archive has no
    traces.
    """
    dashboard = _point_at_variables(dashboard)
    rendered = json.dumps(dashboard)
    variables = [
        source_variable(ds_type)
        for ds_type, (name, _, _) in _SOURCE_VARIABLES.items()
        if f"${{{name}}}" in rendered
    ]
    templating = dashboard.setdefault("templating", {}).setdefault("list", [])
    dashboard["templating"]["list"] = variables + templating
    return dashboard
