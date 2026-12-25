"""The gateway's proof header, on a real APISIX.

A function in the access phase, after the proof is added, answers with the two
headers as the upstream would receive them.
"""

from __future__ import annotations

import pytest
import urllib3

from ol_infrastructure.components.services.apisix import (
    IDENTITY_PROOF_SECRET_KEY,
    oidc_gateway_pre_function_plugin,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

pytestmark = [pytest.mark.integration, requires_docker]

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
    proof = oidc_gateway_pre_function_plugin(
        canonical_https_redirect=False,
        identity_proof_secret_name="app-proof",  # pragma: allowlist secret
    )

    def route(name: str, config: dict) -> dict:
        return {
            "id": name,
            "uri": f"/{name}",
            "upstream": {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}},
            "plugins": {
                proof.name: config,
                "serverless-post-function": {"phase": "access", "functions": [ECHO]},
            },
        }

    # No global strip rule: the function has to clear a client's copies itself.
    routes = {
        "routes": [
            # What the ingress controller renders once it has merged the Secret
            # the plugin's secretRef names.
            route("app", {**proof.config, IDENTITY_PROOF_SECRET_KEY: PROOF}),
            route("no-secret", proof.config),
        ],
    }
    conf_dir = tmp_path_factory.mktemp("apisix-proof")
    with run_apisix(conf_dir, routes, "ol-apisix-gateway-secret-test") as base_url:
        yield base_url


def _upstream_would_see(gateway: str, path: str, headers: dict[str, str]) -> str:
    response = HTTP.request("GET", f"{gateway}{path}", headers=headers, timeout=10)
    assert response.status == 200
    return response.data.decode()


# Django folds these onto HTTP_X_USERINFO and HTTP_X_GATEWAY_SECRET.
FORGED = dict.fromkeys(
    (
        "X-Userinfo",
        "X_Userinfo",
        "X-Gateway-Secret",
        "X_Gateway-Secret",
        "X-Gateway_Secret",
        "X_Gateway_Secret",
    ),
    "forged",
)


def test_app_gets_the_proof_and_not_the_clients_headers(gateway):
    sees = _upstream_would_see(gateway, "/app", FORGED)

    assert sees == f"x-gateway-secret={PROOF}"


def test_a_route_without_the_secret_sends_no_proof(gateway):
    assert _upstream_would_see(gateway, "/no-secret", FORGED) == ""
