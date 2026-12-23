"""Tests for which log lines the high-risk admin action rules match."""

import re
from pathlib import Path
from typing import Any

import pytest
from pulumi import ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting.log_rules import admin_actions
from ol_infrastructure.saas import rootly

_CLUSTERS = 'cluster=~".*-production"'


def _action_read(expr: str, line: str) -> str | None:
    """Return the action one LogQL count expression reads from ``line``."""
    line_filter, *_, label_parser = re.findall(r"`([^`]*)`", expr)
    assert line_filter == label_parser
    for operator, pattern in re.findall(r"(!=|!~) `([^`]*)`", expr):
        excluded = pattern in line if operator == "!=" else re.search(pattern, line)
        if excluded:
            return None
    match = re.search(line_filter, line)
    return match["action"] if match else None


def _openmetadata_action(method: str, uri: str, status: int = 200) -> str | None:
    line = (
        f'{{"method":"{method}","uri":"{uri}","protocol":"HTTP/1.1","status":{status}}}'
    )
    return _action_read(admin_actions.openmetadata_expr(_CLUSTERS), line)


def _airbyte_action(host: str, uri: str, status: int = 200) -> str | None:
    line = (
        f"client=10.0.0.1 host={host} remote_addr=10.0.0.1 request_method=POST"
        f' request_uri="{uri}" status={status} upstream_status={status}'
    )
    actions = [
        _action_read(expr, line)
        for expr in admin_actions.airbyte_expr(_CLUSTERS).split(" or ")
    ]
    return next((action for action in actions if action), None)


@pytest.mark.parametrize(
    ("method", "uri", "action"),
    [
        ("POST", "/api/v1/automations/workflows", "automations/workflows"),
        (
            "POST",
            "/api/v1/automations/workflows/trigger/0b1c",
            "automations/workflows",
        ),
        ("PUT", "/api/v1/users/generateToken/0b1c", "users/generateToken"),
        ("PUT", "/api/v1/bots", "bots"),
        ("GET", "/api/v1/automations/workflows?limit=10", None),
        ("PUT", "/api/v1/users/security/token", None),
        ("PATCH", "/api/v1/users/0b1c", None),
    ],
)
def test_openmetadata_actions(method: str, uri: str, action: str | None) -> None:
    """Only writes to the listed paths count, under one label per path."""
    assert _openmetadata_action(method, uri) == action


@pytest.mark.parametrize(
    ("host", "uri", "action"),
    [
        (
            "api-airbyte.odl.mit.edu",
            "/api/v1/source_definitions/create_custom",
            "source_definitions/create_custom",
        ),
        (
            "airbyte.odl.mit.edu",
            "/v1/destination_definitions/create_custom",
            "destination_definitions/create_custom",
        ),
        ("api-airbyte.odl.mit.edu", "/v1/dataplanes/token", "dataplanes/token"),
        ("api-airbyte.odl.mit.edu", "/api/v1/sources/update", "sources/update"),
        ("airbyte.odl.mit.edu", "/api/v1/sources/update", None),
        ("airbyte.odl.mit.edu", "/api/v1/source_definitions/update", None),
        ("api-airbyte.odl.mit.edu", "/api/v1/connections/get", None),
        ("learn.mit.edu", "/api/v1/dataplanes/token", None),
    ],
)
def test_airbyte_actions(host: str, uri: str, action: str | None) -> None:
    """Changes staff make in the UI count only on the API host."""
    assert _airbyte_action(host, uri) == action


def test_unauthenticated_requests_are_left_out_and_refused_ones_count() -> None:
    """A 401 is a stranger; a 403 is somebody signed in."""
    workflows = "/api/v1/automations/workflows"
    assert _openmetadata_action("POST", workflows, 401) is None
    assert _openmetadata_action("POST", workflows, 403) == "automations/workflows"
    host, token = "api-airbyte.odl.mit.edu", "/api/v1/dataplanes/token"
    assert _airbyte_action(host, token, 401) is None
    assert _airbyte_action(host, token, 302) is None
    assert _airbyte_action(host, token, 403) == "dataplanes/token"


def test_rootly_pages_for_the_data_platform_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The names saas/rootly matches are names of Critical rules."""
    groups: list[dict[str, Any]] = []
    monkeypatch.setattr(
        admin_actions.alerting,
        "RuleGroup",
        lambda _name, **kwargs: groups.append(kwargs),
    )
    admin_actions.create("folder", lambda expr: [expr], ResourceOptions())  # type: ignore[list-item]
    rules = {rule.name: rule for rule in groups[0]["rules"]}
    assert len(rules) == 8
    routes = (Path(rootly.__path__[0]) / "__main__.py").read_text()
    for name in ("AirbyteHighRiskActionCritical", "OpenMetadataHighRiskActionCritical"):
        assert rules[name].labels["severity"] == "critical"
        assert f'"{name}"' in routes
