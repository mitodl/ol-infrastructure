"""Egress rules for NetworkPolicies on pods that fetch URLs or run code we don't write.

A NetworkPolicy matches addresses, not hostnames, so these rules cannot name the
sites a pod may call. What they can do is separate the internet from everything
private: a pod with ``public_https_rule`` reaches any public host on 443 and
nothing inside our VPCs, the cluster or the node's metadata service unless
another rule admits it.

Two things about the VPC CNI's policy agent, both seen on data-ci with agent
v1.6.1. It keys a node's rules on the namespace and the pod name less its last
``-`` segment, so pods on one node that share that prefix get each other's
rules: don't give ``job-a`` and ``job-b`` different policies. And in the
``standard`` enforcing mode our clusters use, a new pod is unrestricted until
the agent attaches its policy, which took up to 0.9 seconds.
"""

import ipaddress
from collections.abc import Sequence

import pulumi
import pulumi_kubernetes as kubernetes

from bridge.lib.magic_numbers import (
    DEFAULT_HTTPS_PORT,
    DEFAULT_MYSQL_PORT,
    DEFAULT_POSTGRES_PORT,
)

DNS_PORT = 53
# Private and carrier-grade NAT space, plus link-local, which holds the EC2
# metadata service (169.254.169.254) and the EKS pod identity agent.
NON_PUBLIC_CIDRS = [
    "10.0.0.0/8",
    "100.64.0.0/10",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
]


def _tcp_ports(
    ports: Sequence[int],
) -> list[kubernetes.networking.v1.NetworkPolicyPortArgs]:
    return [
        kubernetes.networking.v1.NetworkPolicyPortArgs(port=port, protocol="TCP")
        for port in ports
    ]


def dns_rule() -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit lookups against the cluster's CoreDNS pods.

    :returns: An egress rule for port 53 on CoreDNS, over UDP and TCP.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return kubernetes.networking.v1.NetworkPolicyEgressRuleArgs(
        to=[
            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels={"kubernetes.io/metadata.name": "kube-system"}
                ),
                pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels={"k8s-app": "kube-dns"}
                ),
            )
        ],
        ports=[
            kubernetes.networking.v1.NetworkPolicyPortArgs(
                port=DNS_PORT, protocol=protocol
            )
            for protocol in ("UDP", "TCP")
        ],
    )


def public_tcp_rule(
    ports: Sequence[int],
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit TCP ports on public addresses and on no private one.

    AWS APIs and our own services behind a public load balancer resolve to
    public addresses, so they stay reachable.

    :param ports: TCP ports to admit.
    :returns: An egress rule for ``ports`` outside ``NON_PUBLIC_CIDRS``.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return kubernetes.networking.v1.NetworkPolicyEgressRuleArgs(
        to=[
            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                ip_block=kubernetes.networking.v1.IPBlockArgs(
                    cidr="0.0.0.0/0", except_=NON_PUBLIC_CIDRS
                )
            )
        ],
        ports=_tcp_ports(ports),
    )


def public_https_rule() -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit HTTPS to public addresses and to no private one.

    :returns: An egress rule for port 443 outside ``NON_PUBLIC_CIDRS``.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return public_tcp_rule([DEFAULT_HTTPS_PORT])


def kubernetes_api_rule(
    service_subnet_cidr: pulumi.Input[str],
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit the Kubernetes API through its in-cluster Service.

    The VPC CNI policy agent matches a packet before kube-proxy rewrites its
    destination, so the rule names the Service address, which Kubernetes fixes
    as the first in the service range. No pod selector matches the API server.

    :param service_subnet_cidr: The cluster's Service address range.
    :returns: An egress rule for port 443 on the ``kubernetes`` Service.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return kubernetes.networking.v1.NetworkPolicyEgressRuleArgs(
        to=[
            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                ip_block=kubernetes.networking.v1.IPBlockArgs(
                    cidr=pulumi.Output.from_input(service_subnet_cidr).apply(
                        lambda cidr: f"{ipaddress.ip_network(cidr)[1]}/32"
                    )
                )
            )
        ],
        ports=_tcp_ports([DEFAULT_HTTPS_PORT]),
    )


def vpc_rule(
    cidr: pulumi.Input[str],
    ports: Sequence[int],
    *,
    except_cidrs: pulumi.Input[Sequence[pulumi.Input[str]]] | None = None,
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit TCP ports on a VPC's addresses, e.g. for its RDS instances.

    :param cidr: The VPC's address range.
    :param ports: TCP ports to admit.
    :param except_cidrs: Ranges inside ``cidr`` to leave out. Pass the pod
        subnets of a VPC that hosts a cluster, or the rule also admits every
        pod there on these ports.
    :returns: The egress rule.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return kubernetes.networking.v1.NetworkPolicyEgressRuleArgs(
        to=[
            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                ip_block=kubernetes.networking.v1.IPBlockArgs(
                    cidr=cidr, except_=except_cidrs
                )
            )
        ],
        ports=_tcp_ports(ports),
    )


def application_database_rules(
    network_stack: pulumi.StackReference,
) -> list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs]:
    """Admit the application databases that data-platform pods extract from.

    These are the applications' Postgres and edxapp's MariaDB. RDS addresses
    change, so the rules admit the port on each VPC less its pods, and the
    databases' own security groups decide which of them answer. The network
    stack exports no pod subnets for a VPC that hosts no cluster.

    :param network_stack: The environment's network stack.
    :returns: One egress rule per VPC holding application databases.
    :rtype: list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs]
    """
    rules = []
    for vpc_name, ports in (
        ("applications_vpc", [DEFAULT_MYSQL_PORT, DEFAULT_POSTGRES_PORT]),
        ("residential_mitx_vpc", [DEFAULT_MYSQL_PORT]),
        ("mitxonline_vpc", [DEFAULT_MYSQL_PORT]),
    ):
        vpc = network_stack.require_output(vpc_name)
        rules.append(
            vpc_rule(
                vpc["cidr"],
                ports,
                except_cidrs=vpc.apply(
                    lambda exports: exports.get("k8s_pod_subnet_cidrs", [])
                ),
            )
        )
    return rules


def pods_rule(
    pod_labels: dict[str, str],
    ports: Sequence[int],
    *,
    namespace: str | None = None,
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    """Admit TCP ports on pods, and on the ClusterIP Services in front of them.

    :param pod_labels: Labels the destination pods carry.
    :param ports: TCP ports to admit, as the pods number them.
    :param namespace: The pods' namespace; the policy's own when omitted.
    :returns: The egress rule.
    :rtype: kubernetes.networking.v1.NetworkPolicyEgressRuleArgs
    """
    return kubernetes.networking.v1.NetworkPolicyEgressRuleArgs(
        to=[
            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                namespace_selector=(
                    kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels={"kubernetes.io/metadata.name": namespace}
                    )
                    if namespace
                    else None
                ),
                pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=pod_labels
                ),
            )
        ],
        ports=_tcp_ports(ports),
    )


def egress_policy(
    resource_name: str,
    metadata: kubernetes.meta.v1.ObjectMetaArgs,
    pod_selector: kubernetes.meta.v1.LabelSelectorArgs,
    rules: Sequence[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs],
) -> kubernetes.networking.v1.NetworkPolicy:
    """Declare an egress-only NetworkPolicy.

    Policies add up: a pod may use the rules of every policy that selects it.

    :param resource_name: Pulumi resource name.
    :param metadata: The policy's name, labels and the namespace it limits.
    :param pod_selector: Which pods it limits; an empty selector is all of them.
    :param rules: The traffic to admit. Everything else is refused.
    :returns: The policy.
    :rtype: kubernetes.networking.v1.NetworkPolicy
    """
    return kubernetes.networking.v1.NetworkPolicy(
        resource_name,
        metadata=metadata,
        spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
            pod_selector=pod_selector,
            policy_types=["Egress"],
            egress=rules,
        ),
    )


def label_in(key: str, values: Sequence[str]) -> kubernetes.meta.v1.LabelSelectorArgs:
    """Select pods whose label has one of several values.

    :param key: The label's key.
    :param values: The values to accept.
    :returns: The selector.
    :rtype: kubernetes.meta.v1.LabelSelectorArgs
    """
    return kubernetes.meta.v1.LabelSelectorArgs(
        match_expressions=[
            kubernetes.meta.v1.LabelSelectorRequirementArgs(
                key=key, operator="In", values=values
            )
        ]
    )
