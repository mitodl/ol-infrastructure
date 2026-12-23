"""Fine-grained admin permissions (v2) shared by the realms' service accounts."""

from collections.abc import Sequence

import pulumi_keycloak as keycloak
from pulumi import InvokeOutputOptions, Resource, ResourceOptions


def create_service_account_policy(  # noqa: PLR0913
    resource_name: str,
    *,
    keycloak_provider: keycloak.Provider,
    realm_name: str,
    realm: keycloak.Realm,
    client: keycloak.openid.Client,
    policy_name: str,
    description: str,
    lookup_depends_on: Sequence[Resource],
) -> keycloak.openid.ClientUserPolicy:
    """Declare a policy that matches one client's service account.

    :param resource_name: Pulumi name of the policy.
    :param keycloak_provider: Provider for the Keycloak instance.
    :param realm_name: Name of the realm.
    :param realm: The realm, with admin permissions enabled.
    :param client: The client whose service account the policy matches.
    :param policy_name: Name of the policy in Keycloak.
    :param description: Description of the policy in Keycloak.
    :param lookup_depends_on: Resources to wait for before looking up the
        ``admin-permissions`` client, besides the realm. That client exists only
        once the realm has admin permissions enabled, and a preview still runs
        the lookup when a dependency is only being updated or imported, as the
        realm is on the apply that enables them. So include one that the same
        apply creates.
    :returns: The policy, to pass to the ``*AdminPermissions`` resources.
    :rtype: keycloak.openid.ClientUserPolicy
    """
    admin_permissions_client = keycloak.openid.get_client_output(
        realm_id=realm_name,
        client_id="admin-permissions",
        opts=InvokeOutputOptions(
            provider=keycloak_provider, depends_on=[realm, *lookup_depends_on]
        ),
    )
    # Matches while the client has authorization services off: for a client
    # that is a resource server, Keycloak takes the identity's id from the
    # client rather than its service account (KeycloakIdentity), and this user
    # policy would stop matching.
    return keycloak.openid.ClientUserPolicy(
        resource_name,
        realm_id=realm.id,
        resource_server_id=admin_permissions_client.id,
        name=policy_name,
        description=description,
        users=[client.service_account_user_id],
        logic="POSITIVE",
        decision_strategy="UNANIMOUS",
        opts=ResourceOptions(provider=keycloak_provider),
    )
