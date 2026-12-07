"""scim-for-keycloak plugin configuration.

The plugin's remote SCIM providers (outbound user provisioning to MIT Learn,
MITx Online, etc.) live in the plugin's own tables and are managed through its
SCIM admin backend by the ``ScimRemoteProvider`` dynamic resource. So is each
realm's inbound SCIM server (what mitxonline's ``scim_sync`` calls), managed by
``ScimServiceProviderConfig``.

Remote providers are declared per stack under ``keycloak_scim:remote_providers``:

.. code-block:: yaml

    keycloak_scim:remote_providers:
      - realm: olapps
        name: mit-learn
        base_url: https://api.learn.mit.edu/scim/v2
        enabled: true
        replay_on_failure: true
        retry_interval_in_seconds: 3600
        authentication_list:
          - authentication_type: ...
            authentication_token:
              secure: ...
"""

import json
from typing import Any

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import Config, InvokeOutputOptions, Output, Resource, ResourceOptions
from pydantic import ValidationError

from ol_infrastructure.providers.keycloak_scim import (
    ScimRemoteProvider,
    ScimRemoteProviderSpec,
    ScimServiceProviderConfig,
    ScimServiceProviderSpec,
)

SCIM_ADMIN_ROLE = "scim-admin"
# The realm whose remote providers exist today; granted even before any are
# declared so the export script can read the live config with this client.
DEFAULT_SCIM_REALMS = frozenset({"olapps"})
# Operations mitol.scim puts in one /Users/Bulk request: its
# MITOL_SCIM_KEYCLOAK_BULK_OPERATIONS_COUNT default, which no deployed stack
# overrides. The inbound server answers a larger request with a 500, so a
# scim_sync with more pending users than its limit fails.
MITOL_SCIM_BULK_OPERATIONS = 250


def _parse_remote_provider(entry: dict[str, Any]) -> ScimRemoteProviderSpec:
    # Config.get_object returns decrypted secure: values, and a ValidationError
    # message echoes the input, so it would print credentials into CI logs.
    try:
        return ScimRemoteProviderSpec.model_validate(entry)
    except ValidationError as error:
        errors = error.errors(include_input=False, include_url=False)
        msg = f"Invalid keycloak_scim:remote_providers entry: {errors}"
        raise ValueError(msg) from None


def create_scim_config_manager(
    keycloak_provider: keycloak.Provider,
    realms: list[str],
    depends_on: list[Resource] | None = None,
) -> tuple[keycloak.openid.Client, list[keycloak.openid.ClientServiceAccountRole]]:
    """Create the master-realm service account the SCIM admin backend accepts.

    Shared by the deployed stacks and local-dev's apps-infra stack.

    :param keycloak_provider: Provider authenticated against the master realm.
    :param realms: Realms whose remote providers the account manages; each gets
        a ``<realm>-realm`` ``scim-admin`` grant.
    :param depends_on: Resources the account waits for, e.g. a realm created in
        the same program, whose admin client the grant needs.
    :returns: The client and its role grants, which remote providers depend on.
    :rtype: tuple
    """
    resource_options = ResourceOptions(
        provider=keycloak_provider, depends_on=depends_on
    )
    # A realm created in the same program has no <realm>-realm admin client
    # until that create finishes, so the lookup has to wait on depends_on too.
    invoke_options = InvokeOutputOptions(
        provider=keycloak_provider, depends_on=depends_on
    )

    scim_client = keycloak.openid.Client(
        "master-scim-config-manager-client",
        realm_id="master",
        client_id="scim-config-manager",
        name="scim-config-manager",
        description="Pulumi service account for the scim-for-keycloak admin API",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        implicit_flow_enabled=False,
        direct_access_grants_enabled=False,
        service_accounts_enabled=True,
        opts=resource_options,
    )

    # The plugin only accepts a service account token when it holds scim-admin
    # on the master realm's own admin client. The per-realm grants scope the
    # backend's realm authorization to the realms we actually configure.
    role_grants = []
    # A provider in the master realm would repeat master-realm.
    admin_client_ids = dict.fromkeys(
        ["master-realm", *(f"{realm}-realm" for realm in realms)]
    )
    for admin_client_id in admin_client_ids:
        admin_client = keycloak.openid.get_client_output(
            realm_id="master", client_id=admin_client_id, opts=invoke_options
        )
        role_grants.append(
            keycloak.openid.ClientServiceAccountRole(
                f"master-scim-config-manager-{admin_client_id}-scim-admin",
                realm_id="master",
                service_account_user_id=scim_client.service_account_user_id,
                client_id=admin_client.id,
                role=SCIM_ADMIN_ROLE,
                opts=resource_options,
            )
        )
    return scim_client, role_grants


def create_scim_service_provider_config(
    realm: str,
    keycloak_url: str,
    scim_client: keycloak.openid.Client,
    depends_on: list[Resource],
    authorized_clients: list[Output[str]] | None = None,
) -> ScimServiceProviderConfig:
    """Activate a realm's inbound SCIM server, sized for mitol.scim's bulk requests.

    Shared by the deployed stacks and local-dev's apps-infra stack. Only the
    declared attributes are written; the rest of the live config is kept.

    :param realm: Realm whose inbound SCIM server this configures.
    :param keycloak_url: Keycloak base URL.
    :param scim_client: The account from ``create_scim_config_manager``.
    :param depends_on: Its role grants, plus the realm when the same program
        creates it.
    :param authorized_clients: clientIds allowed to call the server, replacing
        the live list. ``None`` leaves the list as it is.
    :returns: The config resource.
    :rtype: ScimServiceProviderConfig
    """
    return ScimServiceProviderConfig(
        f"{realm}-scim-service-provider-config",
        keycloak_url=keycloak_url,
        client_id=scim_client.client_id,
        client_secret=scim_client.client_secret,
        spec=ScimServiceProviderSpec(
            realm=realm,
            active=True,
            bulk_max_operations=MITOL_SCIM_BULK_OPERATIONS,
        ),
        authorized_clients=authorized_clients,
        opts=ResourceOptions(depends_on=depends_on),
    )


def create_scim_resources(
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
) -> None:
    """Create the SCIM admin account, olapps' SCIM server and remote providers."""
    remote_providers = [
        _parse_remote_provider(entry)
        for entry in Config("keycloak_scim").get_object("remote_providers") or []
    ]
    scim_client, role_grants = create_scim_config_manager(
        keycloak_provider,
        sorted(DEFAULT_SCIM_REALMS | {provider.realm for provider in remote_providers}),
    )

    vault.generic.Secret(
        "master-scim-config-manager-vault-credentials",
        path="secret-operations/keycloak/scim-config-manager",
        data_json=Output.all(
            url=keycloak_url,
            auth_realm="master",
            client_id=scim_client.client_id,
            client_secret=scim_client.client_secret,
        ).apply(json.dumps),
    )

    # mitxonline's scim_sync goes to olapps. Its authorizedClients stay
    # unmanaged here: they were set in the admin console.
    create_scim_service_provider_config(
        "olapps", keycloak_url, scim_client, depends_on=list(role_grants)
    )

    for provider in remote_providers:
        ScimRemoteProvider(
            f"{provider.realm}-scim-remote-provider-{provider.name}",
            keycloak_url=keycloak_url,
            client_id=scim_client.client_id,
            client_secret=scim_client.client_secret,
            spec=provider,
            opts=ResourceOptions(depends_on=role_grants),
        )
