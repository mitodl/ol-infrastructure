"""The shared realm event settings keep 90 days of login events and every admin event.

RealmEvents replaces the realm's whole event config, so a listener left out of
the list is removed from the realm.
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

from ol_infrastructure.substructure.keycloak.realm_events import create_realm_events
from tests.ol_infrastructure.recording_mocks import RecordingMocks

NINETY_DAYS_SECONDS = 90 * 24 * 60 * 60


@pytest.fixture
def events() -> pulumi.runtime.MockResourceArgs:
    """Register master's event settings and return the recorded resource."""
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        provider = keycloak.Provider(
            "keycloak-master", url="https://keycloak.example", client_id="pulumi"
        )
        create_realm_events(
            "master-realm-events",
            realm_id="master",
            opts=pulumi.ResourceOptions(provider=provider),
        )

    register()
    (resource,) = [
        r
        for r in recording.resources
        if r.typ == "keycloak:index/realmEvents:RealmEvents"
    ]
    return resource


def test_the_realm_and_provider_are_the_callers(events):
    assert events.inputs["realmId"] == "master"
    assert "keycloak-master" in events.provider


def test_login_events_are_kept_for_ninety_days(events):
    assert events.inputs["eventsEnabled"] is True
    assert events.inputs["eventsExpiration"] == NINETY_DAYS_SECONDS
    # An empty list saves Keycloak's default event types, which include
    # CLIENT_LOGIN but not REFRESH_TOKEN.
    assert events.inputs["enabledEventTypes"] == []


def test_admin_events_are_recorded_with_representations(events):
    assert events.inputs["adminEventsEnabled"] is True
    assert events.inputs["adminEventsDetailsEnabled"] is True


def test_the_logging_listener_stays(events):
    assert events.inputs["eventsListeners"] == ["jboss-logging"]
