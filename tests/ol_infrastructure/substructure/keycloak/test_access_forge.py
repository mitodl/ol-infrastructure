"""What access-forge's client may do in the ol-data-platform realm.

It must not be able to grant ol-platform-admin, manage the realm, or edit users it
didn't create.
"""

import asyncio

import pulumi
import pulumi_keycloak as keycloak
import pytest

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.access_forge import (
    ASSIGNABLE_REALM_ROLES,
    create_access_forge_client,
)
from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
)

SERVICE_ACCOUNT = "ol-data-platform-access-forge-client_service_account"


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


@pytest.fixture
def mocks():
    recording = _RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        realm = keycloak.Realm("ol-data-platform", realm="ol-data-platform")
        create_access_forge_client(
            keycloak_provider=None,
            realm=realm,
            realm_management_client_id="realm-management-id",
            realm_roles={
                name: keycloak.Role(name, realm_id=realm.id, name=name)
                for name in ("ol-platform-admin", *ASSIGNABLE_REALM_ROLES)
            },
            organizations={
                "MIT": keycloak.Organization("mit", realm="ol-data-platform")
            },
        )

    register()
    return recording


def _named(mocks, name):
    (resource,) = [r for r in mocks.resources if r.name == name]
    return resource


def test_realm_management_roles_are_read_only(mocks):
    """manage-users maps any realm role, and manage-realm edits the realm."""
    roles = {
        r.inputs["role"]
        for r in mocks.resources
        if r.typ == "keycloak:openid/clientServiceAccountRole:ClientServiceAccountRole"
    }
    assert roles == {"view-users", "view-realm", "query-organizations"}


def test_platform_admin_is_not_assignable(mocks):
    """The role permission names the everyday roles and never the admin one."""
    permission = _named(mocks, "ol-access-forge-roles-permission")
    # Empty roleIds would mean every role in the realm.
    assert set(permission.inputs["roleIds"]) == {
        f"{name}_id" for name in ASSIGNABLE_REALM_ROLES
    }
    assert "ol-platform-admin" not in ASSIGNABLE_REALM_ROLES
    assert permission.inputs["scopes"] == ["map-role"]


def test_it_manages_only_the_users_it_creates(mocks):
    """Manage on all users would cover every account in the realm."""
    assert _named(mocks, "ol-access-forge-users-permission").inputs["scopes"] == [
        "map-roles"
    ]
    group = _named(mocks, "ol-access-forge-onboarded-users-permission")
    # Empty groupIds would mean every group in the realm.
    assert group.inputs["groupIds"] == ["ol-access-forge-onboarded-users-group_id"]
    assert group.inputs["scopes"] == ["manage-members", "manage-membership"]


def test_invites_are_limited_to_the_given_organizations(mocks):
    """The organization permission names the organizations it covers."""
    permission = _named(mocks, "ol-access-forge-organizations-permission")
    assert permission.inputs["organizationIds"] == ["mit_id"]


def test_permissions_apply_only_to_the_service_account(mocks):
    """Every permission uses the one policy, which matches one service account."""
    policy = _named(mocks, "ol-access-forge-admin-policy")
    assert policy.inputs["users"] == [SERVICE_ACCOUNT]
    assert policy.inputs["resourceServerId"] == "admin-permissions-id"
    permissions = [r for r in mocks.resources if r.typ.endswith("AdminPermissions")]
    assert len(permissions) == 4
    for permission in permissions:
        assert permission.inputs["policies"] == [f"{policy.name}_id"]


def test_token_gets_the_admin_api_audience(mocks):
    """A service-account-only client takes the Admin API audience as a default."""
    defaults = _named(mocks, "ol-access-forge-default-scopes")
    assert ADMIN_API_SCOPE_NAME in defaults.inputs["defaultScopes"]


def test_no_organizations_is_refused():
    """An empty organizationIds would cover every organization in the realm."""
    with pytest.raises(ValueError, match="at least one organization"):
        create_access_forge_client(
            keycloak_provider=None,
            realm=None,
            realm_management_client_id="realm-management-id",
            realm_roles={},
            organizations={},
        )
