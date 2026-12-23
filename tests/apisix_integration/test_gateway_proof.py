"""The gateway's proof header, on a real APISIX with the global strip rule.

The upstream is the gateway itself, answering with the two headers it received.
"""

from __future__ import annotations

import pytest
import urllib3

from ol_infrastructure.components.services.apisix import (
    IDENTITY_PROOF_SECRET_KEY,
    gateway_global_pre_function_plugin,
    oidc_gateway_pre_function_plugin,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = requires_docker

PROOF = "integration-test-proof"
HTTP = urllib3.PoolManager(retries=False)
ECHO = (
    "return function() local seen = {} "
    "for name, value in pairs(ngx.req.get_headers(0, true)) do "
    "local key = name:lower():gsub('_', '-') "
    "if key == 'x-gateway-secret' or key == 'x-userinfo' then "
    "seen[#seen + 1] = name:lower() .. '=' .. tostring(value) end end "
    "table.sort(seen) ngx.print(table.concat(seen, ',')) ngx.exit(200) end"
)


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    itself = {"type": "roundrobin", "nodes": {"127.0.0.1:9080": 1}}
    strip = gateway_global_pre_function_plugin()
    proof = oidc_gateway_pre_function_plugin(
        canonical_https_redirect=False,
        identity_proof_secret_name="app-proof",  # pragma: allowlist secret
    )

    def route(name: str, config: dict) -> dict:
        return {
            "id": name,
            "uri": f"/{name}",
            "upstream": itself,
            "plugins": {proof.name: config, "proxy-rewrite": {"uri": "/upstream"}},
        }

    routes = {
        "global_rules": [{"id": "strip", "plugins": {strip.name: strip.config}}],
        "routes": [
            # What the ingress controller renders once it has merged the Secret
            # the plugin's secretRef names.
            route("app", {**proof.config, IDENTITY_PROOF_SECRET_KEY: PROOF}),
            route("no-secret", proof.config),
            {
                "id": "upstream",
                "uri": "/upstream",
                "upstream": itself,
                "plugins": {
                    "serverless-pre-function": {
                        "phase": "access",
                        "functions": [ECHO],
                    }
                },
            },
        ],
    }
    conf_dir = tmp_path_factory.mktemp("apisix-proof")
    with run_apisix(conf_dir, routes, "ol-apisix-gateway-secret-test") as base_url:
        yield base_url


def _upstream_sees(gateway: str, path: str, headers: dict[str, str]) -> str:
    response = HTTP.request("GET", f"{gateway}{path}", headers=headers, timeout=10)
    assert response.status == 200
    return response.data.decode()


def test_app_gets_the_proof_and_not_the_clients_headers(gateway):
    forged = dict.fromkeys(("X-Gateway-Secret", "X-Userinfo"), "forged")

    assert _upstream_sees(gateway, "/app", forged) == f"x-gateway-secret={PROOF}"


def test_a_missing_secret_sends_no_proof(gateway):
    forged = dict.fromkeys(("X-Gateway-Secret",), "forged")

    assert _upstream_sees(gateway, "/no-secret", forged) == ""
