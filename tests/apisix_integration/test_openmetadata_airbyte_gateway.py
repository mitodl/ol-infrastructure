"""OpenMetadata's key on the Airbyte API host, against a real APISIX.

The gateway signs in to Airbyte as the instance admin on this route, so the key has
to open the connector's reads and nothing else. The upstream here answers with the
request as Airbyte would receive it.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest
import urllib3

from ol_infrastructure.applications.airbyte.openmetadata_gateway import (
    OPENMETADATA_KEY_HEADER,
    OPENMETADATA_PATH_PREFIX,
    openmetadata_admin_client_secret_data,
    openmetadata_route_plugins,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = [requires_docker, pytest.mark.integration]

KEY = "openmetadata-test-key"
OTHER_CONSUMER_KEY = "tika-test-key"
CLIENT_ID = "admin-client-id"
CLIENT_SECRET = "admin-client-secret"  # noqa: S105  # pragma: allowlist secret
ID = "0f2c1f4e-5b1f-4c35-9a53-0d7a3a0e6b11"
SELF = "http://127.0.0.1:9080"

# Counts sign-ins, so a test can tell a cached token from a new one. A token names the
# credential it was issued for.
SIGN_IN_LUA = """
local issued = 0
return function()
    ngx.req.read_body()
    local sent = require("cjson").decode(ngx.req.get_body_data())
    if sent.client_secret ~= "admin-client-secret" then ngx.exit(401) end
    issued = issued + 1
    ngx.header["Content-Type"] = "application/json"
    ngx.say(require("cjson").encode({
        access_token = sent.client_id .. "-token-" .. issued,
        expires_in = 900,
    }))
    ngx.exit(200)
end"""
ECHO_LUA = """return function()
    ngx.header["Content-Type"] = "application/json"
    ngx.say(require("cjson").encode({
        uri = ngx.var.request_uri,
        method = ngx.req.get_method(),
        headers = ngx.req.get_headers(),
    }))
    ngx.exit(200)
end"""


def _pre_function(lua):
    return {"serverless-pre-function": {"phase": "access", "functions": [lua]}}


def _openmetadata_plugins(client_secret):
    """Render the route's plugins as the ingress controller does.

    It copies the referenced Secret's keys into that plugin's config.
    """
    rendered = {}
    for plugin in openmetadata_route_plugins("airbyte", SELF, "admin-client"):
        config = dict(plugin.config)
        if plugin.secret_ref:
            config |= openmetadata_admin_client_secret_data(CLIENT_ID, client_secret)
        rendered[plugin.name] = config
    return rendered


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    dead = {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}}
    # Airbyte is this APISIX's own /api routes, so a request that kept the route's
    # prefix would match neither and answer 404.
    itself = {"type": "roundrobin", "nodes": {"127.0.0.1:9080": 1}}
    routes = {
        "consumers": [
            {"username": "airbyte_openmetadata", "plugins": {"key-auth": {"key": KEY}}},
            {
                "username": "tika_tika",
                "plugins": {"key-auth": {"key": OTHER_CONSUMER_KEY}},
            },
        ],
        "routes": [
            {
                "id": "openmetadata",
                "uri": f"{OPENMETADATA_PATH_PREFIX}/*",
                "host": "airbyte.test",
                "upstream": itself,
                "plugins": _openmetadata_plugins(CLIENT_SECRET),
            },
            {
                "id": "openmetadata-refused-credential",
                "uri": f"{OPENMETADATA_PATH_PREFIX}/*",
                "host": "refused.test",
                "upstream": itself,
                "plugins": _openmetadata_plugins("stale"),
            },
            {
                "id": "token",
                "uri": "/api/public/v1/applications/token",
                "priority": 1,
                "upstream": dead,
                "plugins": _pre_function(SIGN_IN_LUA),
            },
            {
                "id": "airbyte",
                "uri": "/api/*",
                "upstream": dead,
                "plugins": _pre_function(ECHO_LUA),
            },
        ],
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-openmetadata-airbyte"),
        routes,
        container_name="ol-apisix-openmetadata-airbyte-test",
    ) as base_url:
        yield base_url


@pytest.fixture
def send(gateway):
    def _send(path, *, key=KEY, method="GET", host="airbyte.test", headers=None):
        sent = {"Host": host, **(headers or {})}
        if key:
            sent[OPENMETADATA_KEY_HEADER] = key
        response = urllib3.PoolManager(retries=False).request(
            method,
            f"{gateway}{OPENMETADATA_PATH_PREFIX}{path}",
            headers=sent,
            redirect=False,
            timeout=10.0,
        )
        return response.status, response.data

    return _send


def _received(response):
    status, data = response
    assert status == 200
    return json.loads(data)


@pytest.mark.parametrize(
    "path",
    [
        "/api/public/v1/workspaces?limit=100&offset=0",
        f"/api/public/v1/connections?workspaceIds={ID}&limit=100&offset=0",
        f"/api/public/v1/jobs?connectionId={ID}&limit=100&offset=100",
        f"/api/public/v1/sources/{ID}",
        f"/api/public/v1/destinations/{ID}",
    ],
)
def test_the_connectors_reads_reach_airbyte_signed_in(send, path):
    echo = _received(send(path))

    received, sent = urlsplit(echo["uri"]), urlsplit(path)
    assert received.path == sent.path
    assert parse_qs(received.query) == parse_qs(sent.query)
    assert echo["method"] == "GET"
    assert echo["headers"]["authorization"].startswith(f"Bearer {CLIENT_ID}-token-")


def test_other_query_arguments_are_dropped(send):
    echo = _received(
        send(f"/api/public/v1/sources/{ID}?includeSecretCoordinates=true&limit=1")
    )

    assert urlsplit(echo["uri"]).query == "limit=1"


def test_the_admin_token_is_reused(send):
    """APISIX runs several workers, and each signs in once."""
    path = "/api/public/v1/workspaces"
    tokens = [_received(send(path))["headers"]["authorization"] for _ in range(60)]

    assert len(set(tokens)) < len(tokens)


def test_the_callers_credentials_are_not_passed_on(send):
    echo = _received(
        send("/api/public/v1/workspaces", headers={"Authorization": "Bearer mine"})
    )

    assert KEY not in json.dumps(echo)
    assert "mine" not in echo["headers"]["authorization"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/public/v1/applications",
        "/api/public/v1/applications/token",
        "/api/public/v1/users",
        f"/api/public/v1/workspaces/{ID}/definitions/sources",
        f"/api/public/v1/connections/{ID}",
        "/api/public/v1/sources",
        f"/api/public/v1/sources/{ID}/",
        f"/api/public/v1/sources/{ID}%0a",
        f"/api/public/v1/sources/{ID}/../../applications",
        f"/api/public/v1/sources/{ID}%2f..%2f..%2fapplications",
        "/api/public/v1/workspaces%3f/../applications",
        "/api/v1/workspaces/list",
        "/",
    ],
)
def test_any_other_path_is_refused(send, path):
    assert send(path)[0] == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD"])
def test_only_get_is_accepted(send, method):
    assert send(f"/api/public/v1/sources/{ID}", method=method)[0] == 405


@pytest.mark.parametrize(
    ("key", "status"), [(None, 401), ("wrong", 401), (OTHER_CONSUMER_KEY, 403)]
)
def test_only_the_openmetadata_consumer_gets_in(send, key, status):
    assert send("/api/public/v1/workspaces", key=key)[0] == status


def test_another_consumer_cannot_make_the_gateway_sign_in(send):
    """On this host a sign-in answers 502, so 403 means there was none."""
    path = "/api/public/v1/workspaces"

    assert send(path, key=OTHER_CONSUMER_KEY, host="refused.test")[0] == 403


def test_a_refused_admin_credential_is_a_gateway_error(send):
    status, body = send("/api/public/v1/workspaces", host="refused.test")

    assert status == 502
    assert b"stale" not in body
