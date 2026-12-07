"""scim-for-keycloak plugin configuration.

The plugin's remote SCIM providers (outbound user provisioning to MIT Learn and
MITx Online) live in the plugin's own tables and are managed through its SCIM
admin backend by the ``ScimRemoteProvider`` dynamic resource. So is each realm's
inbound SCIM server (what mitxonline's ``scim_sync`` calls), managed by
``ScimServiceProviderConfig``.

Both were configured by hand in each environment until 2026-12 and had drifted
apart. Their settings are now Production's, declared once here and shared by
every stack and local-dev; a stack declares only what differs by environment.
Remote providers go under ``keycloak_scim:remote_providers``:

.. code-block:: yaml

    keycloak_scim:remote_providers:
      - realm: olapps
        name: ol-learn-scim
        base_url: https://api.learn.mit.edu/scim/v2
        enabled: true
        authentication_list:
          - authentication_type: BEARER
            authentication_token:
              secure: ...

``name`` selects the provider's settings from ``SCIM_PROVIDER_STANDARDS``.
"""

import json
from typing import Any, Literal

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import (
    Config,
    InvokeOutputOptions,
    Output,
    Resource,
    ResourceOptions,
)
from pydantic import BaseModel, ConfigDict, ValidationError

from ol_infrastructure.providers.keycloak_scim import (
    ScimAuthentication,
    ScimBulkConfig,
    ScimFilterConfig,
    ScimPatchConfig,
    ScimRemoteProvider,
    ScimRemoteProviderSpec,
    ScimServiceProviderConfig,
    ScimServiceProviderSpec,
    ScimSupported,
    ScimUserAttribute,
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
SCIM_SERVER_BULK_MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
# The clients each environment's olapps server admitted (read 2026-12-07):
# mitxonline's scim_sync authenticates as ol-mitxonline-client.
OLAPPS_SCIM_SERVER_CLIENTS = ("ol-mitlearn-client", "ol-mitxonline-client")


def scim_server_spec(realm: str) -> ScimServiceProviderSpec:
    """Return the inbound SCIM server settings every realm's server gets.

    Production's olapps server as configured by hand (read 2026-12-07), except
    ``bulk.maxOperations``: Production had 100 (CI 15, QA 250), below the 250
    operations mitol.scim sends. Every configurable attribute is declared, so a
    hand edit in any environment shows as drift and is reverted.

    :param realm: Realm whose server this configures.
    :returns: The declared settings.
    :rtype: ScimServiceProviderSpec
    """
    return ScimServiceProviderSpec(
        realm=realm,
        active=True,
        bulk=ScimBulkConfig(
            supported=True,
            max_operations=MITOL_SCIM_BULK_OPERATIONS,
            max_payload_size=SCIM_SERVER_BULK_MAX_PAYLOAD_BYTES,
            support_bulk_get=False,
            return_resources_enabled=False,
            return_resources_by_default=False,
        ),
        filter_=ScimFilterConfig(supported=True, max_results=50, max_filter_depth=1000),
        patch=ScimPatchConfig(
            supported=True,
            ignore_unknown_attributes=False,
            patch_return_resources=False,
            activate_ms_azure_complex_simple_value_workaround=False,
            activate_ms_azure_filter_workaround=False,
            activate_ms_azure_value_sub_attribute_workaround=False,
            activate_sails_point_workaround=False,
        ),
        sort=ScimSupported(supported=True),
        etag=ScimSupported(supported=False),
        change_password=ScimSupported(supported=True),
        case_insensitive_validation=False,
        ignore_required_attribute_on_response=False,
        ignore_required_extension_on_response=False,
        limit_client_access=False,
        use_default_values_on_request=True,
        use_default_values_on_response=True,
        use_organizations=False,
        table_list_strategy="USER_ENTITY",
    )


# Every configurable attribute of each remote provider, as Production's live
# providers had them (read 2026-12-07). Off flags are declared too, because
# loading the plugin's default configuration resets undeclared ones to RFC
# defaults. CI and QA differed on replay, retries and socketTimeout (10).
_COMMON_PROVIDER_SETTINGS: dict[str, Any] = {
    "connection_timeout": 5,
    "socket_timeout": 60,
    "hostname_verifier_on": True,
    "send_local_id_in_request": False,
    "send_external_id_as_id_in_request": False,
    "use_lower_case_in_filter_comparators": False,
    "table_list_strategy": "USER_ENTITY",
    # Keep failed pushes queued and replay them hourly. Without an interval the
    # plugin's retry task throws a NullPointerException and never replays.
    "replay_on_failure": True,
    "retry_interval_in_seconds": 3600,
    "retry_max_attempts": 3,
    "filter_supported": True,
    "filter_max_results": 50,
    "patch_supported": True,
    "etag_supported": False,
    "change_password_supported": False,
    # Both targets are mitol.scim's /scim/v2/Bulk view, which advertises 1000
    # operations and 1048576 bytes; these are the values configured by hand.
    "bulk_supported": True,
    "bulk_max_operations": 100,
    "bulk_max_payload_size": 1048576,
}
SCIM_PROVIDER_STANDARDS: dict[str, dict[str, Any]] = {
    "ol-learn-scim": {
        **_COMMON_PROVIDER_SETTINGS,
        "request_timeout": 10,
        "max_patch_operations": 0,
        "sort_supported": True,
        "user_attributes": [
            ScimUserAttribute(
                name="fullName", type="string", custom_attribute_name="fullName"
            ),
            # Integer, as ol-django's scim README sets it up. olapps.py limits the
            # profile attribute to values this type accepts.
            ScimUserAttribute(
                name="emailOptIn", type="integer", custom_attribute_name="emailOptIn"
            ),
        ],
    },
    "ol-mitxonline-scim": {
        **_COMMON_PROVIDER_SETTINGS,
        "request_timeout": 90,
        "max_patch_operations": 100,
        # mitol.scim advertises sort as unsupported for mitxonline.
        "sort_supported": False,
        # mitxonline sets its users' names from fullName.
        "user_attributes": [
            ScimUserAttribute(
                name="fullName", type="string", custom_attribute_name="fullName"
            ),
        ],
    },
}


class StackScimProvider(BaseModel):
    """What a stack declares for one remote provider: only what varies by environment.

    Any other key is rejected, so a stack cannot drift from
    ``SCIM_PROVIDER_STANDARDS``.
    """

    model_config = ConfigDict(extra="forbid")

    realm: str
    name: Literal["ol-learn-scim", "ol-mitxonline-scim"]
    base_url: str
    enabled: bool
    authentication_list: list[ScimAuthentication]


def remote_provider_spec(entry: dict[str, Any]) -> ScimRemoteProviderSpec:
    """Combine a stack's provider entry with that provider's standard settings.

    :param entry: One ``keycloak_scim:remote_providers`` entry, or local-dev's
        equivalent.
    :returns: The provider's full spec.
    :rtype: ScimRemoteProviderSpec
    """
    # Config.get_object returns decrypted secure: values, and a ValidationError
    # message echoes the input, so it would print credentials into CI logs.
    try:
        stack_entry = StackScimProvider.model_validate(entry)
        return ScimRemoteProviderSpec.model_validate(
            {**entry, **SCIM_PROVIDER_STANDARDS[stack_entry.name]}
        )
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
    authorized_clients: list[keycloak.openid.Client],
) -> ScimServiceProviderConfig:
    """Configure a realm's inbound SCIM server with ``scim_server_spec``.

    Shared by the deployed stacks and local-dev's apps-infra stack.

    :param realm: Realm whose inbound SCIM server this configures.
    :param keycloak_url: Keycloak base URL.
    :param scim_client: The account from ``create_scim_config_manager``.
    :param depends_on: Its role grants, plus the realm when the same program
        creates it.
    :param authorized_clients: The realm's clients allowed to call the server,
        replacing the live list. Their outputs order the config after them,
        and a replaced client's new id is written in the same apply.
    :returns: The config resource.
    :rtype: ScimServiceProviderConfig
    """
    return ScimServiceProviderConfig(
        f"{realm}-scim-service-provider-config",
        keycloak_url=keycloak_url,
        client_id=scim_client.client_id,
        client_secret=scim_client.client_secret,
        spec=scim_server_spec(realm),
        authorized_clients=[client.client_id for client in authorized_clients],
        authorized_client_ids=[client.id for client in authorized_clients],
        opts=ResourceOptions(depends_on=depends_on),
    )


def create_scim_resources(
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    olapps_clients: dict[str, keycloak.openid.Client],
) -> None:
    """Create the SCIM admin account, olapps' SCIM server and remote providers.

    :param keycloak_provider: Provider for the Keycloak instance.
    :param keycloak_url: Keycloak base URL.
    :param olapps_clients: olapps' clients by clientId, from
        ``create_olapps_realm``; must hold every ``OLAPPS_SCIM_SERVER_CLIENTS``.
    """
    remote_providers = [
        remote_provider_spec(entry)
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

    # mitxonline's scim_sync goes to olapps.
    create_scim_service_provider_config(
        "olapps",
        keycloak_url,
        scim_client,
        depends_on=list(role_grants),
        authorized_clients=[
            olapps_clients[client_id] for client_id in OLAPPS_SCIM_SERVER_CLIENTS
        ],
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
