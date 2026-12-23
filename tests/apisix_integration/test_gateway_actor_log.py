"""The signed-in user of a write reaches the log of a real APISIX.

openid-connect needs an identity provider, so a pre-function stands in for it and
sets X-Userinfo in the rewrite phase, as the plugin does after a login.
"""

from __future__ import annotations

import base64
import json
import re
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


def _actor_lines() -> list[tuple[dict, str]]:
    logs = subprocess.run(  # noqa: S603
        ["docker", "logs", CONTAINER],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    lines = (logs.stdout + logs.stderr).splitlines()
    return [
        (json.JSONDecoder().raw_decode(line.split("gateway_actor ", 1)[1])[0], line)
        for line in lines
        if "gateway_actor {" in line
    ]


def test_only_proxied_writes_are_logged_with_the_user(gateway):
    http = urllib3.PoolManager(retries=False)
    forged = {"X-Userinfo": base64.b64encode(b'{"sub":"forged"}').decode()}

    assert http.request("GET", f"{gateway}/app/read", timeout=10.0).status == 204
    assert (
        http.request(
            "POST", f"{gateway}/refused/x", headers=forged, timeout=10.0
        ).status
        == 403
    )
    assert (
        http.request("POST", f"{gateway}/app/write?token=s3cret", timeout=10.0).status
        == 204
    )

    deadline = time.monotonic() + LOG_WAIT_SECONDS
    while not (found := _actor_lines()) and time.monotonic() < deadline:
        time.sleep(0.2)
    ((actor, line),) = found
    assert actor == {
        "user": 'jo"e\nx',
        "sub": "abc-123",
        "host": "127.0.0.1",
        "method": "POST",
        "path": "/app/write",
        "status": "204",
    }
    assert "s3cret" not in line.split("gateway_actor ", 1)[1].split("}", 1)[0]
    assert re.search(r'request_id: "\w+"', line)
