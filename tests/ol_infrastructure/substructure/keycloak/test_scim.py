"""The deployed olapps inbound SCIM server must accept mitol.scim's bulk requests.

mitxonline's scim_sync sends /Users/Bulk in chunks of
MITOL_SCIM_KEYCLOAK_BULK_OPERATIONS_COUNT (250), and the server answers a
larger request than its bulk.maxOperations with a 500. Production's was 100
when read on 2026-12-07. Its authorizedClients were set in the admin console,
so the deployed stacks must leave that list alone.
"""

import asyncio

import pulumi
import pulumi_keycloak as keycloak
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.scim import (
    MITOL_SCIM_BULK_OPERATIONS,
    create_scim_resources,
)
from tests.ol_infrastructure.recording_mocks import RecordingMocks

CONFIG_NAME = "olapps-scim-service-provider-config"


@pytest.fixture
def mocks() -> RecordingMocks:
    """Record every resource create_scim_resources registers."""
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    # pulumi.runtime.test waits for every resource registration to finish
    # before returning, so the mocks hold all of them once this returns.
    @pulumi.runtime.test
    def register():
        create_scim_resources(
            keycloak.Provider("keycloak", url="https://sso.example.com"),
            "https://sso.example.com",
        )

    register()
    return recording


def _config(mocks: RecordingMocks) -> pulumi.runtime.MockResourceArgs:
    (resource,) = [r for r in mocks.resources if r.name == CONFIG_NAME]
    return resource


def test_olapps_server_is_active_and_takes_a_full_mitol_scim_bulk(mocks):
    inputs = _config(mocks).inputs
    assert inputs["realm"] == "olapps"
    assert inputs["spec"] == {
        "active": True,
        "bulk": {"maxOperations": MITOL_SCIM_BULK_OPERATIONS},
    }


def test_olapps_authorized_clients_are_left_unmanaged(mocks):
    assert _config(mocks).inputs.get("authorized_clients") is None
