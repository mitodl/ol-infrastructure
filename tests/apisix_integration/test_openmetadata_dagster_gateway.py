"""OpenMetadata's key on the Dagster host, against a real APISIX.

The key has to open the ingestion's two queries and nothing else, because
Dagster's GraphQL API launches runs for whoever reaches it. The upstream here
answers with the request as Dagster would receive it.
"""

from __future__ import annotations

import json

import pytest
import urllib3

from ol_infrastructure.applications.dagster.openmetadata_gateway import (
    MAX_BODY_BYTES,
    OPENMETADATA_GRAPHQL_PATH,
    OPENMETADATA_KEY_HEADER,
    PERSISTED_QUERIES,
    openmetadata_route_plugins,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = [requires_docker, pytest.mark.integration]

KEY = "openmetadata-test-key"
OTHER_CONSUMER_KEY = "tika-test-key"
LAUNCH = "mutation { launchRun(executionParams: {}) { __typename } }"
ECHO_LUA = """return function()
    ngx.req.read_body()
    ngx.header["Content-Type"] = "application/json"
    ngx.say(require("cjson").encode({
        uri = ngx.var.request_uri,
        method = ngx.req.get_method(),
        headers = ngx.req.get_headers(),
        body = ngx.req.get_body_data(),
    }))
    ngx.exit(200)
end"""


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    # The upstream is this APISIX's own /graphql route, so a request that skipped
    # the path rewrite would match no route and answer 404.
    routes = {
        "consumers": [
            {"username": "dagster_openmetadata", "plugins": {"key-auth": {"key": KEY}}},
            {
                "username": "tika_tika",
                "plugins": {"key-auth": {"key": OTHER_CONSUMER_KEY}},
            },
        ],
        "routes": [
            {
                "id": "openmetadata",
                "uri": OPENMETADATA_GRAPHQL_PATH,
                "upstream": {"type": "roundrobin", "nodes": {"127.0.0.1:9080": 1}},
                "plugins": {
                    plugin.name: plugin.config
                    for plugin in openmetadata_route_plugins("dagster")
                },
            },
            {
                "id": "dagster",
                "uri": "/graphql",
                "upstream": {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}},
                "plugins": {
                    "serverless-pre-function": {
                        "phase": "access",
                        "functions": [ECHO_LUA],
                    }
                },
            },
        ],
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-openmetadata"),
        routes,
        container_name="ol-apisix-openmetadata-test",
    ) as base_url:
        yield base_url


@pytest.fixture
def send(gateway):
    def _send(body, *, key=KEY, method="POST", query="", content_type=None):
        headers = {"Content-Type": content_type or "application/json"}
        if key:
            headers[OPENMETADATA_KEY_HEADER] = key
        response = urllib3.PoolManager(retries=False).request(
            method,
            f"{gateway}{OPENMETADATA_GRAPHQL_PATH}{query}",
            body=body if isinstance(body, str) else json.dumps(body),
            headers=headers,
            redirect=False,
            timeout=10.0,
        )
        return response.status, response.data

    return _send


def _received(response):
    status, data = response
    assert status == 200
    echo = json.loads(data)
    return echo, json.loads(echo["body"])


def test_assets_query_reaches_dagster_with_its_variables(send):
    selector = {"repositoryName": "r", "repositoryLocationName": "l"}
    echo, body = _received(
        send(
            {"operationName": "OpenMetadataAssets", "variables": {"selector": selector}}
        )
    )

    assert echo["uri"] == "/graphql"
    assert body == {
        "query": PERSISTED_QUERIES["OpenMetadataAssets"],
        "variables": {"selector": selector},
    }


def test_empty_variables_stay_a_json_object(send):
    """Lua has one empty table, which could have come out as a JSON list."""
    _, body = _received(
        send({"operationName": "OpenMetadataRepositories", "variables": {}})
    )

    assert body == {
        "query": PERSISTED_QUERIES["OpenMetadataRepositories"],
        "variables": {},
    }


def test_nothing_else_the_caller_sends_can_pick_the_operation(send):
    """Dagster reads GraphQL from the query string or a raw body for some content
    types, so those have to be neutralised along with the body's own query.
    """
    echo, body = _received(
        send(
            {
                "operationName": "OpenMetadataRepositories",
                "query": LAUNCH,
                "extensions": {"a": 1},
            },
            query="?query=mutation",
            content_type="application/graphql",
        )
    )

    assert body == {"query": PERSISTED_QUERIES["OpenMetadataRepositories"]}
    assert echo["uri"] == "/graphql"
    assert echo["headers"]["content-type"] == "application/json"


def test_the_key_is_not_passed_on(send):
    echo, _ = _received(send({"operationName": "OpenMetadataRepositories"}))

    assert KEY not in json.dumps(echo)


@pytest.mark.parametrize(
    "body",
    [
        {"query": LAUNCH},
        {"operationName": "launchRun", "query": LAUNCH},
        {"operationName": ["OpenMetadataRepositories"]},
    ],
)
def test_any_other_operation_is_refused(send, body):
    assert send(body)[0] == 403


@pytest.mark.parametrize(
    "body",
    [
        "",
        "null",
        "not json",
        {"operationName": "OpenMetadataAssets", "variables": "{}"},
        {"operationName": "OpenMetadataAssets", "variables": None},
        {"operationName": "OpenMetadataAssets", "pad": "x" * MAX_BODY_BYTES},
    ],
)
def test_malformed_bodies_are_refused(send, body):
    assert send(body)[0] == 400


def test_get_is_refused(send):
    assert send("", method="GET", query="?query=mutation")[0] == 405


@pytest.mark.parametrize(
    ("key", "status"), [(None, 401), ("wrong", 401), (OTHER_CONSUMER_KEY, 403)]
)
def test_only_the_openmetadata_consumer_gets_in(send, key, status):
    assert send({"operationName": "OpenMetadataRepositories"}, key=key)[0] == status
