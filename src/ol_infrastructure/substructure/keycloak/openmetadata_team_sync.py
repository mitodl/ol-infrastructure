"""Keycloak side of the OpenMetadata team membership sync.

The om-ingest-team-keycloak-sync CronOMJob (substructure/open_metadata) mirrors
each OpenMetadata team into a child of the group declared here. Pulumi owns the
groups, one per team in ``access_control.TEAMS``; the job writes only their
members.

These groups are separate from the client roles on ``ol-open_metadata-client``,
which feed OpenMetadata's ``roles`` claim. Nothing here maps a role to a group,
so membership grants no access until a consumer is wired to it.
"""

import json
from collections.abc import Mapping

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import InvokeOptions, InvokeOutputOptions, Output, ResourceOptions

from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
    MANAGED_CLIENT_ARGS,
)
from ol_infrastructure.substructure.open_metadata.access_control import TEAMS

REALM_NAME = "ol-data-platform"


def create_openmetadata_team_sync_resources(
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    realm: keycloak.Realm,
    *,
    enabled: bool,
    existing_team_group_ids: Mapping[str, str],
) -> None:
    """Declare the team groups, the sync job's client and grants, and its secret.

    :param keycloak_provider: Provider for the Keycloak instance.
    :param keycloak_url: Base URL of the Keycloak instance.
    :param realm: The ``ol-data-platform`` realm, with admin permissions enabled.
    :param enabled: Whether the sync job's client may authenticate.
    :param existing_team_group_ids: Ids of team groups that already exist in
        Keycloak, by team name, to import instead of create.
    """
    resource_options = ResourceOptions(provider=keycloak_provider)

    parent_group = keycloak.Group(
        "ol-data-platform-openmetadata-teams-group",
        realm_id=realm.id,
        name="openmetadata-teams",
        opts=resource_options,
    )

    # Declared here rather than created by the job, because a fine-grained
    # permission names its groups by id and does not reach a group's children
    # (GroupPermissionsV2 evaluates only the group asked about), so a group the
    # job made at run time could not be covered without granting every group in
    # the realm. The job created them before that, so a stack whose realm still
    # has them lists their ids in config and adopts them with their members.
    # Attributes are left to Keycloak: the Production realm's SCIM extension
    # stamps a meta.created attribute on each group.
    team_groups = [
        keycloak.Group(
            f"ol-data-platform-openmetadata-team-{team.name}-group",
            realm_id=realm.id,
            parent_id=parent_group.id,
            name=team.name,
            opts=resource_options.merge(
                ResourceOptions(
                    ignore_changes=["attributes"],
                    import_=(
                        f"{REALM_NAME}/{existing_team_group_ids[team.name]}"
                        if team.name in existing_team_group_ids
                        else None
                    ),
                )
            ),
        )
        for team in TEAMS
    ]

    # Client-credentials only: no human logs in as this, so there is no redirect
    # URI and a leaked secret buys only what the grants below allow.
    sync_client = keycloak.openid.Client(
        "ol-data-platform-openmetadata-team-sync-client",
        name="ol-data-platform-openmetadata-team-sync-client",
        realm_id=realm.id,
        client_id="ol-openmetadata-team-sync",
        enabled=enabled,
        access_type="CONFIDENTIAL",
        service_accounts_enabled=True,
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    # basic carries sub, roles carries the realm-management roles, and
    # kc-admin-api the audience the Admin API requires since 26.8.2. Service
    # account only, so it is a default scope.
    keycloak.openid.ClientDefaultScopes(
        "ol-openmetadata-team-sync-default-scopes",
        realm_id=realm.id,
        client_id=sync_client.id,
        default_scopes=["basic", "roles", ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )

    # view-users covers every read the job makes: listing users and the team
    # groups' children and members, and each user's effective realm roles
    # (UserResource.getRoleMappings checks view on the user). It is read-only.
    # The job used to hold manage-users, which also lets its holder map any
    # non-admin realm role to any user (RolePermissionsV2.canMapRole), so this
    # client's secret alone could grant ol-platform-admin.
    realm_management_client = keycloak.openid.get_client(
        realm_id=REALM_NAME,
        client_id="realm-management",
        opts=InvokeOptions(provider=keycloak_provider),
    )
    view_users_role = keycloak.openid.ClientServiceAccountRole(
        "ol-openmetadata-team-sync-service-account-view-users",
        realm_id=realm.id,
        service_account_user_id=sync_client.service_account_user_id,
        client_id=realm_management_client.id,
        role="view-users",
        opts=resource_options,
    )

    # Adding or removing a member needs manage-group-membership on the user and
    # manage-membership on the group (UserResource.joinGroup and
    # removeMembership check both), so the user grant alone reaches no group.
    # Neither scope maps roles. The admin-permissions client exists only once
    # the realm has admin permissions enabled, hence the depends_on on the realm.
    # A preview still runs the lookup when a dependency is only being updated or
    # imported, as the realm and the team groups are on the apply that enables
    # admin permissions, so it also waits on the view-users grant, which that
    # apply creates.
    admin_permissions_client = keycloak.openid.get_client_output(
        realm_id=REALM_NAME,
        client_id="admin-permissions",
        opts=InvokeOutputOptions(
            provider=keycloak_provider, depends_on=[realm, view_users_role]
        ),
    )
    # Matches while the client has authorization services off: for a client
    # that is a resource server, Keycloak takes the identity's id from the
    # client rather than its service account (KeycloakIdentity), and this user
    # policy would stop matching.
    sync_policy = keycloak.openid.ClientUserPolicy(
        "ol-openmetadata-team-sync-admin-policy",
        realm_id=realm.id,
        resource_server_id=admin_permissions_client.id,
        name="ol-openmetadata-team-sync-service-account",
        description="The OpenMetadata team sync job's service account",
        users=[sync_client.service_account_user_id],
        logic="POSITIVE",
        decision_strategy="UNANIMOUS",
        opts=resource_options,
    )
    keycloak.UsersAdminPermissions(
        "ol-openmetadata-team-sync-users-permission",
        realm_id=realm.id,
        name="ol-openmetadata-team-sync-user-group-membership",
        description="Lets the OpenMetadata team sync change users' group membership",
        scopes=["manage-group-membership"],
        policies=[sync_policy.id],
        opts=resource_options,
    )
    # An empty group list would make this permission cover every group in the
    # realm.
    if team_groups:
        keycloak.GroupAdminPermissions(
            "ol-openmetadata-team-sync-groups-permission",
            realm_id=realm.id,
            name="ol-openmetadata-team-sync-team-membership",
            description="Lets the OpenMetadata team sync add and remove team members",
            group_ids=[group.id for group in team_groups],
            scopes=["manage-membership"],
            policies=[sync_policy.id],
            opts=resource_options,
        )

    # Read by the open_metadata application stack into the om-team-keycloak-sync
    # Kubernetes secret. Filed in OpenMetadata's own kv mount, which that stack
    # creates, rather than secret-operations/sso/ with the other clients:
    # an application policy with a broad secret-operations grant (as
    # odl_video_service's secret-operations/* was) would reach it, and this
    # secret can read every user in the realm.
    vault.generic.Secret(
        "ol-data-platform-openmetadata-team-sync-vault-credentials",
        path="secret-openmetadata/keycloak-team-sync",
        data_json=Output.all(
            url=f"{keycloak_url}/realms/{REALM_NAME}",
            admin_url=f"{keycloak_url}/admin/realms/{REALM_NAME}",
            client_id=sync_client.client_id,
            client_secret=sync_client.client_secret,
            parent_group_id=parent_group.id,
        ).apply(json.dumps),
    )
