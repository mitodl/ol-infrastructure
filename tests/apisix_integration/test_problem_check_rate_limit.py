"""The LMS problem_check rate limit, against a real APISIX.

Routes are built from the same helpers the edxapp stack uses
(``problem_check_route_exprs`` and ``problem_check_rate_limit_plugin`` in
src/ol_infrastructure/applications/edxapp/problem_check_rate_limit.py).
The match exprs are translated into route ``vars`` the way
apisix-ingress-controller 2.2.0 does (``ApisixRouteHTTPMatchExprs.ToVars``),
and a ``secretRef`` Secret's keys are merged into the plugin config as its
``buildPluginConfig`` does.

The enforcement routes swap the Redis policy for ``local`` so no Redis is
needed; which requests are counted, and under which key, does not depend on the
policy. A separate host carries the production-shaped Redis config pointed at
nothing, to prove APISIX accepts it and lets requests through when Redis is
unreachable.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any

import pytest
import urllib3

from ol_infrastructure.applications.edxapp.problem_check_rate_limit import (
    problem_check_rate_limit_plugin,
    problem_check_route_exprs,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = [requires_docker, pytest.mark.integration]

COOKIE = "mitx-test-edx-lms-sessionid"
LIMIT = 3
LMS_HOST = "lms.test"
REDIS_HOST_HEADER = "redis.test"
PROBLEM_CHECK = (
    "/courses/course-v1:MITx+8.02+2026_Fall/xblock/"
    "block-v1:MITx+8.02+2026_Fall+type@problem+block@prob-question_response"
    "/handler/xmodule_handler/problem_check"
)
_session_ids = itertools.count()
# Never checked: nothing listens at the Redis address the test config points at.
TEST_REDIS_PASSWORD = "not-a-secret"  # noqa: S105  # pragma: allowlist secret

# apisix-ingress-controller 2.2.0, api/v2/apisixroute_types.go
_SCOPE_TO_VAR = {"Path": lambda _: "uri", "Variable": lambda name: name}
_OP_TO_EXPR = {"Equal": "==", "RegexMatch": "~~"}


def _to_vars(exprs: list[dict[str, Any]]) -> list[list[str]]:
    result = []
    for expr in exprs:
        subject = expr["subject"]
        if subject["scope"] == "Cookie":
            var = f"cookie_{subject['name']}"
        else:
            var = _SCOPE_TO_VAR[subject["scope"]](subject.get("name"))
        result.append([var, _OP_TO_EXPR[expr["op"]], expr["value"]])
    return result


def _production_plugin_config() -> dict[str, Any]:
    plugin = problem_check_rate_limit_plugin(
        session_cookie_name=COOKIE,
        count=LIMIT,
        time_window=60,
        # Nothing listens here, so every Redis call fails.
        redis_host="127.0.0.1",
        redis_secret_name="unused",  # pragma: allowlist secret
    )
    # What secretRef merges in from the VSO-rendered Secret.
    return {**plugin.config, "redis_password": TEST_REDIS_PASSWORD}


def _local_plugin_config() -> dict[str, Any]:
    config = {
        key: value
        for key, value in _production_plugin_config().items()
        if not key.startswith("redis_")
    }
    config["policy"] = "local"
    return config


@pytest.fixture(scope="module")
def rate_limit_apisix(tmp_path_factory) -> Generator[str]:
    dead_upstream = {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}}
    route_vars = _to_vars(problem_check_route_exprs(COOKIE))
    routes = {
        "routes": [
            {
                "id": "lms-problem-check",
                "host": LMS_HOST,
                "uri": "/courses/*",
                "priority": 10,
                "vars": route_vars,
                "upstream": dead_upstream,
                "plugins": {"limit-count": _local_plugin_config()},
            },
            {
                "id": "lms-default",
                "host": LMS_HOST,
                "uri": "/*",
                "priority": 0,
                "upstream": dead_upstream,
            },
            {
                "id": "lms-problem-check-redis",
                "host": REDIS_HOST_HEADER,
                "uri": "/courses/*",
                "priority": 10,
                "vars": route_vars,
                "upstream": dead_upstream,
                "plugins": {"limit-count": _production_plugin_config()},
            },
        ]
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-rate-limit-conf"),
        routes,
        container_name="ol-apisix-integration-test-rate-limit",
    ) as base_url:
        yield base_url


@pytest.fixture
def send(rate_limit_apisix):
    def _send(
        *,
        method: str = "POST",
        path: str = PROBLEM_CHECK,
        session: str | None = None,
        host: str = LMS_HOST,
    ) -> tuple[int, dict[str, str]]:
        headers = {"Host": host}
        if session is not None:
            headers["Cookie"] = f"csrftoken=abc; {COOKIE}={session}"
        response = urllib3.PoolManager(retries=False).request(
            method,
            f"{rate_limit_apisix}{path}",
            headers=headers,
            redirect=False,
            timeout=10.0,
        )
        return response.status, dict(response.headers)

    return _send


def _new_session() -> str:
    return f"session-{next(_session_ids)}"


def test_session_is_rejected_with_429_past_the_limit(send):
    session = _new_session()
    statuses = [send(session=session)[0] for _ in range(LIMIT)]

    # 502: allowed through to the (dead) upstream.
    assert statuses == [502] * LIMIT
    status, headers = send(session=session)
    assert status == 429
    assert headers["X-RateLimit-Remaining"] == "0"


def test_each_session_has_its_own_counter(send):
    exhausted = _new_session()
    for _ in range(LIMIT + 1):
        send(session=exhausted)

    status, headers = send(session=_new_session())

    assert status == 502
    assert headers["X-RateLimit-Remaining"] == str(LIMIT - 1)


def test_request_without_session_cookie_is_not_limited(send):
    """Without the cookie limit-count would key on remote_addr, the Fastly edge
    many learners share. The route must not match at all instead.
    """
    results = [send() for _ in range(LIMIT * 2)]

    assert {status for status, _ in results} == {502}
    assert not any("X-RateLimit-Remaining" in headers for _, headers in results)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", PROBLEM_CHECK),
        ("POST", PROBLEM_CHECK.replace("problem_check", "problem_show")),
        ("POST", f"{PROBLEM_CHECK}/extra"),
    ],
)
def test_other_requests_fall_through_to_the_catch_all(send, method, path):
    session = _new_session()
    results = [
        send(method=method, path=path, session=session) for _ in range(LIMIT * 2)
    ]

    assert {status for status, _ in results} == {502}
    assert not any("X-RateLimit-Remaining" in headers for _, headers in results)


def test_production_redis_config_loads_and_fails_open(send):
    """APISIX accepts the rendered Redis config, and an unreachable Redis lets
    submissions through instead of failing them. That host has no catch-all, so
    a route APISIX rejected would answer 404.
    """
    session = _new_session()
    statuses = [
        send(session=session, host=REDIS_HOST_HEADER)[0] for _ in range(LIMIT * 2)
    ]

    assert statuses == [502] * (LIMIT * 2)
