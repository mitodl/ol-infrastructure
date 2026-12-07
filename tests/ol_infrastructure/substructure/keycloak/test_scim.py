"""Every stack's SCIM configuration is Production's, declared once in code.

The olapps inbound SCIM server and the remote providers were configured by hand
per environment and had drifted (bulk.maxOperations was 15 on CI, 250 on QA and
100 on Production when read on 2026-12-07; CI and QA did not replay failed
pushes). Production's values are now declared in scim.py.
"""

import asyncio
from pathlib import Path

import pulumi
import pulumi_keycloak as keycloak
import pytest
import yaml

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.providers.keycloak_scim import ScimRemoteProviderSpec
from ol_infrastructure.substructure.keycloak import scim
from ol_infrastructure.substructure.keycloak.scim import (
    OLAPPS_SCIM_SERVER_CLIENTS,
    SCIM_PROVIDER_STANDARDS,
    create_scim_resources,
    remote_provider_spec,
    scim_server_spec,
)
from tests.ol_infrastructure.recording_mocks import RecordingMocks

CONFIG_NAME = "olapps-scim-service-provider-config"
STACK_DIR = Path(scim.__file__).parent
STACK_ONLY_KEYS = {"realm", "name", "base_url", "enabled", "authentication_list"}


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
            {
                client_id: keycloak.openid.Client(
                    client_id,
                    realm_id="olapps",
                    client_id=client_id,
                    access_type="CONFIDENTIAL",
                )
                for client_id in OLAPPS_SCIM_SERVER_CLIENTS
            },
        )

    register()
    return recording


def _config(mocks: RecordingMocks) -> pulumi.runtime.MockResourceArgs:
    (resource,) = [r for r in mocks.resources if r.name == CONFIG_NAME]
    return resource


def test_the_deployed_server_gets_the_standard_and_both_clients(mocks):
    inputs = _config(mocks).inputs

    assert inputs["realm"] == "olapps"
    assert inputs["spec"] == scim_server_spec("olapps").to_scim()
    assert inputs["authorized_clients"] == list(OLAPPS_SCIM_SERVER_CLIENTS)
    # mitol.scim's default MITOL_SCIM_KEYCLOAK_BULK_OPERATIONS_COUNT.
    assert inputs["spec"]["bulk"]["maxOperations"] == 250


@pytest.mark.parametrize("stack", ["CI", "QA", "Production"])
def test_stacks_declare_only_what_varies_by_environment(stack):
    entries = yaml.safe_load((STACK_DIR / f"Pulumi.{stack}.yaml").read_text())[
        "config"
    ]["keycloak_scim:remote_providers"]

    for entry in entries:
        assert set(entry) <= STACK_ONLY_KEYS
        spec = remote_provider_spec(
            {
                **entry,
                "authentication_list": [
                    {"authentication_type": "BEARER", "authentication_token": "t"}
                ],
            }
        )
        standard = SCIM_PROVIDER_STANDARDS[entry["name"]]
        assert {key: getattr(spec, key) for key in standard} == standard


@pytest.mark.parametrize("name", sorted(SCIM_PROVIDER_STANDARDS))
def test_every_provider_setting_is_declared(name):
    """A hand edit to any of them then shows as drift on the stack's refresh."""
    configurable = set(ScimRemoteProviderSpec.model_fields) - STACK_ONLY_KEYS

    assert set(SCIM_PROVIDER_STANDARDS[name]) == configurable


def test_a_stack_cannot_override_a_standard_setting_and_errors_hide_tokens():
    entry = {
        "realm": "olapps",
        "name": "ol-learn-scim",
        "base_url": "https://api.learn.example.test/scim/v2",
        "enabled": True,
        "replay_on_failure": False,
        "authentication_list": [
            {"authentication_type": "BEARER", "authentication_token": "tok3n"}
        ],
    }

    with pytest.raises(ValueError, match="replay_on_failure") as error:
        remote_provider_spec(entry)
    assert "tok3n" not in str(error.value)
