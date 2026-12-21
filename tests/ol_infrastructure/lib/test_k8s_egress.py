"""Tests for the NetworkPolicy egress rule builders."""

import ipaddress

import pulumi
import pulumi_kubernetes as kubernetes

from ol_infrastructure.lib import k8s_egress


def _allows(ip_block: kubernetes.networking.v1.IPBlockArgs, address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip in ipaddress.ip_network(ip_block.cidr) and not any(
        ip in ipaddress.ip_network(cidr) for cidr in ip_block.except_ or []
    )


def test_public_https_rule_admits_public_addresses_only() -> None:
    """Private, link-local and carrier-grade NAT addresses stay out of reach."""
    rule = k8s_egress.public_https_rule()
    block = rule.to[0].ip_block
    assert _allows(block, "1.1.1.1")
    for private in (
        "10.2.128.9",
        "10.110.82.1",
        "172.23.127.74",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.170.23",
        "100.64.0.1",
    ):
        assert not _allows(block, private)
    assert [(port.port, port.protocol) for port in rule.ports] == [(443, "TCP")]


def test_dns_rule_names_coredns_over_both_protocols() -> None:
    """Lookups fall back to TCP, so both protocols are admitted."""
    rule = k8s_egress.dns_rule()
    assert rule.to[0].pod_selector.match_labels == {"k8s-app": "kube-dns"}
    assert rule.to[0].namespace_selector.match_labels == {
        "kubernetes.io/metadata.name": "kube-system"
    }
    assert {port.protocol for port in rule.ports} == {"UDP", "TCP"}


@pulumi.runtime.test
def test_kubernetes_api_rule_names_the_first_service_address() -> None:
    """Kubernetes gives the ``kubernetes`` Service the first address."""
    rule = k8s_egress.kubernetes_api_rule(pulumi.Output.from_input("10.110.82.0/23"))

    def check(cidr: str) -> None:
        assert cidr == "10.110.82.1/32"

    return rule.to[0].ip_block.cidr.apply(check)


def test_vpc_rule_leaves_out_the_excepted_ranges() -> None:
    """A VPC rule doesn't admit the pods that share the VPC."""
    block = (
        k8s_egress.vpc_rule("10.12.0.0/16", [5432], except_cidrs=["10.12.128.0/21"])
        .to[0]
        .ip_block
    )
    assert _allows(block, "10.12.1.5")
    assert not _allows(block, "10.12.129.5")


def test_pods_rule_without_a_namespace_stays_in_the_policys_own() -> None:
    """Omitting the namespace doesn't widen the rule to every namespace."""
    # A peer with a pod selector and no namespace selector means "this
    # namespace"; an empty namespace selector would mean every namespace.
    assert k8s_egress.pods_rule({"a": "b"}, [1]).to[0].namespace_selector is None
    assert k8s_egress.pods_rule({"a": "b"}, [1], namespace="x").to[
        0
    ].namespace_selector.match_labels == {"kubernetes.io/metadata.name": "x"}


def test_public_tcp_rule_admits_only_the_named_ports() -> None:
    """The ports passed in are the ports admitted."""
    rule = k8s_egress.public_tcp_rule([80, 6333])
    assert [port.port for port in rule.ports] == [80, 6333]
    assert not _allows(rule.to[0].ip_block, "10.2.128.9")


class _NetworkStack:
    """Stand-in for the network stack's outputs."""

    def require_output(self, name: str) -> pulumi.Output[dict[str, object]]:
        return pulumi.Output.from_input(
            {
                "applications_vpc": {
                    "cidr": "10.12.0.0/16",
                    "k8s_pod_subnet_cidrs": ["10.12.128.0/21"],
                },
                "residential_mitx_vpc": {
                    "cidr": "10.5.0.0/16",
                    "k8s_pod_subnet_cidrs": ["10.5.128.0/21"],
                },
                "mitxonline_vpc": {"cidr": "10.21.0.0/16"},
            }[name]
        )


@pulumi.runtime.test
def test_application_database_rules_leave_out_pods() -> pulumi.Output[None]:
    """Databases are admitted, pods are not, and a VPC without pods works."""
    rules = k8s_egress.application_database_rules(_NetworkStack())
    blocks = pulumi.Output.all(
        *(
            pulumi.Output.all(rule.to[0].ip_block.cidr, rule.to[0].ip_block.except_)
            for rule in rules
        )
    )

    def check(resolved: list[list[object]]) -> None:
        assert resolved == [
            ["10.12.0.0/16", ["10.12.128.0/21"]],
            ["10.5.0.0/16", ["10.5.128.0/21"]],
            ["10.21.0.0/16", []],
        ]

    assert [[port.port for port in rule.ports] for rule in rules] == [
        [3306, 5432],
        [3306],
        [3306],
    ]
    return blocks.apply(check)
