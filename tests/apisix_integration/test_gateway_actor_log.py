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

NULL_NAME = base64.b64encode(
    json.dumps({"preferred_username": None, "email": "jo@example.com"}).encode()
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


def _login(userinfo: str) -> str:
    return f'require("apisix.core").request.set_header(ctx, "X-Userinfo", "{userinfo}")'


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    actor_log = gateway_actor_log_plugin()
    plugins = {actor_log.name: actor_log.config}
    itself = {"type": "roundrobin", "nodes": {"127.0.0.1:9080": 1}}
    login = _login(USERINFO)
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
                "id": "null-name",
                "uri": "/null-name/*",
                "upstream": itself,
                "plugins": {
                    **plugins,
                    **_pre_function(_login(NULL_NAME)),
                    "proxy-rewrite": {"uri": "/upstream"},
                },
            },
            {
                "id": "retried",
                "uri": "/retried/*",
                "upstream": {
                    "type": "roundrobin",
                    "nodes": {"127.0.0.1:9080": 1, "127.0.0.1:1": 1},
                    "retries": 1,
                },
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
        "ids_note": "",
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


@pytest.mark.parametrize("padding", [20_000, 2_000_000])
def test_object_is_logged_from_a_body_nginx_wrote_to_disk(gateway, padding):
    path = f"/app/large-{padding}"
    body = {"syncCatalog": "x" * padding, "connectionId": OBJECT_ID}

    HTTP.request("POST", f"{gateway}{path}", json=body, timeout=10.0)

    ((actor, _),) = _actor_lines(path)
    assert actor["ids"] == f"connectionId={OBJECT_ID}"


def test_crafted_keys_cannot_add_or_quietly_hide_ids(gateway):
    fake = f"connectionId={OBJECT_ID} zId"
    HTTP.request("POST", f"{gateway}/app/fake", json={fake: OBJECT_ID}, timeout=10.0)
    decoys = {f"a{'b' * i}Id": OBJECT_ID for i in range(30)}
    HTTP.request("POST", f"{gateway}/app/decoys", json=decoys, timeout=10.0)

    ((actor, _),) = _actor_lines("/app/fake")
    assert actor["ids"] == ""
    ((actor, _),) = _actor_lines("/app/decoys")
    assert len(actor["ids"].split()) == 24
    assert actor["ids_note"] == "6 more not shown"


def test_null_username_falls_back_to_the_email(gateway):
    HTTP.request("POST", f"{gateway}/null-name/write", timeout=10.0)

    ((actor, _),) = _actor_lines("/null-name/write")
    assert actor["user"] == "jo@example.com"
    assert actor["sub"] == ""


def test_retried_request_succeeds_and_is_logged_once(gateway):
    """APISIX reruns some phases on a retry, where the body can't be read."""
    paths = [f"/retried/{i}" for i in range(6)]

    for path in paths:
        response = HTTP.request(
            "POST", f"{gateway}{path}", json={"connectionId": OBJECT_ID}, timeout=10.0
        )
        assert response.status == 204

    for path in paths:
        ((actor, _),) = _actor_lines(path)
        assert actor["ids"] == f"connectionId={OBJECT_ID}"


def test_extra_headers_cannot_hide_or_replace_the_user(gateway):
    headers = {f"X-Pad-{i}": "1" for i in range(150)}
    headers["X_Userinfo"] = FORGED["X-Userinfo"]

    response = HTTP.request(
        "POST", f"{gateway}/app/many-headers", headers=headers, timeout=10.0
    )

    assert response.status == 204
    ((actor, _),) = _actor_lines("/app/many-headers")
    assert (actor["user"], actor["sub"]) == ('jo"e\nx', "abc-123")


def test_long_path_does_not_cut_the_entry(gateway):
    path = "/app/long" + "a" * 3000
    HTTP.request("POST", f"{gateway}{path}?x={'b' * 3000}", timeout=10.0)

    ((actor, _),) = _actor_lines("/app/long")
    assert actor["path"] == path[:512]
    assert actor["user"] == 'jo"e\nx'
