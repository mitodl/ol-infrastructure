"""Keycloak client for access-forge, which onboards ol-data-platform users.

Its "Process Users" workflow (https://github.com/mitodl/access-forge) creates the
users listed in a CSV file, gives each one a realm role, and invites it to the
organization that owns its email domain.
"""

from collections.abc import Mapping

import pulumi_keycloak as keycloak
from pulumi import Output, ResourceOptions, export

from ol_infrastructure.substructure.keycloak.admin_permissions import (
    create_service_account_policy,
)
from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
    MANAGED_CLIENT_ARGS,
)

REALM_NAME = "ol-data-platform"

# The realm roles access-forge may give a user. ol-platform-admin is left out on
# purpose: a realm admin grants that role by hand.
ASSIGNABLE_REALM_ROLES = (
    "ol-data-analyst",
    "ol-data-engineer",
    "ol-instructor",
    "ol-researcher",
)

# access-forge creates its users in this group and can edit only its members. The
# group grants them nothing. Don't make a member an administrator. Delete the account
# and create it again by hand first, so that nothing this client set on it remains.
ONBOARDED_USERS_GROUP = "access-forge-onboarded-users"


def create_access_forge_client(
    keycloak_provider: keycloak.Provider,
    realm: keycloak.Realm,
    *,
    realm_management_client_id: str,
    realm_roles: Mapping[str, keycloak.Role],
    organizations: Mapping[str, keycloak.Organization],
) -> None:
    """Declare access-forge's client and the permissions onboarding needs.

    :param keycloak_provider: Provider for the Keycloak instance.
    :param realm: The ``ol-data-platform`` realm, with admin permissions enabled.
    :param realm_management_client_id: Id of the realm's ``realm-management`` client.
    :param realm_roles: The realm's roles by name, including every one of
        ``ASSIGNABLE_REALM_ROLES``.
    :param organizations: The organizations it may invite users to, by name.
    :raises ValueError: If ``organizations`` is empty.
    """
    if not organizations:
        # Keycloak reads a permission without ids as covering all of them.
        msg = "access-forge needs at least one organization to scope its invites to"
        raise ValueError(msg)
    resource_options = ResourceOptions(provider=keycloak_provider)

    client = keycloak.openid.Client(
        "ol-data-platform-access-forge-client",
        name="ol-data-platform-access-forge-client",
        realm_id=realm.id,
        client_id="ol-access-forge",
        enabled=True,
        access_type="CONFIDENTIAL",
        service_accounts_enabled=True,
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "ol-access-forge-default-scopes",
        realm_id=realm.id,
        client_id=client.id,
        default_scopes=["basic", "roles", ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )

    # Read-only. view-realm is what lets it look a role up by name, and
    # query-organizations lets it list organizations, which returns only the ones
    # the permission below lets it view.
    service_account_roles = [
        keycloak.openid.ClientServiceAccountRole(
            f"ol-access-forge-service-account-{role}",
            realm_id=realm.id,
            service_account_user_id=client.service_account_user_id,
            client_id=realm_management_client_id,
            role=role,
            opts=resource_options,
        )
        for role in ("view-users", "view-realm", "query-organizations")
    ]

    policy = create_service_account_policy(
        "ol-access-forge-admin-policy",
        keycloak_provider=keycloak_provider,
        realm_name=REALM_NAME,
        realm=realm,
        client=client,
        policy_name="ol-access-forge-service-account",
        description="access-forge's service account",
        lookup_depends_on=service_account_roles,
    )
    # Creating a user otherwise needs manage on every user in the realm. A caller that
    # puts the new user in a group it can manage the members of doesn't need that
    # (UsersResource.canCreateGroupMembers), and then manages only that group's
    # members. It can't add an existing user to the group, because that needs
    # manage-group-membership on the user.
    # Attributes are left to Keycloak: the Production realm's SCIM extension
    # stamps a meta.created attribute on each group.
    onboarded_group = keycloak.Group(
        "ol-access-forge-onboarded-users-group",
        realm_id=realm.id,
        name=ONBOARDED_USERS_GROUP,
        opts=resource_options.merge(ResourceOptions(ignore_changes=["attributes"])),
    )
    keycloak.GroupAdminPermissions(
        "ol-access-forge-onboarded-users-permission",
        realm_id=realm.id,
        name="ol-access-forge-onboarded-users",
        description="Lets access-forge create users in this group and manage them",
        group_ids=[onboarded_group.id],
        scopes=["manage-members", "manage-membership"],
        policies=[policy.id],
        opts=resource_options,
    )
    # map-roles covers only the user side. The role itself needs map-role below.
    keycloak.UsersAdminPermissions(
        "ol-access-forge-users-permission",
        realm_id=realm.id,
        name="ol-access-forge-user-roles",
        description="Lets access-forge give users the roles it may assign",
        scopes=["map-roles"],
        policies=[policy.id],
        opts=resource_options,
    )
    keycloak.RoleAdminPermissions(
        "ol-access-forge-roles-permission",
        realm_id=realm.id,
        name="ol-access-forge-assignable-roles",
        description="The realm roles access-forge may give a user",
        role_ids=[realm_roles[name].id for name in ASSIGNABLE_REALM_ROLES],
        scopes=["map-role"],
        policies=[policy.id],
        opts=resource_options,
    )
    # Inviting needs manage, and Keycloak has no narrower scope for it, so this
    # client can also edit or delete the organization.
    keycloak.OrganizationAdminPermissions(
        "ol-access-forge-organizations-permission",
        realm_id=realm.id,
        name="ol-access-forge-organization-invites",
        description="Lets access-forge invite users to and manage these orgs",
        organization_ids=[organization.id for organization in organizations.values()],
        scopes=["view", "manage"],
        policies=[policy.id],
        opts=resource_options,
    )

    # Copied into access-forge's GitHub Actions secrets by hand. Not written to
    # Vault: nothing there reads it, and it can create users and give them roles.
    # Replacing the client generates a new secret, and onboarding fails until that
    # one is copied over too.
    export(
        "access_forge_client",
        Output.secret(
            {
                "realm": REALM_NAME,
                "client_id": client.client_id,
                "client_secret": client.client_secret,
            }
        ),
    )
