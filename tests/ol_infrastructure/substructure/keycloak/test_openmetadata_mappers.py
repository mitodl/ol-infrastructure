"""Clients whose tokens reach OpenMetadata must send the `roles` claim it reads.

OpenMetadata takes a Keycloak token with no `roles` claim as a user with no roles,
so a token that has its audience but not the claim can cost the user their roles.
"""

import asyncio

import pulumi
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.ol_data_platform import (
    _openmetadata_api_mappers,
)
from tests.ol_infrastructure.recording_mocks import KeycloakRecordingMocks

ROLES_MAPPER = (
    "keycloak:openid/userClientRoleProtocolMapper:UserClientRoleProtocolMapper"
)
AUDIENCE_MAPPER = "keycloak:openid/audienceProtocolMapper:AudienceProtocolMapper"


@pytest.fixture
def mocks():
    """Record the mappers registered for a client that calls OpenMetadata."""
    recording = KeycloakRecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        _openmetadata_api_mappers(
            "caller",
            pulumi.Output.from_input("ol-data-platform"),
            pulumi.Output.from_input("caller-uuid"),
            pulumi.Output.from_input("ol-open_metadata-client"),
            pulumi.ResourceOptions(),
        )

    register()
    return recording


def test_roles_claim_is_in_both_tokens(mocks):
    """The access token needs it too: the `roles` scope gives it the audience."""
    (mapper,) = mocks.of_type(ROLES_MAPPER)
    assert mapper["clientId"] == "caller-uuid"
    assert mapper["claimName"] == "roles"
    assert mapper["clientIdForRoleMappings"] == "ol-open_metadata-client"
    assert mapper["multivalued"] is True
    assert mapper["addToIdToken"] is True
    assert mapper["addToAccessToken"] is True
    assert mapper["addToUserinfo"] is False


def test_audience_is_added_to_the_id_token_only(mocks):
    """OpenMetadata is sent the ID token, and nothing here needs more."""
    (mapper,) = mocks.of_type(AUDIENCE_MAPPER)
    assert mapper["clientId"] == "caller-uuid"
    assert mapper["includedClientAudience"] == "ol-open_metadata-client"
    assert mapper["addToIdToken"] is True
    assert mapper["addToAccessToken"] is False
