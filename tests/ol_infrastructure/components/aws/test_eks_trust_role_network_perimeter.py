"""Every OLEKSTrustRole gets its cluster's network perimeter policy."""

import asyncio
import json
from typing import Any

import pulumi
import pytest

from ol_infrastructure.components.aws.eks import OLEKSTrustRole, OLEKSTrustRoleConfig

GET_POLICY = "aws:iam/getPolicy:getPolicy"
ACCOUNT_ID = "123456789012"

# Python 3.14+ compatibility
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


class PolicyLookupMocks(pulumi.runtime.Mocks):
    """Echo inputs back as outputs and remember every policy lookup."""

    def __init__(self):
        self.policy_lookups: list[str] = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        outputs = {**args.inputs, "arn": f"arn:{args.name}"}
        # The provider takes a policy dict but returns the document as a string.
        if isinstance(outputs.get("assumeRolePolicy"), dict):
            outputs["assumeRolePolicy"] = json.dumps(outputs["assumeRolePolicy"])
        return f"{args.name}_id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        if args.token == GET_POLICY:
            self.policy_lookups.append(args.args["arn"])
            return {"arn": args.args["arn"]}, []
        return {}, []


@pytest.fixture
def mocks():
    recorder = PolicyLookupMocks()
    pulumi.runtime.set_mocks(recorder)
    return recorder


def _attached_policy_arn(name: str, **overrides) -> pulumi.Output[str]:
    config: dict[str, Any] = {
        "account_id": ACCOUNT_ID,
        "cluster_name": "data-qa",
        "cluster_identities": pulumi.Output.from_input(
            [{"oidcs": [{"issuer": "https://oidc.eks.us-east-1.amazonaws.com/id/X"}]}]
        ),
        "description": "test role",
        "policy_operator": "StringEquals",
        "role_name": name,
        "service_account_name": "app",
        "service_account_namespace": "app",
        "tags": {"OU": "operations", "Environment": "data-qa"},
        **overrides,
    }
    role = OLEKSTrustRole(name, role_config=OLEKSTrustRoleConfig(**config))
    return role.network_perimeter_attachment.apply(
        lambda attachment: attachment.policy_arn
    )


@pulumi.runtime.test
def test_attaches_the_policy_found_at_the_clusters_perimeter_arn(mocks):
    expected = (
        f"arn:aws:iam::{ACCOUNT_ID}:policy/ol-infrastructure/eks/data-qa/"
        "data-qa-network-perimeter"
    )

    def check(policy_arn):
        assert mocks.policy_lookups == [expected]
        assert policy_arn == expected

    return _attached_policy_arn("derived").apply(check)


@pulumi.runtime.test
def test_explicit_arn_skips_the_lookup(mocks):
    explicit = "arn:aws:iam::123456789012:policy/explicit"

    def check(policy_arn):
        assert mocks.policy_lookups == []
        assert policy_arn == explicit

    return _attached_policy_arn(
        "explicit", network_perimeter_policy_arn=pulumi.Output.from_input(explicit)
    ).apply(check)


@pulumi.runtime.test
def test_own_document_creates_and_attaches_a_role_policy(mocks):
    document = '{"Version": "2012-10-17", "Statement": []}'

    def check(policy_arn):
        assert mocks.policy_lookups == []
        assert policy_arn == (
            "arn:data-qa-presigner-trust-role-network-perimeter-policy"
        )

    return _attached_policy_arn(
        "presigner",
        network_perimeter_policy_document=pulumi.Output.from_input(document),
    ).apply(check)


def test_arn_and_document_are_exclusive():
    with pytest.raises(ValueError, match="not both"):
        _attached_policy_arn(
            "both",
            network_perimeter_policy_arn=pulumi.Output.from_input("arn:x"),
            network_perimeter_policy_document=pulumi.Output.from_input("{}"),
        )
