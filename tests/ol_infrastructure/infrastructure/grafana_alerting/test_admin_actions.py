"""Tests for which log lines the high-risk admin action rules match."""

import ast
import re
from pathlib import Path
from typing import Any

import pytest
from pulumi import ResourceOptions

from ol_infrastructure.applications import airbyte
from ol_infrastructure.infrastructure.grafana_alerting.log_rules import admin_actions
from ol_infrastructure.saas import rootly

_CLUSTERS = 'cluster="data-production"'
_AIRBYTE_API = "api-airbyte.odl.mit.edu"
_AIRBYTE_WEB = "airbyte.odl.mit.edu"


def _action_read(expr: str, line: str) -> str | None:
    """Return the action a LogQL expression reads from ``line``."""
    for count in expr.split(" or "):
        filters = re.findall(r"(\|~|!~|\|=|\| regexp) `([^`]*)`", count)
        *line_filters, (_, label_parser) = filters
        assert all(operator != "| regexp" for operator, _ in line_filters)
        if all(
            pattern in line
            if operator == "|="
            else bool(re.search(pattern, line)) == (operator == "|~")
            for operator, pattern in line_filters
        ):
            match = re.search(label_parser, line)
            assert match
            return match["action"]
    return None


def _openmetadata_action(method: str, uri: str, status: int = 200) -> str | None:
    line = (
        f'{{"timestamp":1797800852173,"contentLength":902,"method":"{method}",'
        '"protocol":"HTTP/1.1","remoteAddress":"10.3.144.232","requestTime":112,'
        f'"uri":"{uri}","status":{status},"userAgent":"curl/8.21.0"}}'
    )
    return _action_read(admin_actions.openmetadata_expr(_CLUSTERS), line)


def _airbyte_line(  # noqa: PLR0913
    host: str,
    uri: str,
    status: int = 200,
    *,
    method: str = "POST",
    from_gateway: bool = False,
    user_agent: str = "curl/8.21.0",
) -> str:
    upstream = "-" if from_gateway else status
    address = "-" if from_gateway else "10.110.142.198:8001"
    return (
        'time_local="23/Dec/2026:16:16:34 +0000" body_bytes_sent=217'
        f" bytes_sent=571 client=192.0.2.1 host={host} remote_addr=192.0.2.1"
        " request_id=a70fd343214e4f9c5e9a540b5232a364"
        f" request_length=763 request_method={method} request_time=0.093"
        f' request_uri="{uri}" status={status} upstream_addr={address}'
        " upstream_connect_time=0.001 upstream_header_time=0.012"
        f" upstream_response_time=0.012 upstream_status={upstream}"
        f' http_referer="-" http_user_agent="{user_agent}" method={method}'
        f' request="{method} {uri} HTTP/1.1"'
    )


def _airbyte_action(host: str, uri: str, status: int = 200, **line: Any) -> str | None:
    return _action_read(
        admin_actions.airbyte_expr(_CLUSTERS), _airbyte_line(host, uri, status, **line)
    )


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
        ("PUT", "/api/v1/users", "users"),
        ("GET", "/api/v1/automations/workflows?limit=10", None),
        ("GET", "/api/v1/users?limit=10", None),
        ("PUT", "/api/v1/users/security/token", None),
        ("POST", "/api/v1/users/login", None),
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
            _AIRBYTE_API,
            "/api/v1/source_definitions/create_custom",
            "source_definitions/create_custom",
        ),
        (
            _AIRBYTE_WEB,
            "/v1/destination_definitions/create_custom",
            "destination_definitions/create_custom",
        ),
        (_AIRBYTE_API, "/v1/dataplanes/token", "dataplanes/token"),
        (_AIRBYTE_API, "/api/v1/sources/update", "sources/update"),
        (_AIRBYTE_WEB, "/api/v1/sources/update", None),
        (_AIRBYTE_WEB, "/api/v1/source_definitions/update", None),
        (_AIRBYTE_API, "/api/public/v1/sources/0b1c", "sources"),
        (_AIRBYTE_API, "/api/public/v1/destinations", "destinations"),
        (_AIRBYTE_API, "/api/public/v1/jobs", None),
        (_AIRBYTE_API, "/api/v1/connections/get", None),
        ("learn.mit.edu", "/api/v1/dataplanes/token", None),
    ],
)
def test_airbyte_actions(host: str, uri: str, action: str | None) -> None:
    """Changes staff make in the UI count only on the API host."""
    assert _airbyte_action(host, uri) == action


def test_airbyte_reads_do_not_count() -> None:
    """Dagster reads destinations through the public API all day."""
    uri = "/api/public/v1/destinations/0b1c"
    assert _airbyte_action(_AIRBYTE_API, uri, method="GET") is None
    assert _airbyte_action(_AIRBYTE_API, uri, method="PATCH") == "destinations"


@pytest.mark.parametrize("status", [401, 404, 405, 415, 502, 504])
def test_requests_without_a_sign_in_do_not_count(status: int) -> None:
    """Applications give these answers to a stranger."""
    workflows = "/api/v1/automations/workflows"
    assert _openmetadata_action("POST", workflows, status) is None
    assert _airbyte_action(_AIRBYTE_API, "/api/v1/sources/update", status) is None


def test_only_the_applications_own_403_counts() -> None:
    """The gateway answers 403 to anybody on the paths it blocks."""
    workflows = "/api/v1/automations/workflows"
    assert _openmetadata_action("POST", workflows, 403) == "automations/workflows"
    token = "/api/v1/dataplanes/token"  # noqa: S105
    assert _airbyte_action(_AIRBYTE_WEB, token, 403) == "dataplanes/token"
    assert _airbyte_action(_AIRBYTE_API, token, 403, from_gateway=True) is None
    assert _airbyte_action(_AIRBYTE_WEB, token, 302, from_gateway=True) is None


@pytest.mark.parametrize(
    ("uri", "action"),
    [
        (
            "/api/v1/source_definitions/create_custom",
            "source_definitions/create_custom",
        ),
        (
            "/api/v1/connector_builder_projects/create",
            "connector_builder_projects",
        ),
        ("/api/v1/dataplanes/token", "dataplanes/token"),
        ("/api/public/v1/workspaces/0b1c/definitions/sources", "definitions"),
    ],
)
def test_calls_the_gateway_blocks_raise_only_the_warning(uri: str, action: str) -> None:
    """The blocked rule counts what the paging rule leaves out, and nothing else."""

    blocked = _airbyte_line(_AIRBYTE_API, uri, 403, from_gateway=True)
    answered = _airbyte_line(_AIRBYTE_API, uri, 403)
    blocked_rule = admin_actions.airbyte_blocked_expr(_CLUSTERS)
    paging_rule = admin_actions.airbyte_expr(_CLUSTERS)
    assert _action_read(blocked_rule, blocked) == action
    assert _action_read(paging_rule, blocked) is None
    assert _action_read(blocked_rule, answered) is None


def test_headers_cannot_change_which_rule_matches() -> None:
    """A caller picks the User-Agent, which the line has after the real fields."""
    token = "/api/v1/dataplanes/token"  # noqa: S105
    blocked = _airbyte_line(
        _AIRBYTE_API,
        token,
        403,
        from_gateway=True,
        user_agent="x upstream_status=200 ",
    )
    assert _action_read(admin_actions.airbyte_expr(_CLUSTERS), blocked) is None
    update = "/api/v1/sources/update"
    hidden = _airbyte_action(_AIRBYTE_API, update, user_agent="x status=401 ")
    assert hidden == "sources/update"
    forged = _airbyte_line(
        _AIRBYTE_API, token, user_agent="x status=403 upstream_addr=- "
    )
    assert _action_read(admin_actions.airbyte_blocked_expr(_CLUSTERS), forged) is None


def test_a_retried_request_counts() -> None:
    """Nginx lists each upstream it tried."""
    line = _airbyte_line(_AIRBYTE_API, "/api/v1/sources/update").replace(
        "upstream_addr=10.110.142.198:8001",
        "upstream_addr=10.110.142.197:8001, 10.110.142.198:8001",
    )
    line = line.replace("upstream_status=200", "upstream_status=502, 200")
    assert _action_read(admin_actions.airbyte_expr(_CLUSTERS), line) == "sources/update"


def _denied_airbyte_paths() -> list[str]:
    """Return an example of each path that the gateway's deny routes refuse."""
    tree = ast.parse((Path(airbyte.__path__[0]) / "__main__.py").read_text())
    paths = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        arguments = {keyword.arg: keyword.value for keyword in call.keywords}
        name = arguments.get("route_name")
        if isinstance(name, ast.Constant) and "-deny-" in str(name.value):
            paths += ast.literal_eval(arguments["paths"])
    # An expression narrows this route to a workspace's definitions.
    return [
        path.replace("workspaces/*", "workspaces/0b1c/definitions/*").replace("*", "/x")
        for path in paths
    ]


def test_every_path_the_gateway_denies_raises_the_warning() -> None:
    """A path added to the deny routes needs adding to the rule."""
    paths = _denied_airbyte_paths()
    assert "/api/v1/actor_definitions//x" in paths
    assert "/api/v1/service_accounts/token/x" in paths
    blocked_rule = admin_actions.airbyte_blocked_expr(_CLUSTERS)
    missed = [
        path
        for path in paths
        if not _action_read(
            blocked_rule, _airbyte_line(_AIRBYTE_API, path, 403, from_gateway=True)
        )
    ]
    assert not missed


@pytest.mark.parametrize(
    ("expr", "line"),
    [
        (
            admin_actions.rejected_archive_expr(_CLUSTERS),
            '{"event": "Course import course-v1:A+B+C: Unsafe archive file",'
            ' "level": "error", "logger": "cms.djangoapps.contentstore.tasks"}',
        ),
        (
            admin_actions.import_burst_expr(_CLUSTERS),
            '{"event": "Task cms.djangoapps.contentstore.tasks.import_olx[3a47f8ec]'
            ' received", "level": "info", "logger": "celery.worker.strategy"}',
        ),
    ],
)
def test_studio_lines_match(expr: str, line: str) -> None:
    """The line filters are text Studio logs."""
    filters = re.findall(r"\|= `([^`]*)`", expr)
    assert filters
    assert all(text in line for text in filters)


def _rules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    monkeypatch.setattr(
        admin_actions.alerting,
        "RuleGroup",
        lambda _name, **kwargs: groups.append(kwargs),
    )
    admin_actions.create("folder", lambda expr: [expr], ResourceOptions())  # type: ignore[list-item]
    return {rule.name: rule for rule in groups[0]["rules"]}


def test_each_action_warns_outside_production_and_is_critical_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every rule reads the clusters its severity is for."""
    rules = _rules(monkeypatch)
    assert rules.pop("AirbyteBlockedActionWarning").labels["severity"] == "warning"
    names = {re.sub("(Warning|Critical)$", "", name) for name in rules}
    assert names == {
        "AirbyteHighRiskAction",
        "OpenMetadataHighRiskAction",
        "StudioImportBurst",
        "StudioUnsafeArchiveRejected",
    }
    for name in names:
        for severity, other, clusters in (
            ("Warning", "-production", ".*-(ci|qa)"),
            ("Critical", "(ci|qa)", ".*-production"),
        ):
            rule = rules[f"{name}{severity}"]
            assert rule.labels["severity"] == severity.lower()
            (expr,) = rule.datas
            assert f'cluster=~"{clusters}"' in expr
            assert other not in expr


def test_rootly_pages_for_the_data_platform_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The condition that pages at any hour lists both Critical rules."""
    routes = (Path(rootly.__path__[0]) / "__main__.py").read_text()
    (condition,) = re.findall(
        r'"propertyFieldValues": \[([^\]]*PodLookedUpExfiltrationService[^\]]*)\]',
        routes,
    )
    paged = set(re.findall(r'"(\w+)"', condition))
    assert {
        "AirbyteHighRiskActionCritical",
        "OpenMetadataHighRiskActionCritical",
    } <= paged & set(_rules(monkeypatch))
