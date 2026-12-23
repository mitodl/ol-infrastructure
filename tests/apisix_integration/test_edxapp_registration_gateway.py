"""The edxapp registration token, against a real APISIX.

Only a request carrying the app's token may reach edx-platform's account creation
views, on every URL that routes to them. The upstream here answers with the headers
edx-platform would receive.
"""

from __future__ import annotations

import http.client
import json
from urllib.parse import urlsplit

import pytest

from ol_infrastructure.applications.edxapp.registration_gateway import (
    REGISTRATION_CONSUMER_NAME,
    registration_route_config,
    registration_route_plugins,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = [requires_docker, pytest.mark.integration]

NAMESPACE = "mitxonline-openedx"
TOKEN = "registration-test-token"  # noqa: S105
OTHER_CONSUMER_KEY = "tika-test-key"
LMS_HOSTS = ["courses-backend.example.edu", "courses.example.edu"]
ECHO_HOST = "edx-platform.invalid"
DJANGO_REGISTRATION_URLS = [
    "/create_account",
    "/api/user/v1/account/registration/",
    "/api/user/v2/account/registration/",
    "/user_api/v1/account/registration/",
    "/user_api/v2/account/registration/",
]
ECHO_LUA = """return function()
    ngx.header["Content-Type"] = "application/json"
    ngx.say(require("cjson").encode(ngx.req.get_headers()))
    ngx.exit(200)
end"""


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    guard = registration_route_config(
        route_name="lms-registration-token",
        namespace=NAMESPACE,
        hosts=LMS_HOSTS,
        shared_plugin_config_name="unused",
        backend_service_name="lms",
    )
    # The upstream is this APISIX's own echo route, so an answer means the request
    # got through every plugin on the route it matched.
    echo_upstream = {
        "type": "roundrobin",
        "nodes": {"127.0.0.1:9080": 1},
        "pass_host": "rewrite",
        "upstream_host": ECHO_HOST,
    }
    routes = {
        "consumers": [
            {
                "username": f"{NAMESPACE}_{REGISTRATION_CONSUMER_NAME}",
                "plugins": {"key-auth": {"key": TOKEN}},
            },
            {
                "username": "tika_tika",
                "plugins": {"key-auth": {"key": OTHER_CONSUMER_KEY}},
            },
        ],
        "routes": [
            {
                "id": "lms-default",
                "uris": ["/*"],
                "hosts": LMS_HOSTS,
                "priority": 0,
                "upstream": echo_upstream,
            },
            {
                "id": "echo",
                "uris": ["/*"],
                "hosts": [ECHO_HOST],
                "upstream": {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}},
                "plugins": {
                    "serverless-pre-function": {
                        "phase": "access",
                        "functions": [ECHO_LUA],
                    }
                },
            },
            {
                "id": guard.route_name,
                "uris": guard.paths,
                "hosts": guard.hosts,
                "priority": guard.priority,
                "upstream": echo_upstream,
                "plugins": {
                    plugin.name: plugin.config
                    for plugin in registration_route_plugins(NAMESPACE)
                },
            },
        ],
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-registration"),
        routes,
        container_name="ol-apisix-registration-test",
    ) as base_url:
        yield base_url


@pytest.fixture
def post(gateway):
    # http.client sends the path as written; urllib3 would normalize it first.
    def _post(path, *, token=None, host=LMS_HOSTS[1], method="POST"):
        connection = http.client.HTTPConnection(urlsplit(gateway).netloc, timeout=10)
        headers = {"Host": host} | ({"X-Access-Token": token} if token else {})
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, body

    return _post


@pytest.mark.parametrize("host", LMS_HOSTS)
@pytest.mark.parametrize("path", DJANGO_REGISTRATION_URLS)
def test_registration_needs_the_apps_token(post, path, host):
    assert post(path, host=host)[0] == 401
    assert post(path, host=host, token="wrong")[0] == 401
    assert post(path, host=host, token=OTHER_CONSUMER_KEY)[0] == 403

    status, body = post(path, host=host, token=TOKEN)
    assert status == 200
    assert "x-access-token" not in json.loads(body)


def test_the_token_is_refused_in_the_query_string(post):
    path = f"{DJANGO_REGISTRATION_URLS[0]}?apikey={TOKEN}"
    assert post(path)[0] == 401
    assert post(path, token="wrong")[0] == 401


@pytest.mark.parametrize(
    "path",
    [
        "/user_api/v1/account/registration/?next=/",
        "/user_api/v1/account/registration/%0A",
        "/user_api/v1/account/%72egistration/",
        "//user_api/v1/account/registration/",
        "/login/../user_api/v1/account/registration/",
        "/create_account?x=1",
    ],
)
def test_other_spellings_of_the_urls_are_guarded(post, path):
    assert post(path)[0] == 401


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/api/user/v1/validation/registration",
        "/api/user/v1/account/login_session/",
        "/user_api/v1/account/password_reset/",
    ],
)
def test_the_rest_of_the_lms_stays_open(post, path):
    assert post(path)[0] == 200
