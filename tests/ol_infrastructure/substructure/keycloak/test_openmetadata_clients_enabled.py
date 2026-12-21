"""The OpenMetadata service clients take their enabled state from the stack."""

import asyncio
import functools

import pulumi
import pulumi_keycloak as keycloak
import pytest

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.openmetadata_provisioner import (
    create_openmetadata_provisioner_resources,
)
from ol_infrastructure.substructure.keycloak.openmetadata_team_sync import (
    create_openmetadata_team_sync_resources,
)


class _RecordingMocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: list[pulumi.runtime.MockResourceArgs] = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append(args)
        outputs = dict(args.inputs)
        if args.typ == "keycloak:openid/client:Client":
            outputs["clientSecret"] = "test-secret"  # pragma: allowlist secret
        return [f"{args.name}_id", outputs]

    def call(self, args: pulumi.runtime.MockCallArgs):
        if args.token == "keycloak:openid/getClient:getClient":  # noqa: S105
            return {"id": "realm-management-id"}
        return {}


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    ("create_resources", "client_name"),
    [
        (
            functools.partial(
                create_openmetadata_team_sync_resources, existing_team_group_ids={}
            ),
            "ol-data-platform-openmetadata-team-sync-client",
        ),
        (
            create_openmetadata_provisioner_resources,
            "ol-data-platform-openmetadata-provisioner-client",
        ),
    ],
)
def test_client_receives_requested_enabled_state(
    create_resources, client_name, enabled
):
    recording = _RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        realm = keycloak.Realm("ol-data-platform", realm="ol-data-platform")
        create_resources(
            keycloak_provider=None,
            keycloak_url="https://keycloak.example",
            realm=realm,
            enabled=enabled,
        )

    register()
    (client,) = [r for r in recording.resources if r.name == client_name]
    assert client.inputs["enabled"] is enabled
