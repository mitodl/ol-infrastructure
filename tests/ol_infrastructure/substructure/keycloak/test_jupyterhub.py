"""JupyterHub's Keycloak client must be its own, scoped to the hub hosts.

The JupyterHub gateways used to read ol-mitlearn-client's credentials, so the
hub namespaces held the key to the shared MIT Learn session. These tests pin the
replacement: a PKCE-required client registered for the hub hosts only, a
post-logout redirect that matches where the gateway sends the browser, and a
Vault path with its own derived session key.
"""

import asyncio
import json

import pulumi
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from bridge.lib.constants import (
    JUPYTERHUB_OIDC_VAULT_PATH,
    JUPYTERHUB_POST_LOGOUT_PATH,
)
from ol_infrastructure.substructure.keycloak.client_policies import (
    PKCE_MARKER_ATTRIBUTE,
    PKCE_MARKER_VALUE,
)
from ol_infrastructure.substructure.keycloak.jupyterhub import (
    JUPYTERHUB_CLIENT_ID,
    JUPYTERHUB_DEFAULT_SCOPES,
    create_jupyterhub_client,
)

HOSTS = ["nb.rc.learn.mit.edu", "authoring.nb.rc.learn.mit.edu"]
KEYCLOAK_URL = "https://sso-qa.ol.mit.edu"


class _RecordingMocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: list[pulumi.runtime.MockResourceArgs] = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append(args)
        outputs = dict(args.inputs)
        if args.typ == "keycloak:openid/client:Client":
            outputs["clientSecret"] = "test-secret"  # pragma: allowlist secret
        return [f"{args.name}_id", outputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}

    def of_type(self, typ: str) -> list[pulumi.runtime.MockResourceArgs]:
        """Return the registered resources of one Pulumi type."""
        return [r for r in self.resources if r.typ == typ]


@pytest.fixture
def mocks():
    """Record the resources create_jupyterhub_client registers."""
    recording = _RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        create_jupyterhub_client(
            realm_id="olapps",
            hosts=HOSTS,
            keycloak_url=KEYCLOAK_URL,
            session_secret_for=lambda path: f"derived:{path}",
            fetch_realm_public_key=lambda realm: f"key:{realm}",
            resource_options=pulumi.ResourceOptions(),
        )

    register()
    return recording


def test_client_is_its_own_and_requires_pkce(mocks):
    (client,) = mocks.of_type("keycloak:openid/client:Client")
    assert client.inputs["clientId"] == JUPYTERHUB_CLIENT_ID
    assert client.inputs["clientId"] != "ol-mitlearn-client"
    assert client.inputs["accessType"] == "CONFIDENTIAL"
    assert client.inputs["pkceCodeChallengeMethod"] == "S256"
    assert client.inputs["extraConfig"][PKCE_MARKER_ATTRIBUTE] == PKCE_MARKER_VALUE
    assert client.inputs["directAccessGrantsEnabled"] is False
    assert client.inputs["implicitFlowEnabled"] is False


def test_redirects_cover_only_the_hub_hosts(mocks):
    (client,) = mocks.of_type("keycloak:openid/client:Client")
    assert client.inputs["validRedirectUris"] == [
        "https://nb.rc.learn.mit.edu/*",
        "https://authoring.nb.rc.learn.mit.edu/*",
    ]
    assert client.inputs["validPostLogoutRedirectUris"] == [
        f"https://{host}{JUPYTERHUB_POST_LOGOUT_PATH}" for host in HOSTS
    ]


def test_default_scopes_leave_out_learn_claims(mocks):
    (scopes,) = mocks.of_type("keycloak:openid/clientDefaultScopes:ClientDefaultScopes")
    assert scopes.inputs["defaultScopes"] == JUPYTERHUB_DEFAULT_SCOPES
    for learn_only in ("organization", "ol-profile"):
        assert learn_only not in scopes.inputs["defaultScopes"]


def test_vault_path_carries_its_own_session_key(mocks):
    (secret,) = mocks.of_type("vault:generic/secret:Secret")
    path = f"secret-operations/{JUPYTERHUB_OIDC_VAULT_PATH}"
    assert secret.inputs["path"] == path
    # Secret because client_secret is, so the mock sees the wrapped value.
    data = json.loads(secret.inputs["dataJson"]["value"])
    assert data == {
        "url": f"{KEYCLOAK_URL}/realms/olapps",
        "client_id": JUPYTERHUB_CLIENT_ID,
        "client_secret": "test-secret",  # pragma: allowlist secret
        "secret": f"derived:{path}",
        "realm_id": "olapps",
        "realm_name": "olapps",
        "realm_public_key": "key:olapps",
    }


def test_no_hosts_is_refused():
    with pytest.raises(ValueError, match="at least one host"):
        create_jupyterhub_client(
            realm_id="olapps",
            hosts=[],
            keycloak_url=KEYCLOAK_URL,
            session_secret_for=str,
            fetch_realm_public_key=str,
            resource_options=pulumi.ResourceOptions(),
        )
