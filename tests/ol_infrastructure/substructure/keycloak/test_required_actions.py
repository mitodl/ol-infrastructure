"""Email verification must run before the password is set.

Keycloak orders pending required actions by priority, then by name, so an
action left at the default priority of 0 sorts by its Pulumi-generated name and
UPDATE_PASSWORD runs ahead of VERIFY_EMAIL.
"""

import asyncio
from typing import Any

import pulumi
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.required_actions import (
    create_required_actions,
)
from tests.ol_infrastructure.recording_mocks import RecordingMocks


def _register(*, verify_email: bool) -> dict[str, dict[str, Any]]:
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        create_required_actions("ol-apps", "olapps", verify_email=verify_email)

    register()
    return {args.inputs["alias"]: args.inputs for args in recording.resources}


def test_email_is_verified_before_the_password_is_set():
    actions = _register(verify_email=True)
    assert actions["VERIFY_EMAIL"]["priority"] < actions["UPDATE_PASSWORD"]["priority"]


def test_every_action_has_its_own_priority():
    """Equal priorities fall back to name order, which is the bug."""
    priorities = [
        inputs["priority"] for inputs in _register(verify_email=True).values()
    ]
    assert len(set(priorities)) == len(priorities)


@pytest.mark.parametrize("verify_email", [True, False])
def test_only_verify_email_is_a_default_action(verify_email):
    actions = _register(verify_email=verify_email)
    assert actions.pop("VERIFY_EMAIL")["defaultAction"] is verify_email
    assert not any(inputs["defaultAction"] for inputs in actions.values())
