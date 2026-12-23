"""Refuse known-bad addresses and exfiltration domains at the VPC edge.

Both are speed bumps for a repeat of the December 2026 compromise, not a
perimeter:

- The network ACL sees the peer address of a connection. A client that comes
  through Fastly arrives from a Fastly address and is not matched.
- The DNS firewall sees lookups that reach the VPC resolver, which is where
  CoreDNS forwards. A payload that connects to an IP address or uses another
  resolver (a public one, DNS over HTTPS) is not matched.
"""

from ipaddress import IPv4Network, IPv6Network, ip_network

from pulumi import Output, ResourceOptions
from pulumi_aws import ec2, route53

from ol_infrastructure.components.aws.olvpc import OLVPC

# Below the default network ACL's allow-all entries (100 for IPv4, 101 for
# IPv6), because the lowest matching rule number wins.
FIRST_DENY_RULE_NUMBER = 10
FIRST_ALLOW_RULE_NUMBER = 100

# The quota is 20 rules per direction, IPv4 and IPv6 together. The two allow-all
# and two default deny entries use four of them.
MAX_BLOCKED_NETWORKS = 16

# By IP version. Anything wider is more likely a mistake than an attacker.
SHORTEST_PREFIX = {4: 16, 6: 32}

type BlockedNetwork = IPv4Network | IPv6Network

# Resolver reserves priorities up to 100 and from 9900 for AWS Firewall Manager.
FIREWALL_ASSOCIATION_PRIORITY = 101


def parse_blocked_network(rule_number: int, cidr_block: str) -> BlockedNetwork:
    """Validate one blocked network without showing it in an error.

    :param rule_number: The network ACL rule number that denies it.
    :param cidr_block: An IPv4 or IPv6 network. A bare address means that one host.
    :returns: The parsed network.
    :rtype: BlockedNetwork
    :raises ValueError: If the rule number is out of range, or the entry is not a
        network or could cover our own traffic.
    """
    if not FIRST_DENY_RULE_NUMBER <= rule_number < FIRST_ALLOW_RULE_NUMBER:
        msg = f"Blocked network rule number {rule_number} is not between 10 and 99"
        raise ValueError(msg)
    try:
        network = ip_network(cidr_block)
    except ValueError:
        # The original message quotes the entry, which is encrypted in config.
        msg = f"The blocked network for rule {rule_number} is not a valid network"
        raise ValueError(msg) from None
    if not network.is_global or network.prefixlen < SHORTEST_PREFIX[network.version]:
        msg = f"The blocked network for rule {rule_number} is private or too wide"
        raise ValueError(msg)
    return network


def deny_addresses(vpc: OLVPC, blocked_networks: dict[str, str]) -> None:
    """Deny all traffic to and from the given networks in a VPC's default ACL.

    Every subnet of an OLVPC uses the default network ACL.

    :param vpc: The VPC to protect.
    :param blocked_networks: Networks by the ACL rule number that denies each one.
        The number is explicit so that removing an entry doesn't renumber others.
    :raises ValueError: If an entry is invalid, or there are more than the ACL's
        rule quota allows.
    """
    if len(blocked_networks) > MAX_BLOCKED_NETWORKS:
        msg = f"A network ACL has room for {MAX_BLOCKED_NETWORKS} blocked networks"
        raise ValueError(msg)
    for number, cidr_block in blocked_networks.items():
        rule_number = int(number)
        network = parse_blocked_network(rule_number, cidr_block)
        address_args = (
            {"cidr_block": Output.secret(str(network))}
            if network.version == 4  # noqa: PLR2004
            else {"ipv6_cidr_block": Output.secret(str(network))}
        )
        for egress in (False, True):
            direction = "egress" if egress else "ingress"
            # Numbered, not named by address, because preview logs show names.
            ec2.NetworkAclRule(
                f"{vpc.vpc_config.vpc_name}-deny-{direction}-{rule_number}",
                network_acl_id=vpc.olvpc.default_network_acl_id,
                egress=egress,
                protocol="-1",
                rule_action="deny",
                rule_number=rule_number,
                # AWS refuses a second rule with the same number.
                opts=ResourceOptions(delete_before_replace=True),
                **address_args,
            )


def dns_firewall_rule_group(
    name: str, domains: tuple[str, ...], tags: dict[str, str]
) -> route53.ResolverFirewallRuleGroup:
    """Create a DNS firewall rule group that answers NXDOMAIN for the domains.

    :param name: Name of the rule group and its domain list.
    :param domains: Registered domains. Their subdomains are blocked too.
    :param tags: Tags for the created resources.
    :returns: The rule group, to associate with VPCs.
    :rtype: route53.ResolverFirewallRuleGroup
    """
    domain_list = route53.ResolverFirewallDomainList(
        f"{name}-domain-list",
        name=name,
        # `*.example.com` does not match `example.com` itself.
        domains=[pattern for domain in domains for pattern in (domain, f"*.{domain}")],
        tags=tags,
    )
    rule_group = route53.ResolverFirewallRuleGroup(
        f"{name}-rule-group", name=name, tags=tags
    )
    route53.ResolverFirewallRule(
        f"{name}-block-rule",
        name=name,
        action="BLOCK",
        block_response="NXDOMAIN",
        firewall_domain_list_id=domain_list.id,
        firewall_rule_group_id=rule_group.id,
        priority=100,
    )
    return rule_group


def attach_dns_firewall(
    vpc: OLVPC, rule_groups: dict[str, route53.ResolverFirewallRuleGroup]
) -> None:
    """Filter a VPC's DNS lookups through the rule groups.

    :param vpc: The VPC to protect.
    :param rule_groups: Rule groups by a short name for the resource names.
    """
    vpc_name = vpc.vpc_config.vpc_name
    # The default fails closed: a DNS Firewall outage would stop every lookup in
    # the VPC.
    firewall_config = route53.ResolverFirewallConfig(
        f"{vpc_name}-dns-firewall-config",
        resource_id=vpc.olvpc.id,
        firewall_fail_open="ENABLED",
    )
    for priority, (group_name, rule_group) in enumerate(
        rule_groups.items(), FIREWALL_ASSOCIATION_PRIORITY
    ):
        route53.ResolverFirewallRuleGroupAssociation(
            f"{vpc_name}-dns-firewall-{group_name}",
            name=f"{vpc_name}-{group_name}",
            firewall_rule_group_id=rule_group.id,
            priority=priority,
            vpc_id=vpc.olvpc.id,
            tags=vpc.vpc_config.merged_tags(
                {"Name": f"{vpc_name}-dns-firewall-{group_name}"}
            ),
            opts=ResourceOptions(
                delete_before_replace=True, depends_on=[firewall_config]
            ),
        )
