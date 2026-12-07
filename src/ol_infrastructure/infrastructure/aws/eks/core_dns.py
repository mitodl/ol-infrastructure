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


def create_core_dns_resources(
    cluster_name: str,
    stack_info: StackInfo,
    k8s_global_labels: dict[str, str],
    k8s_provider: kubernetes.Provider,
    cluster: eks.Cluster,
    node_groups: list[eks.NodeGroupV2],
):
    """
    Create resources for ensuring CoreDNS resiliency.

    Includes a PodDisruptionBudget and a DeploymentPatch to increase replicas,
    set an update strategy and add the ol.mit.edu labels to the pod template.
    """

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
