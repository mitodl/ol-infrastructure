"""Tests for the CMS celery workers' egress policy."""

import ipaddress
from typing import Any

import pulumi

from ol_infrastructure.applications.edxapp.k8s_network_policies import (
    cms_celery_egress_rules,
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


@pulumi.runtime.test
def test_workers_reach_backing_services_and_no_other_private_address() -> pulumi.Output:
    """MariaDB, Redis and Atlas answer on their own ports; the rest is refused."""
    rules = cms_celery_egress_rules(
        "mitxonline",
        database_vpc=pulumi.Output.from_input(CLUSTER_VPC),
        cache_vpc=pulumi.Output.from_input(EDXAPP_VPC),
    )
    blocks = [
        {
            "cidr": peer.ip_block.cidr,
            "except": peer.ip_block.except_,
            "ports": [port.port for port in rule.ports],
        }
        for rule in rules
        for peer in rule.to
        if peer.ip_block
    ]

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
