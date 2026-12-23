"""Configure shared EKS substructure resources for an environment stack."""

import os
from pathlib import Path

import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import Config, ResourceOptions

from bridge.lib.versions import (
    GRAFANA_K8S_MONITORING_CHART_VERSION,
    NVIDIA_DCGM_EXPORTER_CHART_VERSION,
    NVIDIA_K8S_DEVICE_PLUGIN_CHART_VERSION,
    VANTAGE_K8S_AGENT_CHART_VERSION,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    AWSBase,
    Component,
    Services,
    cluster_addon_labels,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.vault import setup_vault_provider
from ol_infrastructure.substructure.aws.eks.clickhouse_operator import (
    setup_clickhouse_operator,
)
from ol_infrastructure.substructure.aws.eks.grafana import setup_grafana
from ol_infrastructure.substructure.aws.eks.karpenter import (
    KarpenterSettings,
    StarRocksCnNodePoolConfig,
    setup_karpenter,
)
from ol_infrastructure.substructure.aws.eks.keda import setup_keda
from ol_infrastructure.substructure.aws.eks.marimo_operator import (
    setup_marimo_operator,
)
from ol_infrastructure.substructure.aws.eks.nvidia import setup_nvidia
from ol_infrastructure.substructure.aws.eks.nvme_setup import setup_nvme_local_storage
from ol_infrastructure.substructure.aws.eks.starrocks import setup_starrocks
from ol_infrastructure.substructure.aws.eks.typesense_operator import (
    setup_typesense_operator,
)

env_config = Config("environment")

aws_account = aws.get_caller_identity()

VERSIONS = {
    "VANTAGE_K8S_AGENT_VERSION": os.environ.get(
        "VANTAGE_K8S_AGENT_CHART_VERSION", VANTAGE_K8S_AGENT_CHART_VERSION
    ),
    "GRAFANA_K8S_MONITORING_VERSION": os.environ.get(
        "GRAFANA_K8S_MONITORING_CHART_VERSION", GRAFANA_K8S_MONITORING_CHART_VERSION
    ),
    "NVIDIA_DCGM_EXPORTER_VERSION": os.environ.get(
        "NVIDIA_DCGM_EXPORTER_VERSION", NVIDIA_DCGM_EXPORTER_CHART_VERSION
    ),
    "NVIDIA_K8S_DEVICE_PLUGIN_VERSION": os.environ.get(
        "NVIDIA_K8S_DEVICE_PLUGIN_VERSION", NVIDIA_K8S_DEVICE_PLUGIN_CHART_VERSION
    ),
}

stack_info = parse_stack()

cluster_stack = make_stack_reference(
    projects.EKS, f"{stack_info.env_prefix}.{stack_info.name}"
)
kms_stack = make_stack_reference(projects.KMS, stack_info.name)
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)

target_vpc = network_stack.require_output(env_config.require("target_vpc"))

cluster_name = f"{stack_info.env_prefix}-{stack_info.env_suffix}"

aws_config = AWSBase(
    tags={
        "OU": env_config.get("business_unit") or "operations",
        "Environment": cluster_name,
        "Owner": "platform-engineering",
    },
)

k8s_global_labels = {
    "pulumi_managed": "true",
    # Preserve the existing labels to avoid disruptions due to delete/create (2026-05-04
    # TMM)
    "pulumi_stack": f"substructure.aws.eks.{stack_info.env_prefix}.{stack_info.name}",
    "ol.mit.edu/stack": f"substructure.aws.eks.{stack_info.env_prefix}.{stack_info.name}",  # noqa: E501
}

setup_vault_provider(stack_info)
k8s_provider = kubernetes.Provider(
    "k8s-provider",
    kubeconfig=cluster_stack.require_output("kube_config"),
)

############################################################
# Secondary resources for cert-manager
############################################################

# ClusterIssuer resources to provide a shared, preconfigured method
# for requesting certificates from letsencrypt
cert_manager_clusterissuer_resources = kubernetes.yaml.v2.ConfigGroup(
    f"{cluster_name}-cert-manager-clusterissuer-resources",
    skip_await=True,
    objs=[
        {
            "apiVersion": "cert-manager.io/v1",
            "kind": "ClusterIssuer",
            "metadata": {
                "name": "letsencrypt-staging",
                "labels": k8s_global_labels,
            },
            "spec": {
                "acme": {
                    "email": "odl-devops@mit.edu",
                    "server": "https://acme-staging-v02.api.letsencrypt.org/directory",
                    "disableAccountKeyGeneration": False,
                    "privateKeySecretRef": {
                        "name": "letsencrypt-staging-private-key",
                    },
                    "solvers": [
                        {
                            "selector": {
                                "dnsZones": cluster_stack.require_output(
                                    "allowed_dns_zones"
                                ),
                            },
                            "dns01": {
                                "route53": {},
                            },
                        },
                    ],
                },
            },
        },
        {
            "apiVersion": "cert-manager.io/v1",
            "kind": "ClusterIssuer",
            "metadata": {
                "name": "letsencrypt-production",
                "labels": k8s_global_labels,
            },
            "spec": {
                "acme": {
                    "email": "odl-devops@mit.edu",
                    "server": "https://acme-v02.api.letsencrypt.org/directory",
                    "disableAccountKeyGeneration": False,
                    "privateKeySecretRef": {
                        "name": "letsencrypt-production-private-key",
                    },
                    "solvers": [
                        {
                            "selector": {
                                "dnsZones": cluster_stack.require_output(
                                    "allowed_dns_zones"
                                ),
                            },
                            "dns01": {
                                "route53": {},
                            },
                        },
                    ],
                },
            },
        },
    ],
    opts=ResourceOptions(
        provider=k8s_provider,
        delete_before_replace=True,
    ),
)

# Node launch templates already set the IMDS hop limit to 1, so a pod cannot
# fetch a token. This keeps pods off IMDS even if a node is launched at hop 2.
# The Admin tier is evaluated before namespace NetworkPolicies, so no
# allow-all egress policy can reopen it, and traffic it does not match falls
# through unchanged. hostNetwork pods are never subject to it.
kubernetes.apiextensions.CustomResource(
    f"{cluster_name}-deny-pod-imds-cluster-network-policy",
    api_version="networking.k8s.aws/v1alpha1",
    kind="ClusterNetworkPolicy",
    metadata={"name": "deny-pod-imds", "labels": k8s_global_labels},
    spec={
        "tier": "Admin",
        "priority": 10,
        "subject": {
            "namespaces": {
                "matchExpressions": [
                    {
                        "key": "kubernetes.io/metadata.name",
                        "operator": "NotIn",
                        "values": ["kube-system"],
                    }
                ]
            }
        },
        "egress": [
            {
                "name": "deny-imds",
                "action": "Deny",
                "to": [{"networks": ["169.254.169.254/32"]}],
            }
        ],
    },
    opts=ResourceOptions(provider=k8s_provider),
)

############################################################
# Install the vantage k8s agent
############################################################
# Requires EBS storage class and creates a statefulset
if cluster_stack.require_output("has_ebs_storage"):
    vault_vantage_policy_name = f"{stack_info.env_prefix}-eks-vantage"
    vault_vantage_policy = vault.Policy(
        f"{cluster_name}-eks-vault-vantage-policy",
        name=vault_vantage_policy_name,
        policy=Path(__file__).parent.joinpath("vantage_vault_policy.hcl").read_text(),
    )
    vault_vantage_auth_backend_role = vault.kubernetes.AuthBackendRole(
        f"{cluster_name}-vantage-agent-vault-auth-backend-role",
        role_name="vantage-agent",
        backend=cluster_stack.require_output("vault_auth_endpoint"),
        bound_service_account_names=["vantage-agent-vault"],
        bound_service_account_namespaces=["operations"],
        token_policies=[vault_vantage_policy_name],
    )

    vault_vantage_k8s_resources_config = OLVaultK8SResourcesConfig(
        application_name="vantage-agent",
        namespace="operations",
        labels=k8s_global_labels,
        vault_address=f"https://vault-{stack_info.env_suffix}.odl.mit.edu",
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        vault_auth_role_name=vault_vantage_auth_backend_role.role_name,
    )

    vault_vantage_k8s_resources = OLVaultK8SResources(
        resource_config=vault_vantage_k8s_resources_config,
        opts=ResourceOptions(
            provider=k8s_provider,
            delete_before_replace=True,
            depends_on=[vault_vantage_auth_backend_role],
        ),
    )
    vantage_api_token_secret_name = "vantage-api-token"  # noqa: S105  # pragma: allowlist secret
    vantage_api_token_secret_config = OLVaultK8SStaticSecretConfig(
        name="vault-kv-global-vantage-api-token",
        namespace="operations",
        labels=k8s_global_labels,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name=vantage_api_token_secret_name,
        mount="secret-global",
        mount_type="kv-v2",
        path="vantage",
        templates={
            "token": '{{ get .Secrets "token" }}',
        },
        refresh_after="1h",
        vaultauth=vault_vantage_k8s_resources.auth_name,
    )

    vantage_api_token_secret = OLVaultK8SSecret(
        f"{cluster_name}-vantage-api-token-static-secret",
        resource_config=vantage_api_token_secret_config,
        opts=ResourceOptions(
            provider=k8s_provider,
            delete_before_replace=True,
        ),
    )

    vantage_labels = cluster_addon_labels(
        base_labels=k8s_global_labels,
        stack_info=stack_info,
        service=Services.vantage_agent,
        component=Component.agent,
        # Cost telemetry. A gap in it is a reporting problem, not an outage.
        alert_tier=AlertTier.ticket,
    )
    vantage_k8s_agent_release = kubernetes.helm.v3.Release(
        f"{cluster_name}-vantage-k8s-agent-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            name="vantage-kubernetes-agent",
            chart="vantage-kubernetes-agent",
            version=VERSIONS["VANTAGE_K8S_AGENT_VERSION"],
            namespace="operations",
            cleanup_on_fail=True,
            max_history=10,
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://vantage-sh.github.io/helm-charts",
            ),
            values={
                "appLabels": vantage_labels,
                "podLabels": vantage_labels,
                "agent": {
                    "secret": {
                        "name": vantage_api_token_secret_name,
                        "key": "token",
                    },
                    "clusterID": cluster_name,
                    "disableKubeTLSverify": True,
                    "nodeAddressTypes": "InternalIP",
                    "collectNamespaceLabels": "true",
                    "extraEnv": [
                        # Soft limit ~90% of limits.memory: the Go runtime GCs
                        # more aggressively rather than letting the cgroup
                        # OOMKiller win. Without this the runtime cannot see
                        # the cgroup ceiling at all, which is why the sawtooth
                        # peaks land on the limit instead of collecting below
                        # it.
                        {"name": "GOMEMLIMIT", "value": "1400MiB"},
                    ],
                },
                "persist": {
                    "storageClassName": cluster_stack.require_output(
                        "ebs_storageclass"
                    ),
                },
                # Memory scales with cluster-wide POD COUNT, not with the
                # number of workloads or the cost data being reported: the
                # agent holds cluster-wide pod/controller/node informers, so
                # it caches every pod including completed dagster Job pods
                # (ttlSecondsAfterFinished=24h). Measured peaks: ~46Mi at 124
                # pods (operations-production), ~60Mi at 126 (residential),
                # ~165Mi at 325 (applications), and data-production pinned at
                # its ceiling with 3.9k pods. Extrapolating ~0.17Mi/pod over
                # the 8k pods a full day of dagster churn has produced puts
                # the real ceiling near 1.5Gi, so size for that rather than
                # for today's instant -- this value has already been bumped
                # 100Mi -> 200Mi -> 256Mi -> 512Mi (and hand-patched to 768Mi
                # in data-production) chasing the same OOM because each bump
                # was fitted to the pod count of the week.
                #
                # Deliberately no longer request == limit, reversing the
                # earlier Guaranteed-QoS reasoning here to match how the other
                # cluster-wide informer holders were sized in #5326:
                # Guaranteed buys eviction protection but leaves zero burst
                # headroom, and an OOMKill is a certain outage where
                # node-pressure eviction is a rare and recoverable one. The
                # modest request also keeps reserved capacity cheap on the 11
                # clusters that genuinely use <200Mi, since this block is
                # shared across all 12 EKS stacks.
                #
                # limits.cpu has to be stated explicitly: omitting it lets
                # Helm merge in the chart's own 100m default, which was
                # throttling the container 10-18% of every period. Starved GC
                # is what lets the heap outrun the soft limit, so the ceiling
                # is raised to give the collector room to actually keep up.
                "resources": {
                    "requests": {
                        "cpu": "10m",
                        "memory": "256Mi",
                    },
                    "limits": {
                        "cpu": "500m",
                        "memory": "1536Mi",
                    },
                },
            },
            skip_await=True,
        ),
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[vantage_api_token_secret],
        ),
    )

# Setup Grafana k8s-monitoring
setup_grafana(
    cluster_name=cluster_name,
    stack_info=stack_info,
    k8s_provider=k8s_provider,
    k8s_global_labels=k8s_global_labels,
    grafana_k8s_monitoring_version=VERSIONS["GRAFANA_K8S_MONITORING_VERSION"],
)

# Setup Karpenter
_starrocks_cn_nodepool = Config("starrocks").get_object("cn_nodepool")
karpenter_config = Config("karpenter")
setup_karpenter(
    cluster_name=cluster_name,
    cluster_stack=cluster_stack,
    kms_stack=kms_stack,
    aws_config=aws_config,
    k8s_provider=k8s_provider,
    aws_account=aws_account,
    k8s_global_labels=k8s_global_labels,
    stack_info=stack_info,
    starrocks_cn_nodepool=(
        StarRocksCnNodePoolConfig.model_validate(_starrocks_cn_nodepool)
        if _starrocks_cn_nodepool is not None
        else None
    ),
    karpenter_settings=KarpenterSettings.model_validate(
        {
            "preference_policy": karpenter_config.get("preference_policy"),
            "default_nodepool_instance_sizes": karpenter_config.get_object(
                "default_nodepool_instance_sizes"
            ),
        }
    ),
)

############################################################
# KEDA (Kubernetes Event Driven Autoscaling)
############################################################
setup_keda(
    cluster_name=cluster_name,
    cluster_stack=cluster_stack,
    target_vpc=target_vpc,
    aws_config=aws_config,
    k8s_provider=k8s_provider,
    k8s_global_labels=k8s_global_labels,
    stack_info=stack_info,
)

# Setup NVIDIA GPU resources
setup_nvidia(
    cluster_name=cluster_name,
    k8s_provider=k8s_provider,
    k8s_global_labels=k8s_global_labels,
    stack_info=stack_info,
    nvidia_dcgm_exporter_version=VERSIONS["NVIDIA_DCGM_EXPORTER_VERSION"],
    nvidia_k8s_device_plugin_version=VERSIONS["NVIDIA_K8S_DEVICE_PLUGIN_VERSION"],
)

# Setup StarRocks operator (data cluster, all environments)
if stack_info.env_prefix == "data":
    setup_starrocks(
        cluster_name=cluster_name,
        cluster_stack=cluster_stack,
        k8s_provider=k8s_provider,
        stack_info=stack_info,
        aws_config=aws_config,
    )

# Setup ClickHouse operator (data cluster, all environments)
if stack_info.env_prefix == "data":
    setup_clickhouse_operator(
        cluster_name=cluster_name,
        cluster_stack=cluster_stack,
        k8s_provider=k8s_provider,
    )

# Setup marimo operator (data cluster, all environments)
if stack_info.env_prefix == "data":
    setup_marimo_operator(
        cluster_name=cluster_name,
        k8s_provider=k8s_provider,
    )

# Setup NVMe local-path-provisioner when the EKS stack enables io-optimized storage
if stack_info.env_prefix == "data":
    setup_nvme_local_storage(
        cluster_name=cluster_name,
        cluster_stack=cluster_stack,
        k8s_provider=k8s_provider,
        k8s_labels=k8s_global_labels,
    )

# Setup Typesense operator
setup_typesense_operator(
    cluster_name=cluster_name,
    cluster_stack=cluster_stack,
    k8s_provider=k8s_provider,
)
