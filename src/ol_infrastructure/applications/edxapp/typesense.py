"""Typesense custom resource definition"""

from pathlib import Path

import pulumi_kubernetes as kubernetes
from pulumi import Config, ResourceOptions

from bridge.lib.versions import TYPESENSE_VERSION
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.lib.pulumi_helper import StackInfo


def create_typesense_resources(
    stack_info: StackInfo,
    namespace: str,
    k8s_global_labels: dict[str, str],
    priority_class: kubernetes.scheduling.v1.PriorityClass,
) -> kubernetes.apiextensions.CustomResource | None:
    """Create Typesense resources in Kubernetes.
    Args:
        stack_info (StackInfo): Information about the current stack,
        used for naming and labeling resources.
        namespace (str): The Kubernetes namespace where the Typesense
        resources should be created.
        k8s_global_labels (dict[str, str]): A dictionary of global
        labels to apply to all created Kubernetes resources.
        priority_class (kubernetes.scheduling.v1.PriorityClass): The class
        that lets the pinned Typesense pods preempt unpinned pods on the core
        nodegroup.
    Returns:
        kubernetes.apiextensions.v1.CustomResource: The created Typesense Custom
        Resource, or None if creation failed / was not called for.
    """

    typesense_config = Config("typesense")
    if not typesense_config.get_bool("deploy"):
        return None

    secrets = read_yaml_secrets(
        Path(f"edxapp/{stack_info.env_prefix}.{stack_info.env_suffix}.yaml")
    )

    typesense_bootstrap_key_name = "typesense-bootstrap-key"
    typesense_bootstrap_key = kubernetes.core.v1.Secret(
        f"ol-{stack_info.env_prefix}-edxapp-typesense-bootstrap-key-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=typesense_bootstrap_key_name,
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        string_data={
            "typesense-api-key": secrets["typesense_bootstrap_key"],
        },
        opts=ResourceOptions(),
    )

    return kubernetes.apiextensions.CustomResource(
        f"ol-{stack_info.env_prefix}-edxapp-typesense-crd-{stack_info.env_suffix}",
        api_version="ts.opentelekomcloud.com/v1alpha1",
        kind="TypesenseCluster",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{stack_info.env_prefix}-ts",
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec={
            "image": typesense_config.get("image")
            or f"typesense/typesense:{TYPESENSE_VERSION}",
            "replicas": typesense_config.get_int("replicas") or 3,
            "resources": {
                "requests": {
                    "cpu": typesense_config.get("cpu_request") or "100m",
                    "memory": typesense_config.get("memory_request") or "512Mi",
                },
                "limits": {
                    "memory": typesense_config.get("memory_limit") or "512Mi",
                },
            },
            # Changing storage_size is NOT an in-place resize, and leaving the
            # CR and the live StatefulSet disagreeing is actively harmful. The
            # operator's shouldUpdateStatefulSet never compares
            # volumeClaimTemplates, so a new size is ignored until the
            # StatefulSet is recreated -- but updateStatefulSet does
            # `sts.Spec = desired.Spec` then a MergeFrom patch, so the moment
            # any *other* drift triggers an update, the patch carries a
            # volumeClaimTemplates change, which the API server forbids on a
            # StatefulSet. That rejects the whole patch and wedges every
            # subsequent reconcile until the two sizes agree again.
            # Pair any change here with the recreate: delete the StatefulSet,
            # delete its PVCs, let the operator rebuild at the new size.
            # Verified against typesense-operator 0.4.1 (2026-09-15 MAS).
            "storage": {
                "size": typesense_config.get("storage_size") or "100Gi",
                "storageClassName": typesense_config.get("storage_class_name")
                or "ebs-gp3-sc",
            },
            "adminApiKey": {
                "name": typesense_bootstrap_key_name,
            },
            # Pin to the static on-demand core nodegroup instead of the
            # Karpenter spot fleet: typesense's PVCs are zone-locked once
            # bound, and spot rebalance-recommendation waves were cordoning
            # the node a replica's PVC was pinned to faster than the pod
            # could reach Ready, keeping the StatefulSet permanently
            # unstable (2026-07-27 TMM).
            "nodeSelector": {
                "ol.mit.edu/core_node": "true",
            },
            "priorityClassName": priority_class.metadata.name,
            "topologySpreadConstraints": [
                {
                    "maxSkew": 1,
                    "topologyKey": "topology.kubernetes.io/zone",
                    "whenUnsatisfiable": "ScheduleAnyway",
                    "labelSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/name": "typesense",
                            "app.kubernetes.io/instance": f"{stack_info.env_prefix}-ts",
                        },
                    },
                },
            ],
        },
        opts=ResourceOptions(depends_on=[typesense_bootstrap_key]),
    )
