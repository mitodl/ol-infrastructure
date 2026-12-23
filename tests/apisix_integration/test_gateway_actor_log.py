"""The signed-in user of a write reaches the log of a real APISIX.

openid-connect needs an identity provider, so a pre-function stands in for it and
sets X-Userinfo in the rewrite phase, as the plugin does after a login.
"""

from __future__ import annotations

import base64
import json
import subprocess
import time

import pytest
import urllib3

from ol_infrastructure.components.services.apisix import gateway_actor_log_plugin
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = [requires_docker, pytest.mark.integration]

CONTAINER = "ol-apisix-integration-test-actor-log"
LOG_WAIT_SECONDS = 10
USERINFO = base64.b64encode(
    json.dumps({"preferred_username": 'jo"e\nx', "sub": "abc-123"}).encode()
).decode()

FORGED = {"X-Userinfo": base64.b64encode(b'{"sub":"forged"}').decode()}
OBJECT_ID = "0f45accf-fd73-4c0c-b44f-a872402460b5"
HTTP = urllib3.PoolManager(retries=False)


def _pre_function(body: str) -> dict:
    return {
        "serverless-pre-function": {
            "phase": "rewrite",
            "functions": [f"return function(conf, ctx) {body} end"],
        }
    }


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    actor_log = gateway_actor_log_plugin()
    plugins = {actor_log.name: actor_log.config}
    itself = {"type": "roundrobin", "nodes": {"127.0.0.1:9080": 1}}
    login = (
        f'require("apisix.core").request.set_header(ctx, "X-Userinfo", "{USERINFO}")'
    )
    routes = {
        "routes": [
            {
                "id": "app",
                "uri": "/app/*",
                "upstream": itself,
                "plugins": {
                    **plugins,
                    **_pre_function(login),
                    "proxy-rewrite": {"uri": "/upstream"},
                },
            },
            {
                "id": "slow",
                "uri": "/slow/*",
                "upstream": itself,
                "plugins": {
                    **plugins,
                    **_pre_function(login),
                    "proxy-rewrite": {"uri": "/slow-upstream"},
                },
            },
            {
                "id": "slow-upstream",
                "uri": "/slow-upstream",
                "upstream": itself,
                "plugins": _pre_function("ngx.sleep(2) ngx.exit(204)"),
            },
            {
                "id": "refused",
                "uri": "/refused/*",
                "upstream": itself,
                "plugins": {**plugins, **_pre_function("ngx.exit(403)")},
            },
            {
                "id": "upstream",
                "uri": "/upstream",
                "upstream": itself,
                "plugins": _pre_function("ngx.exit(204)"),
            },
        ]
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-actor-conf"), routes, container_name=CONTAINER
    ) as base_url:
        yield base_url


def _actor_lines(path: str) -> list[tuple[dict, str]]:
    """Return the actor entries for one path, waiting for the first to appear."""
    deadline = time.monotonic() + LOG_WAIT_SECONDS
    while True:
        logs = subprocess.run(  # noqa: S603
            ["docker", "logs", CONTAINER],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        found = [
            (json.JSONDecoder().raw_decode(line.split("gateway_actor ", 1)[1])[0], line)
            for line in (logs.stdout + logs.stderr).splitlines()
            if "gateway_actor {" in line
        ]
        found = [entry for entry in found if entry[0]["path"].startswith(path)]
        if found or time.monotonic() > deadline:
            return found
        time.sleep(0.2)


def test_write_is_logged_with_user_and_object_but_no_body_secrets(gateway):
    body = {"connectionId": OBJECT_ID, "password": "hunter2", "tokenId": "hunter3"}

    response = HTTP.request(
        "POST", f"{gateway}/app/write", json=body, headers=FORGED, timeout=10.0
    )

    assert response.status == 204
    ((actor, line),) = _actor_lines("/app/write")
    request_id = actor.pop("request_id")
    assert request_id in line.split("}", 1)[1]
    assert actor == {
        "user": 'jo"e\nx',
        "sub": "abc-123",
        "host": "127.0.0.1",
        "method": "POST",
        "status": "204",
        "ids": f"connectionId={OBJECT_ID}",
        "path": "/app/write",
    }
    assert "hunter" not in line


def test_reads_and_requests_refused_before_login_are_not_logged(gateway):
    assert HTTP.request("GET", f"{gateway}/app/read", timeout=10.0).status == 204
    refused = HTTP.request("POST", f"{gateway}/refused/x", headers=FORGED, timeout=10.0)
    assert refused.status == 403
    # A later write is the signal that the lines above would have been written.
    HTTP.request("POST", f"{gateway}/app/after-refused", timeout=10.0)

    assert _actor_lines("/app/after-refused")
    logged = {actor["path"] for actor, _ in _actor_lines("/")}
    assert not logged & {"/app/read", "/refused/x"}


def test_write_is_logged_when_the_client_disconnects_first(gateway):
    with pytest.raises(urllib3.exceptions.TimeoutError):
        HTTP.request("POST", f"{gateway}/slow/write", timeout=0.5)

    ((actor, _),) = _actor_lines("/slow/write")
    assert actor["user"] == 'jo"e\nx'
    assert actor["status"] == "499"


def test_long_path_does_not_cut_the_entry(gateway):
    path = "/app/long" + "a" * 3000
    HTTP.request("POST", f"{gateway}{path}?x={'b' * 3000}", timeout=10.0)

    ((actor, _),) = _actor_lines("/app/long")
    assert actor["path"] == path[:512]
    assert actor["user"] == 'jo"e\nx'
