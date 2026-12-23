"""Keycloak identity that Pulumi uses to manage OpenMetadata as an admin.

OpenMetadata reserves bots, their roles and their tokens for admins, and only
``initialAdmins`` (applications/open_metadata) are admins. That list names this
client's service account, so the OpenMetadata dynamic providers
(ol_infrastructure.providers.openmetadata) can get an admin token with
client_credentials instead of a long-lived admin JWT made by hand.

The client is granted no Keycloak roles beyond the realm's default roles, which
every service account gets: its access comes from OpenMetadata alone.
"""

import json

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import Output, ResourceOptions

from ol_infrastructure.substructure.keycloak.client_policies import MANAGED_CLIENT_ARGS

REALM_NAME = "ol-data-platform"
OPENMETADATA_PROVISIONER_CLIENT_ID = "ol-openmetadata-provisioner"
# Keycloak names every service account user after its client.
OPENMETADATA_PROVISIONER_USERNAME = (
    f"service-account-{OPENMETADATA_PROVISIONER_CLIENT_ID}"
)
OPENMETADATA_PROVISIONER_VAULT_MOUNT = "secret-openmetadata"
OPENMETADATA_PROVISIONER_VAULT_NAME = "pulumi-provisioner"


def create_openmetadata_provisioner_resources(
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    realm: keycloak.Realm,
    *,
    enabled: bool,
) -> None:
    """Declare the provisioner client and its Vault secret.

    :param keycloak_provider: Provider for the Keycloak instance.
    :param keycloak_url: Base URL of the Keycloak instance.
    :param realm: The ``ol-data-platform`` realm.
    :param enabled: Whether the client may authenticate.
    """
    resource_options = ResourceOptions(provider=keycloak_provider)

    provisioner_client = keycloak.openid.Client(
        "ol-data-platform-openmetadata-provisioner-client",
        name="ol-data-platform-openmetadata-provisioner-client",
        realm_id=realm.id,
        client_id=OPENMETADATA_PROVISIONER_CLIENT_ID,
        enabled=enabled,
        access_type="CONFIDENTIAL",
        service_accounts_enabled=True,
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    # OpenMetadata takes the principal from the first of email,
    # preferred_username and sub that the token carries. A service account has
    # no email, and preferred_username otherwise depends on the realm's default
    # client scopes, so the claim is mapped on the client itself.
    keycloak.openid.UserPropertyProtocolMapper(
        "ol-data-platform-openmetadata-provisioner-username-mapper",
        realm_id=realm.id,
        client_id=provisioner_client.id,
        name="preferred_username",
        user_property="username",
        claim_name="preferred_username",
        add_to_access_token=True,
        add_to_id_token=False,
        add_to_userinfo=False,
        opts=resource_options,
    )

    # The realm's default scopes include `email`, which gives a service account,
    # having no email, `email_verified: false`. OpenMetadata 2.1 rejects any
    # provider token carrying that (SecurityUtil.validateEmailVerifiedClaim),
    # so every call the provisioner made returned 401. An absent claim passes.
    # `roles` stays: its audience resolution is what puts ol-open_metadata-client
    # in aud, which 2.1 also requires (ProviderTokenValidator).
    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-openmetadata-provisioner-default-scopes",
        realm_id=realm.id,
        client_id=provisioner_client.id,
        default_scopes=["acr", "basic", "profile", "roles", "web-origins"],
        opts=resource_options,
    )

    # Filed in OpenMetadata's own kv mount, next to the team sync client: the
    # secret makes its holder an OpenMetadata admin, so it stays out of reach of
    # any broad secret-operations grant. Pulumi reads it, and so does the
    # team-keycloak-sync CronOMJob, which resets users' roles and isAdmin.
    vault.generic.Secret(
        "ol-data-platform-openmetadata-provisioner-vault-credentials",
        path=f"{OPENMETADATA_PROVISIONER_VAULT_MOUNT}/{OPENMETADATA_PROVISIONER_VAULT_NAME}",
        data_json=Output.all(
            token_url=(
                f"{keycloak_url}/realms/{REALM_NAME}/protocol/openid-connect/token"
            ),
            client_id=provisioner_client.client_id,
            client_secret=provisioner_client.client_secret,
        ).apply(json.dumps),
    )
