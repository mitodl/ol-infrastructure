"""Tests for the edxapp pods' egress policy."""

import ipaddress
import re
from pathlib import Path
from typing import Any

import pulumi
import pulumi_kubernetes as kubernetes

from ol_infrastructure.applications.edxapp import k8s_network_policies
from ol_infrastructure.applications.edxapp.k8s_network_policies import (
    EDXAPP_COMPONENTS,
    edxapp_egress_rules,
    edxapp_pod_selector,
)

# Shaped like the network stack's exports: only a VPC that hosts a cluster has
# pod subnets.
CLUSTER_VPC = {"cidr": "10.12.0.0/16", "k8s_pod_subnet_cidrs": ["10.12.128.0/21"]}
EDXAPP_VPC = {"cidr": "10.21.0.0/16"}


def _allowed_ports(blocks: list[dict[str, Any]], address: str) -> set[int]:
    """Ports the ipBlock rules admit on an address."""
    ip = ipaddress.ip_address(address)
    return {
        port
        for block in blocks
        if ip in ipaddress.ip_network(block["cidr"])
        and not any(ip in ipaddress.ip_network(cidr) for cidr in block["except"] or [])
        for port in block["ports"]
    }


def _ip_blocks(
    rules: list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs],
) -> list[dict[str, Any]]:
    """Collect the rules' address ranges as plain data Pulumi can resolve."""
    return [
        {
            "cidr": peer.ip_block.cidr,
            "except": peer.ip_block.except_,
            "ports": [port.port for port in rule.ports],
        }
        for rule in rules
        for peer in rule.to
        if peer.ip_block
    ]


@pulumi.runtime.test
def test_pods_reach_backing_services_and_no_other_private_address() -> pulumi.Output:
    """MariaDB, Redis and Atlas answer on their own ports; the rest is refused."""
    rules = edxapp_egress_rules(
        "mitxonline",
        database_vpc=pulumi.Output.from_input(CLUSTER_VPC),
        cache_vpc=pulumi.Output.from_input(EDXAPP_VPC),
    )
    blocks = _ip_blocks(rules)

    def check(resolved: list[dict[str, Any]]) -> None:
        assert _allowed_ports(resolved, "10.12.0.173") == {3306}
        assert _allowed_ports(resolved, "10.21.2.76") == {6379}
        assert _allowed_ports(resolved, "192.168.253.167") == {27017}
        assert _allowed_ports(resolved, "1.1.1.1") == {22, 80, 443, 587, 27017}
        for refused in (
            "10.12.129.5",  # another pod in the cluster
            "10.2.1.5",  # the data VPC
            "10.110.82.1",  # the Kubernetes API
            "169.254.169.254",  # the EC2 metadata service
        ):
            assert _allowed_ports(resolved, refused) == set()

    return pulumi.Output.all(*blocks).apply(check)


@pulumi.runtime.test
def test_mariadb_and_redis_can_share_the_edxapp_vpc() -> pulumi.Output:
    """Without move_db both live in the edxapp VPC, which has no pod subnets."""
    vpc = pulumi.Output.from_input(EDXAPP_VPC)
    rules = edxapp_egress_rules("xpro", database_vpc=vpc, cache_vpc=vpc)

    def check(resolved: list[dict[str, Any]]) -> None:
        assert _allowed_ports(resolved, "10.21.2.76") == {3306, 6379}
        assert _allowed_ports(resolved, "10.12.0.173") == set()

    return pulumi.Output.all(*_ip_blocks(rules)).apply(check)


def test_pods_reach_the_in_cluster_services_by_pod_label() -> None:
    """The labels are the ones each service's pods carry in the cluster."""
    vpc = pulumi.Output.from_input(EDXAPP_VPC)
    rules = edxapp_egress_rules("mitxonline", database_vpc=vpc, cache_vpc=vpc)
    services = [
        (peer.pod_selector.match_labels, [port.port for port in rule.ports])
        for rule in rules
        for peer in rule.to
        if peer.pod_selector
    ]

    for labels, port in (
        ({"ol.mit.edu/service": "codejail"}, 8000),
        ({"app.kubernetes.io/name": "meilisearch"}, 7700),
        ({"app": "mitxonline-ts-sts"}, 8108),
        ({"app.kubernetes.io/name": "alloy-receiver"}, 4318),
    ):
        assert (labels, [port]) in services


def test_every_component_edxapp_sets_is_limited() -> None:
    """A new worker's component label has to be added to the policy's list."""
    source = Path(k8s_network_policies.__file__).with_name("k8s_resources.py")
    components = set(
        re.findall(r'"ol\.mit\.edu/component": "([^"]+)"', source.read_text())
    )

    assert "edxapp-lms-celery" in components
    assert components <= set(EDXAPP_COMPONENTS)


def test_selector_takes_edxapp_pods_and_leaves_their_neighbours() -> None:
    """The labels are the ones pods carry in the edxapp namespaces."""
    selector = edxapp_pod_selector()

    def selected(service: str, component: str | None) -> bool:
        labels = {"ol.mit.edu/service": service, "ol.mit.edu/component": component}
        return all(
            labels[key] == value for key, value in selector.match_labels.items()
        ) and all(
            labels[expression.key] in expression.values
            for expression in selector.match_expressions
        )

    for component in ("webapp", "deploy-job", "scheduled-job", "edxapp-lms-celery"):
        assert selected("openedx", component)
    assert not selected("edx-notes", "webapp")
    assert not selected("codejail", "api")
    assert not selected("openedx", None)  # the Meilisearch key job
