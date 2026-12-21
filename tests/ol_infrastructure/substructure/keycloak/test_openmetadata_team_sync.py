"""What the OpenMetadata team-sync client may do in the ol-data-platform realm.

Its token needs the Admin API audience, and its grants must stop at reading users
and changing membership of the declared team groups: manage-users would let the
client's secret map any non-admin realm role, ol-platform-admin included.
"""

import asyncio

import pulumi
import pulumi_keycloak as keycloak
import pytest

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak import openmetadata_team_sync
from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
)
from ol_infrastructure.substructure.keycloak.openmetadata_team_sync import (
    create_openmetadata_team_sync_resources,
)
from ol_infrastructure.substructure.open_metadata.access_control import TEAMS


class _RecordingMocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: list[pulumi.runtime.MockResourceArgs] = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append(args)
        outputs = dict(args.inputs)
        if args.typ == "keycloak:openid/client:Client":
            outputs["clientSecret"] = "test-secret"  # pragma: allowlist secret
            outputs["serviceAccountUserId"] = f"{args.name}_service_account"
        return [f"{args.name}_id", outputs]

    def call(self, args: pulumi.runtime.MockCallArgs):
        if args.token == "keycloak:openid/getClient:getClient":  # noqa: S105
            return {"id": f"{args.args['clientId']}-id"}
        return {}


def _record() -> _RecordingMocks:
    recording = _RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        realm = keycloak.Realm("ol-data-platform", realm="ol-data-platform")
        create_openmetadata_team_sync_resources(
            keycloak_provider=None,
            keycloak_url="https://keycloak.example",
            realm=realm,
            enabled=True,
            existing_team_group_ids={"analytics": "existing-analytics-id"},
        )

    register()
    return recording


@pytest.fixture
def mocks():
    return _record()


def test_team_sync_client_gets_admin_api_scope_by_default(mocks):
    """A service-account-only client takes the Admin API audience as a default."""
    (defaults,) = [
        r
        for r in mocks.resources
        if r.name == "ol-openmetadata-team-sync-default-scopes"
    ]
    assert ADMIN_API_SCOPE_NAME in defaults.inputs["defaultScopes"]
    assert {"basic", "roles"} <= set(defaults.inputs["defaultScopes"])


def _named(mocks, name):
    (resource,) = [r for r in mocks.resources if r.name == name]
    return resource


def test_service_account_reads_users_but_cannot_manage_them(mocks):
    """view-users is its only realm-management role; manage-users maps roles."""
    roles = {
        r.inputs["role"]
        for r in mocks.resources
        if r.typ == "keycloak:openid/clientServiceAccountRole:ClientServiceAccountRole"
    }
    assert roles == {"view-users"}


def test_group_membership_is_granted_on_the_team_groups_only(mocks):
    """The group permission names each declared team's group and nothing else."""
    team_groups = {
        r.name: r
        for r in mocks.resources
        if r.typ == "keycloak:index/group:Group"
        and r.inputs.get("parentId") == "ol-data-platform-openmetadata-teams-group_id"
    }
    assert {r.inputs["name"] for r in team_groups.values()} == {
        team.name for team in TEAMS
    }
    groups_permission = _named(mocks, "ol-openmetadata-team-sync-groups-permission")
    # Empty groupIds would mean every group in the realm.
    assert set(groups_permission.inputs["groupIds"]) == {
        f"{name}_id" for name in team_groups
    }
    assert (
        "ol-data-platform-openmetadata-teams-group_id"
        not in groups_permission.inputs["groupIds"]
    )
    assert groups_permission.inputs["scopes"] == ["manage-membership"]


def test_no_permission_grants_role_mapping_or_management(mocks):
    """Only the two membership scopes are granted, both to the sync account."""
    permissions = [
        r
        for r in mocks.resources
        if r.typ
        in {
            "keycloak:index/usersAdminPermissions:UsersAdminPermissions",
            "keycloak:index/groupAdminPermissions:GroupAdminPermissions",
        }
    ]
    assert sorted(scope for r in permissions for scope in r.inputs["scopes"]) == [
        "manage-group-membership",
        "manage-membership",
    ]
    policy = _named(mocks, "ol-openmetadata-team-sync-admin-policy")
    assert policy.inputs["resourceServerId"] == "admin-permissions-id"
    assert policy.inputs["users"] == [
        "ol-data-platform-openmetadata-team-sync-client_service_account"
    ]
    for permission in permissions:
        assert permission.inputs["policies"] == [f"{policy.name}_id"]


def test_existing_team_groups_are_imported(mocks):
    """A group the job made before Pulumi owned it is adopted, not recreated."""
    analytics = _named(mocks, "ol-data-platform-openmetadata-team-analytics-group")
    b2b = _named(mocks, "ol-data-platform-openmetadata-team-b2b-group")
    assert analytics.resource_id == "ol-data-platform/existing-analytics-id"
    assert not b2b.resource_id


def test_no_group_permission_without_team_groups(monkeypatch):
    """An empty groupIds would cover every group in the realm."""
    monkeypatch.setattr(openmetadata_team_sync, "TEAMS", [])
    recording = _record()
    assert not [
        r
        for r in recording.resources
        if r.name == "ol-openmetadata-team-sync-groups-permission"
    ]
