"""Tests for the VPC edge blocks: network ACL denies and the DNS firewall."""

import asyncio
import traceback
from types import SimpleNamespace
from typing import Any

import pulumi
import pytest

from ol_infrastructure.infrastructure.aws.network import edge_blocks
from tests.ol_infrastructure.recording_mocks import RecordingMocks

# Python 3.14+ compatibility: set_mocks() needs an event loop.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

ACL_RULE = "aws:ec2/networkAclRule:NetworkAclRule"
DOMAIN_LIST = "aws:route53/resolverFirewallDomainList:ResolverFirewallDomainList"
FIREWALL_CONFIG = "aws:route53/resolverFirewallConfig:ResolverFirewallConfig"
FIREWALL_RULE = "aws:route53/resolverFirewallRule:ResolverFirewallRule"
ASSOCIATION = (
    "aws:route53/resolverFirewallRuleGroupAssociation:"
    "ResolverFirewallRuleGroupAssociation"
)


def fake_vpc() -> Any:
    """Return the attributes of an OLVPC that edge_blocks reads."""
    return SimpleNamespace(
        olvpc=SimpleNamespace(id="vpc-1", default_network_acl_id="acl-1"),
        vpc_config=SimpleNamespace(vpc_name="data-qa", merged_tags=lambda tags: tags),
    )


@pytest.fixture
def mocks() -> RecordingMocks:
    """Record the resources a test registers."""
    recording_mocks = RecordingMocks()
    pulumi.runtime.set_mocks(recording_mocks)
    return recording_mocks


def test_addresses_are_denied_both_ways_ahead_of_the_allow_rules(
    mocks: RecordingMocks,
) -> None:
    """Each network gets an ingress and an egress deny numbered below 100."""

    @pulumi.runtime.test
    def register() -> None:
        edge_blocks.deny_addresses(
            fake_vpc(), {"10": "8.8.8.8", "14": "2001:4860:4860::8888"}
        )

    register()
    rules = mocks.of_type(ACL_RULE)
    # A secret input arrives as a dict holding the value under "value".
    assert {
        (
            r["ruleNumber"],
            r["egress"],
            r.get("cidrBlock", {}).get("value"),
            r.get("ipv6CidrBlock", {}).get("value"),
        )
        for r in rules
    } == {
        (10, False, "8.8.8.8/32", None),
        (10, True, "8.8.8.8/32", None),
        (14, False, None, "2001:4860:4860::8888/128"),
        (14, True, None, "2001:4860:4860::8888/128"),
    }
    assert {(r["ruleAction"], r["protocol"]) for r in rules} == {("deny", "-1")}


def test_resource_names_do_not_show_the_address(mocks: RecordingMocks) -> None:
    """The address list is encrypted in config, so names must not reveal it."""

    @pulumi.runtime.test
    def register() -> None:
        edge_blocks.deny_addresses(fake_vpc(), {"10": "8.8.8.8"})

    register()
    assert not [r.name for r in mocks.resources if "8.8" in r.name]


def test_more_networks_than_the_acl_quota_are_refused() -> None:
    """AWS would refuse the extra rule partway through the apply."""
    networks = {str(number): "8.8.8.8" for number in range(10, 27)}
    with pytest.raises(ValueError, match="room for 16"):
        edge_blocks.deny_addresses(fake_vpc(), networks)


@pytest.mark.parametrize(
    ("number", "network"),
    [
        ("100", "8.8.8.8"),
        ("9", "8.8.8.8"),
        ("10", "8.8.8.8.8"),
        ("10", "8.8.8.8/24"),
        ("10", "10.0.0.0/16"),
        ("10", "0.0.0.0/0"),
        ("10", "::/0"),
    ],
)
def test_unsafe_entries_are_refused_without_showing_them(
    number: str, network: str
) -> None:
    """A bad entry stops the run, and its address stays out of the pipeline log."""
    with pytest.raises(ValueError, match=number) as error:
        edge_blocks.deny_addresses(fake_vpc(), {number: network})
    assert network not in "".join(traceback.format_exception(error.value))


def test_dns_firewall_blocks_a_domain_and_its_subdomains(
    mocks: RecordingMocks,
) -> None:
    """The firewall answers NXDOMAIN, and fails open if the service is down."""

    @pulumi.runtime.test
    def register() -> None:
        group = edge_blocks.dns_firewall_rule_group("paste-qa", ("example.com",), {})
        edge_blocks.attach_dns_firewall(fake_vpc(), {"paste": group, "more": group})

    register()
    assert mocks.of_type(DOMAIN_LIST)[0]["domains"] == ["example.com", "*.example.com"]
    rule = mocks.of_type(FIREWALL_RULE)[0]
    assert (rule["action"], rule["blockResponse"]) == ("BLOCK", "NXDOMAIN")
    assert mocks.of_type(FIREWALL_CONFIG)[0]["firewallFailOpen"] == "ENABLED"
    priorities = [a["priority"] for a in mocks.of_type(ASSOCIATION)]
    assert sorted(priorities) == [101, 102]
