"""Run the APISIX plugins in this repo against a real APISIX.

The unit tests in ``tests/ol_infrastructure/components/services`` stub ``ngx``
and ``apisix.core``, so they prove the Lua does what we meant but not that
APISIX accepts the plugin config or that OpenResty behaves as assumed.  These
tests start the pinned APISIX image in standalone mode, feed it the route
config produced by the real component helpers, and assert over HTTP.

Skipped when Docker is unavailable.  ``APISIX_IT_IMAGE`` overrides the image.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest
import urllib3

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

from ol_infrastructure.components.services.apisix import (
    OIDC_RECOVERY_SHARED_DICT,
    OIDC_RECOVERY_SHARED_DICT_SIZE,
    gateway_global_pre_function_plugin,
    oidc_gateway_pre_function_plugin,
)

# Must track the APISIX shipped by the chart pinned in bridge.lib.versions
# (APISIX_CHART 3.1.x => APISIX 3.21.x).  A mismatch here is the difference
# between testing what runs in production and testing something else -- which is
# also why the override is an explicit environment variable rather than a
# default that could drift: set APISIX_IT_IMAGE to rehearse a version bump
# against this suite before moving the chart pin.
APISIX_IMAGE = os.environ.get("APISIX_IT_IMAGE", "apache/apisix:3.21.0-debian")
CONTAINER_NAME = "ol-apisix-integration-test"
READY_TIMEOUT_SECONDS = 60
# The OIDC session cookie the recovery routes are configured to look for.
SESSION_COOKIE = "ol_test_apisix_session"
# openid-connect's schema requires one (>= 16 chars) when bearer_only is false.
TEST_SESSION_SECRET = "integration-test-session-secret"  # noqa: S105  # pragma: allowlist secret

# Standalone (yaml) config provider, so no etcd is needed.  Mirrors the
# provider the ingress controller drives in the cluster
# (provider.type: apisix-standalone in infrastructure/aws/eks/apisix_official.py).
CONFIG_YAML = f"""
apisix:
  node_listen: 9080
  enable_admin: false
nginx_config:
  http:
    custom_lua_shared_dict:
      {OIDC_RECOVERY_SHARED_DICT}: {OIDC_RECOVERY_SHARED_DICT_SIZE}
deployment:
  role: data_plane
  role_data_plane:
    config_provider: yaml
plugins:
  - serverless-pre-function
  - serverless-post-function
  - openid-connect
  - key-auth
  - consumer-restriction
  - fault-injection
  - proxy-rewrite
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    return (
        subprocess.run(
            ["docker", "info"],  # noqa: S607
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


requires_docker = pytest.mark.skipif(
    not _docker_available(),
    reason="docker is required to run APISIX integration tests",
)


@pytest.fixture(scope="session")
def apisix_routes() -> dict[str, Any]:
    """Build the standalone route document from the real plugin helpers.

    Routes point at a deliberately dead upstream: every assertion here is about
    what the gateway itself does before proxying, and a request that reaches the
    upstream is one the plugin correctly declined to intercept.
    """
    # APISIX listens on plain HTTP here, so the canonical-origin function would
    # upgrade every request before the recovery function ever ran -- which is
    # the production behaviour, and is asserted directly on the routes below.
    # The recovery routes therefore switch it off so they exercise the callback
    # handling in isolation, exactly as they did before the two were fused into
    # the single serverless-pre-function APISIX allows per plugin config.
    recovery = oidc_gateway_pre_function_plugin(
        canonical_https_redirect=False,
        session_cookie_names=[SESSION_COOKIE],
    )
    full = oidc_gateway_pre_function_plugin()
    global_pre_function = gateway_global_pre_function_plugin()
    dead_upstream = {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}}
    # Never contacted: the global rule redirects before openid-connect runs,
    # and the non-redirected cases below never reach this route.  It only has
    # to pass the plugin's schema check.
    openid_connect = {
        "client_id": "ol-integration-test",
        "client_secret": "not-a-secret",  # pragma: allowlist secret
        "discovery": "https://sso.invalid/.well-known/openid-configuration",
        "session": {"secret": TEST_SESSION_SECRET},
    }
    return {
        # The ingress controller renders ApisixGlobalRules into exactly this
        # shape, and flattens each ApisixRoute's plugin config into its route's
        # own plugin map, as the routes below are written.
        "global_rules": [
            {
                "id": "gateway-pre-function",
                "plugins": {global_pre_function.name: global_pre_function.config},
            }
        ],
        # An HTTPRoute's ExtensionRef PluginConfig lands on the APISIX service,
        # not the route (apisix-ingress-controller
        # internal/adc/translator/httproute.go), so the global rule only sees
        # openid-connect there if APISIX merges the service into the matched
        # route first.
        "services": [
            {
                "id": "global-oidc-service",
                "upstream": dead_upstream,
                "plugins": {"openid-connect": openid_connect},
            }
        ],
        "plugin_configs": [
            {
                "id": "global-oidc-plugin-config",
                "plugins": {"openid-connect": openid_connect},
            }
        ],
        "routes": [
            {
                "id": "global-oidc",
                "uri": "/global-oidc/*",
                "upstream": dead_upstream,
                "plugins": {"openid-connect": openid_connect},
            },
            {
                "id": "global-oidc-via-service",
                "uri": "/global-oidc-via-service/*",
                "service_id": "global-oidc-service",
            },
            {
                "id": "global-oidc-via-plugin-config",
                "uri": "/global-oidc-via-plugin-config/*",
                "upstream": dead_upstream,
                "plugin_config_id": "global-oidc-plugin-config",
            },
            {
                "id": "global-plain",
                "uri": "/global-plain/*",
                "upstream": dead_upstream,
            },
            # Answers with the X-Userinfo the route's own rewrite phase sees,
            # which runs after the global rule's.  Proves the strip still runs
            # once the canonical function ahead of it has fallen through.
            {
                "id": "global-strip-echo",
                "uri": "/global-strip-echo/*",
                "upstream": dead_upstream,
                "plugins": {
                    "serverless-pre-function": {
                        "phase": "rewrite",
                        "functions": [
                            "return function() "
                            "ngx.say(tostring(ngx.req.get_headers()['X-Userinfo'])) "
                            "ngx.exit(200) end"
                        ],
                    }
                },
            },
            # Answers with every access-token header the route sees, under its
            # raw name: a normal get_headers() lookup maps "_" to "-" and would
            # read the dash header back for an underscore name.
            {
                "id": "global-strip-alias-echo",
                "uri": "/global-strip-alias-echo/*",
                "upstream": dead_upstream,
                "plugins": {
                    "serverless-pre-function": {
                        "phase": "rewrite",
                        "functions": [
                            "return function() local seen = {} "
                            "for name, value in pairs(ngx.req.get_headers(0, true)) do "
                            "if name:lower():find('access', 1, true) then "
                            "seen[#seen + 1] = name .. '=' .. value end end "
                            "table.sort(seen) ngx.say(table.concat(seen, ',')) "
                            "ngx.exit(200) end"
                        ],
                    }
                },
            },
            {
                "id": "login-prefix",
                "uri": "/login/*",
                "upstream": dead_upstream,
                "plugins": {recovery.name: recovery.config},
            },
            {
                "id": "nested-login-prefix",
                "uri": "/learn/login/*",
                "upstream": dead_upstream,
                "plugins": {recovery.name: recovery.config},
            },
            # Not a catch-all: `_wait_until_ready` polls `/` and follows
            # redirects, so a `/*` route carrying this plugin would send the
            # readiness probe at an https origin that does not exist here.
            {
                "id": "canonical-origin",
                "uri": "/origin/*",
                "upstream": dead_upstream,
                "plugins": {full.name: full.config},
            },
        ],
    }


@contextmanager
def run_apisix(
    conf_dir: Path, routes: dict[str, Any], container_name: str = CONTAINER_NAME
) -> Generator[str]:
    """Start APISIX on a free port with ``routes`` and yield its base URL."""
    (conf_dir / "config.yaml").write_text(CONFIG_YAML)
    # APISIX's standalone loader requires the #END terminator.  JSON is a YAML
    # subset, so dumping the document avoids depending on a YAML writer here.
    (conf_dir / "apisix.yaml").write_text(json.dumps(routes, indent=2) + "\n#END\n")

    port = _free_port()
    subprocess.run(  # noqa: S603
        ["docker", "rm", "-f", container_name],  # noqa: S607
        capture_output=True,
        check=False,
    )
    started = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "-d",
            "--name",
            container_name,
            "-p",
            f"127.0.0.1:{port}:9080",
            "-v",
            f"{conf_dir / 'config.yaml'}:/usr/local/apisix/conf/config.yaml:ro",
            "-v",
            f"{conf_dir / 'apisix.yaml'}:/usr/local/apisix/conf/apisix.yaml:ro",
            APISIX_IMAGE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        pytest.fail(f"could not start APISIX: {started.stderr}")

    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_until_ready(base_url)
        yield base_url
    finally:
        logs = subprocess.run(  # noqa: S603
            ["docker", "logs", container_name],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(  # noqa: S603
            ["docker", "rm", "-f", container_name],  # noqa: S607
            capture_output=True,
            check=False,
        )
        # Surfaced on failure: a Lua syntax error or a rejected plugin config
        # shows up in APISIX's error log, not in the HTTP response.
        if logs.stdout or logs.stderr:
            sys.stdout.write(f"\n--- APISIX logs ---\n{logs.stdout}{logs.stderr}")


@pytest.fixture(scope="session")
def apisix(tmp_path_factory, apisix_routes) -> Generator[str]:
    """Start APISIX on a free port and yield its base URL."""
    with run_apisix(tmp_path_factory.mktemp("apisix-conf"), apisix_routes) as base_url:
        yield base_url


def _wait_until_ready(base_url: str) -> None:
    """Poll until APISIX answers, rather than sleeping a fixed interval."""
    http = urllib3.PoolManager(retries=False)
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            http.request("GET", f"{base_url}/", timeout=1.0)
        except urllib3.exceptions.HTTPError:
            time.sleep(0.5)
        else:
            return
    pytest.fail(f"APISIX did not become ready within {READY_TIMEOUT_SECONDS}s")


@pytest.fixture
def callback(apisix):
    """Request the OIDC callback and return (status, headers)."""

    def _callback(
        path: str = "/login/.apisix/redirect",
        query: str = "",
        cookies: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str]]:
        headers = {}
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        response = urllib3.PoolManager(retries=False).request(
            "GET",
            f"{apisix}{path}{query}",
            headers=headers,
            redirect=False,
            timeout=10.0,
        )
        return response.status, dict(response.headers)

    return _callback


@pytest.fixture
def origin_request(apisix):
    """Request a canonical-origin route and return (status, headers).

    Sends an explicit Host so the port-stripping and scheme-upgrade branches can
    be driven independently of the container's own listen address.
    """

    def _origin_request(
        path: str = "/origin/",
        host: str = "nb.learn.mit.edu",
    ) -> tuple[int, dict[str, str]]:
        response = urllib3.PoolManager(retries=False).request(
            "GET",
            f"{apisix}{path}",
            headers={"Host": host},
            redirect=False,
            timeout=10.0,
        )
        return response.status, dict(response.headers)

    return _origin_request
