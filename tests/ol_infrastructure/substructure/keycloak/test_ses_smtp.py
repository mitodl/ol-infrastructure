"""The staff realms' SES key can send as one address and do nothing else."""

import asyncio
import json

import pulumi
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.lib.pulumi_helper import parse_stack
from ol_infrastructure.substructure.keycloak.ses_smtp import create_ses_smtp_key
from tests.ol_infrastructure.recording_mocks import RecordingMocks


def _resources(stack: str) -> dict[str, pulumi.runtime.MockResourceArgs]:
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, stack=stack, preview=False)

    @pulumi.runtime.test
    def register():
        create_ses_smtp_key(parse_stack())

    register()
    return {r.typ: r for r in recording.resources}


@pytest.mark.parametrize("stack", ["QA", "Production"])
def test_the_key_can_only_send_as_the_staff_address(stack):
    """A leaked key can't send as anyone else or call another AWS API."""
    policy = json.loads(_resources(stack)["aws:iam/policy:Policy"].inputs["policy"])
    assert policy["Statement"] == [
        {
            "Effect": "Allow",
            "Action": "ses:SendRawEmail",
            "Resource": "arn:aws:ses:us-east-1:*:identity/odl-devops@mit.edu",
        }
    ]


def test_only_production_owns_the_shared_identity():
    """Every environment shares one account, so a second owner would conflict."""
    identity = "aws:ses/emailIdentity:EmailIdentity"
    assert identity in _resources("Production")
    assert identity not in _resources("QA")
