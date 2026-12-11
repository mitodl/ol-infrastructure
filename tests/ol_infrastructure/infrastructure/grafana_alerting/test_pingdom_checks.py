"""The Pingdom provider adopts a live check by name instead of duplicating it.

The checks predate Pulumi state and `pulumi import` cannot adopt a Python
dynamic resource (ADR 0010), so the first pipeline run that registers them
goes through `create()`. A POST there would duplicate every live check.
"""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pulumi import ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting import pingdom_checks
from ol_infrastructure.infrastructure.grafana_alerting.pingdom_checks import (
    _PingdomCheckProvider,
)

PROPS: dict[str, Any] = {
    "api_token": "token",
    "name": "xPro LMS Production",
    "host": "courses.xpro.mit.edu",
    "url": "/heartbeat",
    "resolution": 1,
    "probe_filters": ["region:NA", "region:EU"],
    "tags": ["production", "xpro"],
    "integrationids": [142907],
    "paused": False,
    "check_id": None,
}


def _response(payload: dict[str, Any]) -> MagicMock:
    response = MagicMock()
    response.json.return_value = payload
    return response


def _listing(*checks: tuple[int, str], total: int | None = None) -> MagicMock:
    return _response(
        {
            "checks": [{"id": i, "name": n} for i, n in checks],
            "counts": {"total": len(checks) if total is None else total},
        }
    )


def test_create_refuses_a_truncated_listing() -> None:
    with patch.object(pingdom_checks, "requests") as requests:
        requests.get.return_value = _listing((14553655, "xPro Production"), total=60)
        requests.post.return_value = _response({"check": {"id": 99}})
        with pytest.raises(ValueError, match="1 of 60"):
            _PingdomCheckProvider().create(PROPS)

    requests.put.assert_not_called()
    requests.post.assert_not_called()


def test_create_adopts_the_live_check_with_the_same_name() -> None:
    with patch.object(pingdom_checks, "requests") as requests:
        requests.get.return_value = _listing(
            (14553655, "xPro Production"), (14553656, "xPro LMS Production")
        )
        result = _PingdomCheckProvider().create(PROPS)

    requests.post.assert_not_called()
    requests.put.assert_called_once()
    assert requests.put.call_args.args[0].endswith("/checks/14553656")
    body = requests.put.call_args.kwargs["json"]
    assert "type" not in body
    assert body["integrationids"] == [142907]
    assert result.id == "14553656"
    assert result.outs == {**PROPS, "check_id": "14553656"}


def test_create_posts_when_no_live_check_has_the_name() -> None:
    with patch.object(pingdom_checks, "requests") as requests:
        requests.get.return_value = _listing((14553655, "xPro Production"))
        requests.post.return_value = _response({"check": {"id": 99}})
        result = _PingdomCheckProvider().create(PROPS)

    requests.put.assert_not_called()
    requests.post.assert_called_once()
    assert requests.post.call_args.kwargs["json"]["type"] == "http"
    assert result.id == "99"


def test_create_refuses_to_pick_between_duplicate_names() -> None:
    with patch.object(pingdom_checks, "requests") as requests:
        requests.get.return_value = _listing(
            (1, "xPro LMS Production"), (2, "xPro LMS Production")
        )
        with pytest.raises(ValueError, match="delete the duplicates"):
            _PingdomCheckProvider().create(PROPS)

    requests.put.assert_not_called()
    requests.post.assert_not_called()


def test_declared_check_names_are_unique() -> None:
    names = [check.job for check in pingdom_checks._CHECKS]
    assert len(names) == len(set(names))


def test_resource_names_are_unique() -> None:
    names = [pingdom_checks._resource_name(c.job) for c in pingdom_checks._CHECKS]
    assert len(names) == len(set(names))


@pytest.mark.parametrize(
    ("job", "resource_name"),
    [
        ("Airbyte QA", "airbyte-qa-pingdom"),
        ("SSO Production - Apps Realm", "sso-production-apps-realm-pingdom"),
        ("MITx Online Open edX Production", "mitx-online-open-edx-production-pingdom"),
    ],
)
def test_resource_names_are_pinned(job: str, resource_name: str) -> None:
    assert pingdom_checks._resource_name(job) == resource_name


def test_checks_are_never_deleted_from_pingdom() -> None:
    assert "delete" not in vars(_PingdomCheckProvider)
    with patch.object(pingdom_checks.Resource, "__init__", return_value=None) as init:
        pingdom_checks._PingdomCheck(
            "airbyte-qa-pingdom",
            api_token="token",
            name="Airbyte QA",
            host="airbyte-qa.odl.mit.edu",
            url="/api/v1/health",
            resolution=1,
            probe_filters=["region:NA"],
            tags=["qa", "airbyte"],
            integrationids=[],
            opts=ResourceOptions(retain_on_delete=False),
        )
    assert init.call_args.args[3].retain_on_delete is True


def test_only_production_checks_carry_integrations() -> None:
    declared: list[dict[str, Any]] = []
    with patch.object(
        pingdom_checks,
        "_PingdomCheck",
        side_effect=lambda resource_name, **kwargs: declared.append(
            {"resource_name": resource_name, **kwargs}
        ),
    ):
        pingdom_checks.create(api_token="token", integration_ids=[142907])

    assert len(declared) == len(pingdom_checks._CHECKS)
    for check, kwargs in zip(pingdom_checks._CHECKS, declared, strict=True):
        expected = [142907] if check.labels["env"] == "production" else []
        assert kwargs["integrationids"] == expected, check.job
        assert kwargs["resource_name"] == pingdom_checks._resource_name(kwargs["name"])
