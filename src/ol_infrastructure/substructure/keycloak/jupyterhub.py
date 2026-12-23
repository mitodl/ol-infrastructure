"""JupyterHub's own browser-flow client in the olapps realm.

The APISIX gateway in front of nb.<env>.learn.mit.edu and
authoring.nb.<env>.learn.mit.edu used to authenticate as ol-mitlearn-client.
That put ol-mitlearn-client's secret, and the key to every session it encrypts,
in both JupyterHub namespaces. Neither hub shares the MIT Learn session (each
names its own cookie), so nothing ties them to that client.

Not the ``ol-jupyterhub-client`` in the ol-platform-engineering realm: that one
serves the retired nb.ol.mit.edu hosts and writes ``sso/jupyterhub``.
"""

import json
from collections.abc import Callable

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import Input, Output, ResourceOptions

from bridge.lib.constants import (
    JUPYTERHUB_OIDC_VAULT_PATH,
    JUPYTERHUB_POST_LOGOUT_PATH,
)
from ol_infrastructure.substructure.keycloak.client_policies import (
    PKCE_REQUIRED_CLIENT_ARGS,
)

JUPYTERHUB_CLIENT_ID = "ol-learn-jupyterhub-client"
# The gateway asks for "openid email". The learner hub's tmp authenticator
# reads the access token's email; the authoring hub reads no gateway headers.
# So the tokens carry only sub (basic) and email.
JUPYTERHUB_DEFAULT_SCOPES = ["basic", "email"]


def create_jupyterhub_client(  # noqa: PLR0913
    *,
    realm_id: Input[str],
    hosts: list[str],
    keycloak_url: str,
    session_secret_for: Callable[[str], str],
    fetch_realm_public_key: Callable[[str], str],
    resource_options: ResourceOptions,
) -> keycloak.openid.Client:
    """Create JupyterHub's client and the Vault path its gateway reads.

    :param realm_id: The olapps realm, as the realm resource's ``realm`` output so
        nothing here runs before the realm exists.
    :param hosts: The JupyterHub hosts the gateway logs learners in on.
    :param keycloak_url: Keycloak's base URL.
    :param session_secret_for: Derives a Vault path's gateway session key.
    :param fetch_realm_public_key: Returns the realm's public key.
    :param resource_options: Options carrying the Keycloak provider.
    :returns: The client.
    :rtype: keycloak.openid.Client
    """
    if not hosts:
        msg = "JupyterHub's Keycloak client needs at least one host"
        raise ValueError(msg)
    vault_path = f"secret-operations/{JUPYTERHUB_OIDC_VAULT_PATH}"
    client = keycloak.openid.Client(
        "olapps-jupyterhub-client",
        name=JUPYTERHUB_CLIENT_ID,
        realm_id=realm_id,
        client_id=JUPYTERHUB_CLIENT_ID,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        service_accounts_enabled=False,
        **PKCE_REQUIRED_CLIENT_ARGS,
        # The gateway guards /* and builds the callback from whatever path it
        # intercepted, so the callback can be any path on the host.
        valid_redirect_uris=[f"https://{host}/*" for host in hosts],
        valid_post_logout_redirect_uris=[
            f"https://{host}{JUPYTERHUB_POST_LOGOUT_PATH}" for host in hosts
        ],
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-jupyterhub-client-default-scopes",
        realm_id=realm_id,
        client_id=client.id,
        default_scopes=JUPYTERHUB_DEFAULT_SCOPES,
        opts=resource_options,
    )
    vault.generic.Secret(
        "olapps-jupyterhub-client-vault-oidc-credentials",
        path=vault_path,
        data_json=Output.all(
            url=client.realm_id.apply(lambda realm: f"{keycloak_url}/realms/{realm}"),
            client_id=client.client_id,
            client_secret=client.client_secret,
            secret=session_secret_for(vault_path),
            realm_id=client.realm_id,
            realm_name=client.realm_id,
            # Fetched over HTTP, so it has to wait for the realm to exist.
            realm_public_key=client.realm_id.apply(fetch_realm_public_key),
        ).apply(json.dumps),
    )
    return client
