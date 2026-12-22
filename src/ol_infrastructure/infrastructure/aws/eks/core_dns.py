# ruff: noqa: PLR0913
"""Pulumi resources for CoreDNS in EKS."""

from __future__ import annotations

import pulumi_eks as eks
import pulumi_kubernetes as kubernetes
from pulumi import ResourceOptions

from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Component,
    Services,
    cluster_addon_labels,
)
from ol_infrastructure.lib.pulumi_helper import StackInfo

# The Corefile EKS installs, split by zone so that ``log`` covers only names
# outside the cluster. With one ``.`` block it would also record every Service
# lookup and every search-path miss (``example.com.<ns>.svc.cluster.local``,
# ``example.com.ec2.internal``), which are most of the queries.
#
# ``ready`` belongs only in the block that holds ``kubernetes``: each use of it
# resets the list of plugins to wait for, so a second one in the ``.`` block
# would report a pod ready before it can answer for Services. Each logged
# line carries the client's address: the pod's IP, or the node's for a pod on the
# host network.
QUERY_LOGGING_COREFILE = """\
cluster.local:53 in-addr.arpa:53 ip6.arpa:53 {
    errors
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
      pods insecure
      fallthrough in-addr.arpa ip6.arpa
    }
    prometheus :9153
    forward . /etc/resolv.conf
    cache 30
    loadbalance
}
ec2.internal:53 {
    errors
    prometheus :9153
    forward . /etc/resolv.conf
    cache 30
    loadbalance
}
.:53 {
    errors
    log
    health {
        lameduck 5s
      }
    prometheus :9153
    forward . /etc/resolv.conf
    cache 30
    loop
    reload
    loadbalance
}
"""


def create_core_dns_resources(
    cluster_name: str,
    stack_info: StackInfo,
    k8s_global_labels: dict[str, str],
    k8s_provider: kubernetes.Provider,
    cluster: eks.Cluster,
    node_groups: list[eks.NodeGroupV2],
    query_logging: bool = False,  # noqa: FBT001, FBT002
):
    """
    Create resources for ensuring CoreDNS resiliency.

    Includes a PodDisruptionBudget and a DeploymentPatch to increase replicas,
    set an update strategy and add the ol.mit.edu labels to the pod template.

    :param query_logging: log lookups of names outside the cluster to stdout,
        where the cluster's log collector picks them up.
    """
    if query_logging:
        # CoreDNS's reload plugin applies the change without a restart. Deleting
        # this patch would remove the Corefile, because the forced apply makes
        # Pulumi its only owner, so it is retained: to turn logging off, put the
        # stock Corefile back by hand after unsetting the option.
        kubernetes.core.v1.ConfigMapPatch(
            f"{cluster_name}-coredns-query-logging-patch",
            metadata=kubernetes.meta.v1.ObjectMetaPatchArgs(
                name="coredns",
                namespace="kube-system",
                annotations={"pulumi.com/patchForce": "true"},
            ),
            data={"Corefile": QUERY_LOGGING_COREFILE},
            opts=ResourceOptions(
                provider=k8s_provider,
                parent=cluster,
                depends_on=[*node_groups],
                retain_on_delete=True,
            ),
        )

    # PodDisruptionBudget to ensure at least one CoreDNS pod is always available
    # Generally more than one. This is crucial for cluster DNS reliability.
    kubernetes.policy.v1.PodDisruptionBudget(
        f"{cluster_name}-coredns-pdb",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="coredns",
            namespace="kube-system",
            labels=k8s_global_labels,
        ),
        spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
            max_unavailable=1,
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={
                    "eks.amazonaws.com/component": "coredns",
                    "k8s-app": "kube-dns",
                }
            ),
        ),
        opts=ResourceOptions(provider=k8s_provider, parent=cluster),
    )

    # Modifying the coredns plugin is a huge pain, so we just patch the existing
    # deployment object to increase replicas and set a rolling update strategy.
    kubernetes.apps.v1.DeploymentPatch(
        f"{cluster_name}-coredns-resiliency-patch",
        api_version="apps/v1",
        kind="Deployment",
        metadata={
            "name": "coredns",
            "namespace": "kube-system",
            "annotations": {"pulumi.com/patchForce": "true"},
        },
        spec=kubernetes.apps.v1.DeploymentSpecPatchArgs(
            replicas=3,  # Ensure at least 3 replicas for resiliency
            strategy=kubernetes.apps.v1.DeploymentStrategyPatchArgs(
                rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentPatchArgs(
                    max_unavailable=1,
                    max_surge="100%",  # Allow up to 6 instances during update
                ),
            ),
            # EKS installed coredns as a plain Deployment, not a managed addon,
            # so nothing reconciles these away; the selector stays k8s-app.
            template=kubernetes.core.v1.PodTemplateSpecPatchArgs(
                metadata=kubernetes.meta.v1.ObjectMetaPatchArgs(
                    labels=cluster_addon_labels(
                        base_labels=k8s_global_labels,
                        stack_info=stack_info,
                        service=Services.coredns,
                        component=Component.dns,
                        # Every pod in the cluster resolves through it.
                        alert_tier=AlertTier.page,
                    ),
                ),
            ),
        ),
        opts=ResourceOptions(
            provider=k8s_provider, parent=cluster, depends_on=[*node_groups]
        ),
    )
