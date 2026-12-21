# ruff: noqa: ERA001, E501
"""Pulumi program for deploying an EKS cluster."""

# Misc Ref: https://docs.aws.amazon.com/eks/latest/userguide/associate-service-account-role.html

import json
import os
from typing import Any, cast

import boto3
import pulumi_aws as aws
import pulumi_eks as eks
import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from botocore.exceptions import ClientError
from pulumi import (
    Alias,
    Config,
    Input,
    Output,
    ResourceOptions,
    export,
)

from bridge.lib.magic_numbers import (
    DEFAULT_EFS_PORT,
    DEFAULT_HTTPS_PORT,
    IAM_ROLE_NAME_PREFIX_MAX_LENGTH,
)
from bridge.lib.versions import (
    APISIX_CHART_VERSION,
    AWS_LOAD_BALANCER_CONTROLLER_CHART_VERSION,
    AWS_NODE_TERMINATION_HANDLER_CHART_VERSION,
    CERT_MANAGER_CHART_VERSION,
    EBS_CSI_DRIVER_VERSION,
    EFS_CSI_DRIVER_VERSION,
    EXTERNAL_DNS_CHART_VERSION,
    GATEWAY_API_VERSION,
    PROMETHEUS_OPERATOR_CRD_VERSION,
    TRAEFIK_CHART_VERSION,
    VAULT_SECRETS_OPERATOR_CHART_VERSION,
    VPA_CHART_VERSION,
)
from ol_infrastructure.components.aws.eks import OLEKSTrustRole, OLEKSTrustRoleConfig
from ol_infrastructure.infrastructure.aws.eks.apisix_official import (
    setup_apisix,
)
from ol_infrastructure.infrastructure.aws.eks.aws_backup import setup_eks_backup
from ol_infrastructure.infrastructure.aws.eks.aws_utils import (
    NTH_NODE_TERMINATION_GRACE_PERIOD_SECONDS,
    setup_aws_integrations,
)
from ol_infrastructure.infrastructure.aws.eks.cert_manager import setup_cert_manager
from ol_infrastructure.infrastructure.aws.eks.core_dns import create_core_dns_resources
from ol_infrastructure.infrastructure.aws.eks.external_dns import setup_external_dns
from ol_infrastructure.infrastructure.aws.eks.traefik import (
    SHARED_GATEWAY_CLASS_SELECTOR,
    setup_traefik,
)
from ol_infrastructure.infrastructure.aws.eks.vault_secrets_operator import (
    setup_vault_secrets_operator,
)
from ol_infrastructure.infrastructure.aws.eks.vpa import setup_vpa
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    DISABLE_SCTP_USER_DATA,
    IRSA_TOKEN_EXPIRATION_ANNOTATIONS,
    access_entry_opts,
    get_cluster_version,
    get_eks_addon_version,
    require_node_metadata_options,
)
from ol_infrastructure.lib.aws.iam_helper import (
    EKS_ADMIN_USERNAMES,
    IAM_POLICY_VERSION,
    eks_network_perimeter_policy_document,
    eks_network_perimeter_policy_name,
    lint_iam_policy,
)
from ol_infrastructure.lib.fastly import get_fastly_provider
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

############################################################
# Configuration defining / loading and prep work
############################################################


eks_config = Config("eks")
env_config = Config("environment")

stack_info = parse_stack()
setup_vault_provider(stack_info)
aws_account = aws.get_caller_identity()

STATEFUL_WORKLOAD_IO_OPTIMIZED_BACKEND = "io-optimized"
STATEFUL_WORKLOAD_EBS_BACKEND = "ebs"
STATEFUL_WORKLOAD_STORAGE_BACKEND = (
    eks_config.get("stateful_workload_storage_backend") or STATEFUL_WORKLOAD_EBS_BACKEND
)
if STATEFUL_WORKLOAD_STORAGE_BACKEND not in {
    STATEFUL_WORKLOAD_IO_OPTIMIZED_BACKEND,
    STATEFUL_WORKLOAD_EBS_BACKEND,
}:
    msg = (
        "eks:stateful_workload_storage_backend must be one of "
        f"{STATEFUL_WORKLOAD_IO_OPTIMIZED_BACKEND!r} or "
        f"{STATEFUL_WORKLOAD_EBS_BACKEND!r}"
    )
    raise ValueError(msg)

USE_IO_OPTIMIZED_STATEFUL_WORKLOAD_STORAGE = (
    STATEFUL_WORKLOAD_STORAGE_BACKEND == STATEFUL_WORKLOAD_IO_OPTIMIZED_BACKEND
)

dns_stack = make_stack_reference(projects.DNS, "default")
iam_stack = make_stack_reference(projects.IAM, "default")
kms_stack = make_stack_reference(projects.KMS, stack_info.name)
network_stack = make_stack_reference(projects.NETWORKING, stack_info.name)
policy_stack = make_stack_reference(projects.POLICIES, "default")
vault_stack = make_stack_reference(
    projects.VAULT_SERVER, f"operations.{stack_info.name}"
)
vault_auth_stack = make_stack_reference(projects.VAULT_AUTH, "operations.Production")
concourse_stack = make_stack_reference(projects.CONCOURSE, "Production")
concourse_qa_stack = make_stack_reference(projects.CONCOURSE, "QA")

business_unit = env_config.require("business_unit") or "operations"
target_vpc = network_stack.require_output(env_config.require("target_vpc"))

pod_ip_blocks = target_vpc["k8s_pod_subnet_cidrs"]
public_ip_blocks = target_vpc["k8s_public_subnet_cidrs"]
pod_subnet_ids = target_vpc["k8s_pod_subnet_ids"]
service_ip_block = target_vpc["k8s_service_subnet_cidr"]

cluster_name = f"{stack_info.env_prefix}-{stack_info.env_suffix}"

kms_ebs = kms_stack.require_output("kms_ec2_ebs_key")

namespaces = eks_config.get_object("namespaces") or []

# Centralize version numbers
VERSIONS = {
    "APISIX_CHART": os.environ.get("APISIX_CHART", APISIX_CHART_VERSION),
    "AWS_LOAD_BALANCER_CONTROLLER_CHART": os.environ.get(
        "AWS_LOAD_BALANCER_CONTROLLER_CHART", AWS_LOAD_BALANCER_CONTROLLER_CHART_VERSION
    ),
    "AWS_NODE_TERMINATION_HANDLER_CHART": os.environ.get(
        "AWS_NODE_TERMINATION_HANDLER_CHART", AWS_NODE_TERMINATION_HANDLER_CHART_VERSION
    ),
    "CERT_MANAGER_CHART": os.environ.get(
        "CERT_MANAGER_CHART", CERT_MANAGER_CHART_VERSION
    ),
    "EBS_CSI_DRIVER": os.environ.get("EBS_CSI_DRIVER", EBS_CSI_DRIVER_VERSION),
    "EFS_CSI_DRIVER": os.environ.get("EFS_CSI_DRIVER", EFS_CSI_DRIVER_VERSION),
    "GATEWAY_API": os.environ.get("GATEWAY_API", GATEWAY_API_VERSION),
    "EXTERNAL_DNS_CHART": os.environ.get(
        "EXTERNAL_DNS_CHART", EXTERNAL_DNS_CHART_VERSION
    ),
    "TRAEFIK_CHART": os.environ.get("TRAEFIK_CHART", TRAEFIK_CHART_VERSION),
    "VAULT_SECRETS_OPERATOR_CHART": os.environ.get(
        "VAULT_SECRETS_OPERATOR_CHART", VAULT_SECRETS_OPERATOR_CHART_VERSION
    ),
    "VPA_CHART": os.environ.get("VPA_CHART", VPA_CHART_VERSION),
    # K8S version is special, retrieve it from the AWS APIs
    "KUBERNETES": os.environ.get("KUBERNETES", get_cluster_version()),
    "PROMETHEUS_OPERATOR": os.environ.get(
        "PROMETHEUS_OPERATOR", PROMETHEUS_OPERATOR_CRD_VERSION
    ),
}

# A global toleration to allow operators to run on nodes tainted as
# 'operations' if there are any present in the cluster
operations_tolerations = [
    {
        "key": "operations",
        "operator": "Equal",
        "value": "true",
        "effect": "NoSchedule",
    },
]

aws_config = AWSBase(
    tags={
        "OU": env_config.get("business_unit") or "operations",
        "Environment": cluster_name,
        "Owner": "platform-engineering",
    },
)

default_assume_role_policy = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": ["ec2.amazonaws.com", "eks.amazonaws.com"]},
            "Action": "sts:AssumeRole",
        }
    ],
}
############################################################
# create core IAM resources
############################################################
# IAM role that admins will assume when using kubectl

# This is what will let DevOps access the cluster with kubectl and the
# script in this directory that builds a kube_config file
# This also lets concourse be a cluster administrator
#
# We hook adminsitrators directly by username ARNs
admin_assume_role_policy_document = Output.all(
    prod_arn=concourse_stack.require_output("infra-instance-role-arn"),
    qa_arn=concourse_qa_stack.require_output("infra-instance-role-arn"),
).apply(
    lambda arns: json.dumps(
        {
            "Version": IAM_POLICY_VERSION,
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "sts:AssumeRole",
                    "Principal": {
                        "Service": "ec2.amazonaws.com",
                        "AWS": [
                            f"arn:aws:iam::{aws_account.account_id}:user/{username}"
                            for username in EKS_ADMIN_USERNAMES
                        ]
                        + [arns["prod_arn"], arns["qa_arn"]],
                    },
                }
            ],
        }
    )
)
administrator_role = aws.iam.Role(
    f"{cluster_name}-eks-admin-role",
    assume_role_policy=admin_assume_role_policy_document,
    name_prefix=f"{cluster_name}-eks-admin-role-"[:IAM_ROLE_NAME_PREFIX_MAX_LENGTH],
    path=f"/ol-infrastructure/eks/{cluster_name}/",
    tags=aws_config.tags,
)

# Depending on the environment, developers may have different access.
developer_role_policy_name = (
    eks_config.get("developer_role_policy_name") or "AmazonEKSViewPolicy"
)
developer_role_kubernetes_groups = eks_config.get_object(
    "developer_role_kubernetes_groups"
) or ["view"]
developer_role_scope = eks_config.get("developer_role_scope") or "namespace"

access_entries = {
    # This is the access entry for the assume role that devops uses with kubectl
    # Devops is always a cluster administrator
    "admin": eks.AccessEntryArgs(
        principal_arn=administrator_role.arn,
        access_policies={
            "admin": eks.AccessPolicyAssociationArgs(
                access_scope=aws.eks.AccessPolicyAssociationAccessScopeArgs(
                    type="cluster",
                ),
                policy_arn="arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
            ),
        },
        kubernetes_groups=["admin"],
    ),
    "readonly": eks.AccessEntryArgs(
        principal_arn=vault_auth_stack.require_output("eks_shared_readonly_role_arn"),
        access_policies={
            "readonly": eks.AccessPolicyAssociationArgs(
                access_scope=aws.eks.AccessPolicyAssociationAccessScopeArgs(
                    type="cluster",
                ),
                policy_arn="arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy",
            ),
        },
        kubernetes_groups=["view"],
    ),
    # Note: Node role access entry is automatically created by EKS for self-managed
    # node groups when authentication_mode="API". No explicit creation needed.
}

# Couple ways developers may be given access to the cluster via different scopes.
# Cluster means we give access to the whole cluster and all namespaces
# namespace means we give access only to sepecific resources in the cluster in specific
# namespaces.
if developer_role_scope == "cluster":
    access_entries["developer"] = eks.AccessEntryArgs(
        principal_arn=vault_auth_stack.require_output("eks_shared_developer_role_arn"),
        access_policies={
            "developer": eks.AccessPolicyAssociationArgs(
                access_scope=aws.eks.AccessPolicyAssociationAccessScopeArgs(
                    type="cluster"
                ),
                policy_arn=f"arn:aws:eks::aws:cluster-access-policy/{developer_role_policy_name}",
            ),
        },
        kubernetes_groups=developer_role_kubernetes_groups,
    )

elif developer_role_scope == "namespace":
    access_entries["developer"] = eks.AccessEntryArgs(
        principal_arn=vault_auth_stack.require_output("eks_shared_developer_role_arn"),
        access_policies={
            "developer": eks.AccessPolicyAssociationArgs(
                access_scope=aws.eks.AccessPolicyAssociationAccessScopeArgs(
                    type="namespace",
                    namespaces=[*namespaces, "default", "operations", "kube-system"],
                ),
                policy_arn=f"arn:aws:eks::aws:cluster-access-policy/{developer_role_policy_name}",
            ),
        },
        kubernetes_groups=developer_role_kubernetes_groups,
    )
else:
    msg = f"developer_role_scope = {developer_role_scope} is not a valid value. Must be 'cluster' or 'namespace'."
    raise ValueError(msg)

# These are the access entries for devops users themselves, which allows the
# EKS views in the aws console to work and be useful rather than just errors
for username in EKS_ADMIN_USERNAMES:
    access_entries[username] = eks.AccessEntryArgs(
        principal_arn=f"arn:aws:iam::{aws_account.account_id}:user/{username}",
        access_policies={
            "admin": eks.AccessPolicyAssociationArgs(
                access_scope=aws.eks.AccessPolicyAssociationAccessScopeArgs(
                    type="cluster",
                ),
                policy_arn="arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
            ),
        },
        kubernetes_groups=["admin"],
    )

# Cluster role
cluster_role = aws.iam.Role(
    f"{cluster_name}-eks-cluster-role",
    name_prefix=f"{cluster_name}-eks-cluster-role-"[:IAM_ROLE_NAME_PREFIX_MAX_LENGTH],
    assume_role_policy=json.dumps(default_assume_role_policy),
    path=f"/ol-infrastructure/eks/{cluster_name}/",
    tags=aws_config.tags,
)
cluster_policy_arns = [
    "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy",
    "arn:aws:iam::aws:policy/AmazonEKSVPCResourceController",
]
for index, policy in enumerate(cluster_policy_arns):
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-eks-cluster-role-policy-attachment-{index}",
        policy_arn=policy,
        role=cluster_role.id,
        opts=ResourceOptions(parent=cluster_role),
    )
############################################################
# Provision the cluster
############################################################

# We are going to create a special aws provider to use for cluster and
# any aws.* children it creates. This provider is going to masquerade
# as a global, shared cluster creator role.
# This keeps the cluster from being 'owned' by a specific person.
cluster_creation_aws_provider = aws.Provider(
    "cluster-creation-aws-provider",
    assume_roles=[
        aws.ProviderAssumeRoleArgs(
            role_arn=iam_stack.require_output("eks_cluster_creator_role_arn")
        )
    ],
)
# EKS creates this group itself with never-expire retention the moment
# control-plane logging is enabled. Declaring it first means EKS adopts ours
# and the retention actually applies.
control_plane_log_group = aws.cloudwatch.LogGroup(
    f"{cluster_name}-eks-control-plane-log-group",
    name=f"/aws/eks/{cluster_name}/cluster",
    retention_in_days=90 if stack_info.env_suffix == "production" else 30,
    tags=aws_config.tags,
    opts=ResourceOptions(retain_on_delete=True),
)

k8s_global_labels = {
    "pulumi_managed": "true",
    # Preserve the existing labels to avoid disruptions due to delete/create (2026-05-04
    # TMM)
    "pulumi_stack": f"infrastructure.aws.eks.{stack_info.env_prefix}.{stack_info.name}",
}

# The EKS-managed addons are not Helm releases, but each one's addon
# configuration schema has a podLabels key. Setting it there rather than
# patching the DaemonSet means an addon version bump carries the labels along
# instead of reconciling them away.
vpc_cni_labels = cluster_addon_labels(
    base_labels=k8s_global_labels,
    stack_info=stack_info,
    service=Services.aws_vpc_cni,
    component=Component.agent,
    # One pod per node, so a failure takes out pod networking on that node only.
    alert_tier=AlertTier.notify,
)
kube_proxy_labels = cluster_addon_labels(
    base_labels=k8s_global_labels,
    stack_info=stack_info,
    service=Services.kube_proxy,
    component=Component.agent,
    alert_tier=AlertTier.notify,
)


def csi_driver_configuration(
    service: Services, node: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Addon configuration labeling a CSI driver's node and controller pods.

    :param service: The CSI driver addon.
    :param node: Further node DaemonSet settings, merged beside its podLabels.
    :returns: The addon's ``configuration_values``.
    """
    return {
        # A node plugin only serves volumes on its own node.
        "node": {
            "podLabels": cluster_addon_labels(
                base_labels=k8s_global_labels,
                stack_info=stack_info,
                service=service,
                component=Component.agent,
                alert_tier=AlertTier.notify,
            ),
            **(node or {}),
        },
        # Two replicas, and losing both blocks new attaches and provisioning
        # but leaves every mounted volume serving.
        "controller": {
            "podLabels": cluster_addon_labels(
                base_labels=k8s_global_labels,
                stack_info=stack_info,
                service=service,
                component=Component.controller,
                alert_tier=AlertTier.notify,
            ),
            # The add-on binds the controller's IRSA role through
            # service_account_role_arn and manages that service account, so the
            # shorter token lifetime goes on the controller pods instead.
            "podAnnotations": IRSA_TOKEN_EXPIRATION_ANNOTATIONS,
        },
    }


# Actually make the cluster
cluster = eks.Cluster(
    f"{cluster_name}-eks-cluster",
    name=cluster_name,
    access_entries=access_entries,
    authentication_mode=eks.AuthenticationMode("API"),
    create_oidc_provider=True,
    # GuardDuty EKS_AUDIT_LOGS reads the audit stream directly, not from
    # CloudWatch, so trimming these outside production costs no detection.
    enabled_cluster_log_types=["api", "audit", "authenticator"]
    if stack_info.env_suffix == "production"
    else ["authenticator"],
    endpoint_private_access=True,
    endpoint_public_access=True,
    fargate=False,
    ip_family="ipv4",
    kube_proxy_addon_options=eks.KubeProxyAddonOptionsArgs(
        configuration_values={"podLabels": kube_proxy_labels},
    ),
    kubernetes_service_ip_address_range=service_ip_block,
    provider_credential_opts=eks.KubeconfigOptionsArgs(role_arn=administrator_role.arn),
    service_role=cluster_role,
    skip_default_node_group=True,
    # node_subnet_ids=target_vpc["k8s_pod_subnet_ids"],
    private_subnet_ids=target_vpc["k8s_pod_subnet_ids"],
    public_subnet_ids=target_vpc["k8s_public_subnet_ids"],
    node_associate_public_ip_address=False,
    tags=aws_config.tags,
    use_default_vpc_cni=False,
    version=VERSIONS["KUBERNETES"],
    # Ref: https://docs.aws.amazon.com/eks/latest/userguide/security-groups-pods-deployment.html
    # Ref: https://docs.aws.amazon.com/eks/latest/userguide/sg-pods-example-deployment.html
    # Ref: https://github.com/aws/amazon-vpc-cni-k8s/blob/master/README.md
    vpc_cni_options=eks.VpcCniOptionsArgs(
        cni_external_snat=False,
        configuration_values={
            "env": {"POD_SECURITY_GROUP_ENFORCING_MODE": "standard"},
            "podLabels": vpc_cni_labels,
        },
        custom_network_config=False,
        disable_tcp_early_demux=True,
        # Turns on the node agent that enforces Kubernetes NetworkPolicy. With
        # the agent's default NETWORK_POLICY_ENFORCING_MODE (standard), a pod
        # no policy selects keeps allowing all traffic.
        enable_network_policy=eks_config.get_bool("enable_network_policy") or False,
        enable_pod_eni=True,
        enable_prefix_delegation=True,
        external_snat=False,
        log_level="DEBUG",
    ),
    vpc_id=target_vpc["id"],
    opts=ResourceOptions(
        provider=cluster_creation_aws_provider,
        parent=cluster_role,
        depends_on=[cluster_role, administrator_role, control_plane_log_group],
    ),
)


def __create_apiserver_security_group_rules(pod_subnet_cidrs):
    for index, subnet_cidr in enumerate(pod_subnet_cidrs):
        aws.vpc.SecurityGroupIngressRule(
            f"{cluster_name}-eks-apiserver-443-sg-rule-{index}",
            security_group_id=cluster.cluster_security_group_id,
            cidr_ipv4=subnet_cidr,
            from_port=443,
            to_port=443,
            ip_protocol="tcp",
            opts=ResourceOptions(
                aliases=[Alias(name=f"{cluster_name}-eks-apiserver-sg-rule-{index}")]
            ),
        )


pod_ip_blocks.apply(__create_apiserver_security_group_rules)

# Vault and Concourse run on EC2 in the operations VPCs and call the API server.
# They need this before private endpoint access is enabled, when in-VPC lookups
# of the endpoint start resolving to the control-plane ENIs.
aws.vpc.SecurityGroupIngressRule(
    f"{cluster_name}-eks-apiserver-443-vpc-sg-rule",
    security_group_id=cluster.cluster_security_group_id,
    cidr_ipv4=target_vpc["cidr"],
    from_port=DEFAULT_HTTPS_PORT,
    to_port=DEFAULT_HTTPS_PORT,
    ip_protocol="tcp",
)

export("cluster_name", cluster_name)
export("kube_config", cluster.kubeconfig)
export("cluster_identities", cluster.eks_cluster.identities)
export("cluster_version", cluster.eks_cluster.version)
export("admin_role_arn", administrator_role.arn)
export("cluster_security_group_id", cluster.cluster_security_group_id)
export("node_security_group_id", cluster.node_security_group_id)
export("pod_subnet_ids", pod_subnet_ids)
export(
    "stateful_workload_storage",
    {
        "backend": STATEFUL_WORKLOAD_STORAGE_BACKEND,
        "storage_class": (
            "local-nvme" if USE_IO_OPTIMIZED_STATEFUL_WORKLOAD_STORAGE else "ebs-gp3-sc"
        ),
        "use_io_optimized_nodes": USE_IO_OPTIMIZED_STATEFUL_WORKLOAD_STORAGE,
    },
)
export(
    "kube_config_data",
    {
        "admin_role_arn": administrator_role.arn,
        "certificate-authority-data": cluster.eks_cluster.certificate_authority,
        "server": cluster.eks_cluster.endpoint,
    },
)

cluster_certificate_authority = cluster.eks_cluster.certificate_authority
cluster_address = cluster.eks_cluster.endpoint

Output.all(ca=cluster_certificate_authority, address=cluster_address).apply(
    lambda cluster_atts: vault.generic.Secret(
        f"{cluster_name}-eks-kubeconfig-vault-secret",
        path=f"secret-global/eks/kubeconfigs/{cluster_name}",
        data_json=json.dumps(
            {
                "ca": cluster_atts["ca"]["data"],
                "server": cluster_atts["address"],
            }
        ),
        opts=ResourceOptions(depends_on=[cluster]),
    )
)

############################################################
# Network perimeter for the cluster's node and workload roles
############################################################
# AWS API calls with credentials taken from a node or a pod work only from inside
# this VPC: out through its NAT gateways, or through a VPC endpoint in this VPC.
# The node role gets the policy here; OLEKSTrustRole attaches it to every IRSA
# role, and stacks other than this one find it by its ARN.
#
# The policy only follows a NAT gateway address change when this stack is next
# applied. Roles with a perimeter policy of their own (edxapp, OpenMetadata;
# see network_perimeter_policy_document in OLEKSTrustRoleConfig) copy the
# addresses from this stack's network_perimeter output, so after a NAT address
# change their stacks have to be applied too, or those roles' calls are denied.
network_perimeter_source_ips = Output.all(
    target_vpc["k8s_nat_gateway_public_ips"], target_vpc["cidr_v6"]
).apply(
    lambda args: [f"{nat_ip}/32" for nat_ip in args[0]] + ([args[1]] if args[1] else [])
)
network_perimeter_policy_name = eks_network_perimeter_policy_name(cluster_name)
network_perimeter_policy = aws.iam.Policy(
    network_perimeter_policy_name,
    name=network_perimeter_policy_name,
    path=f"/ol-infrastructure/eks/{cluster_name}/",
    description=(
        f"Deny calls by {cluster_name} node and workload roles from outside "
        "the cluster's VPC."
    ),
    policy=Output.all(network_perimeter_source_ips, target_vpc["id"]).apply(
        lambda args: json.dumps(
            eks_network_perimeter_policy_document(source_ips=args[0], vpc_id=args[1])
        )
    ),
    tags=aws_config.tags,
)
network_perimeter_policy_arn = network_perimeter_policy.arn
export(
    "network_perimeter",
    {
        "policy_arn": network_perimeter_policy_arn,
        "source_ips": network_perimeter_source_ips,
        "vpc_id": target_vpc["id"],
    },
)

############################################################
# Configure node groups
############################################################
# At least one node group must be defined.

# create a node role / instance profile used by all nodes in the cluster
# regardless of what node group they are in
#
# Attached policies depend on configuration flags
node_role = aws.iam.Role(
    f"{cluster_name}-eks-node-role",
    assume_role_policy=json.dumps(default_assume_role_policy),
    name_prefix=f"{cluster_name}-eks-node-role-"[:IAM_ROLE_NAME_PREFIX_MAX_LENGTH],
    path=f"/ol-infrastructure/eks/{cluster_name}/",
    tags=aws_config.tags,
)
managed_node_policy_arns: list[Input[str]] = [
    "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    policy_stack.require_output("iam_policies")["describe_instances"],
]
if eks_config.get_bool("ebs_csi_provisioner"):
    managed_node_policy_arns.append(
        "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
    )
if eks_config.get_bool("efs_csi_provisioner"):
    managed_node_policy_arns.append(
        "arn:aws:iam::aws:policy/service-role/AmazonEFSCSIDriverPolicy"
    )
for i, policy_arn in enumerate(managed_node_policy_arns):
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-eks-node-role-policy-attachment-{i}",
        policy_arn=policy_arn,
        role=node_role.id,
        opts=ResourceOptions(parent=node_role),
    )
# Covers AWS API calls only. The node role's EC2_LINUX access entry still lets
# its credentials authenticate to the cluster's public endpoint from anywhere,
# because EKS authenticates through sts:GetCallerIdentity and an explicit deny
# does not block that call.
aws.iam.RolePolicyAttachment(
    f"{cluster_name}-eks-node-role-network-perimeter",
    policy_arn=network_perimeter_policy_arn,
    role=node_role.id,
    opts=ResourceOptions(parent=node_role),
)
node_instance_profile = aws.iam.InstanceProfile(
    f"{cluster_name}-eks-node-instance-profile",
    role=node_role.name,
    path=f"/ol-infrastructure/eks/{cluster_name}/",
)

export("node_instance_profile", node_instance_profile.id)
export("node_role_arn", value=node_role.arn)

############################################################
# Create access entry for self-managed node groups
############################################################
# When authentication_mode="API", self-managed node groups require an explicit
# access entry with type="EC2_LINUX" to join the cluster.
# This uses conditional import to handle existing access entries gracefully.
#
# We need to predict the node role ARN since it hasn't been created yet.
# The pattern is: arn:aws:iam::{account_id}:role{path}{role_name}
# Since role uses name_prefix, we look for any role matching the path pattern.


def get_node_role_arn_pattern(cluster_name: str):
    """Get the ARN pattern for node role to check for existing access entry."""
    # Node roles are in the path /ol-infrastructure/eks/{cluster_name}/
    # We'll try to find existing role with this path and name pattern
    path = f"/ol-infrastructure/eks/{cluster_name}/"
    iam_client = boto3.client("iam")
    try:
        roles = iam_client.list_roles(PathPrefix=path)["Roles"]
        for role in roles:
            if role["RoleName"].startswith(
                f"{cluster_name}-eks-node-role-"[:IAM_ROLE_NAME_PREFIX_MAX_LENGTH]
            ):
                role_detail = iam_client.get_role(RoleName=role["RoleName"])
                if {"Key": "cluster", "Value": cluster_name} not in role_detail["Role"][
                    "Tags"
                ]:
                    return role["Arn"]
    except ClientError:
        # Role doesn't exist yet, will create new entry
        return None
    return None


node_role_arn_pattern = get_node_role_arn_pattern(cluster_name)

if node_role_arn_pattern:
    node_access_entry_opts, _ = access_entry_opts(
        cluster_name=cluster_name,
        principal_arn=node_role_arn_pattern,
    )
else:
    node_access_entry_opts = ResourceOptions()

node_access_entry = aws.eks.AccessEntry(
    f"{cluster_name}-eks-node-access-entry",
    cluster_name=cluster.eks_cluster.name,
    principal_arn=node_role.arn,
    type="EC2_LINUX",
    tags=aws_config.merged_tags({"cluster": cluster_name}),
    opts=node_access_entry_opts.merge(
        ResourceOptions(
            depends_on=[cluster, node_role],
        )
    ),
)

# Initalize the k8s pulumi provider
k8s_provider = kubernetes.Provider(
    "k8s-provider",
    kubeconfig=cluster.kubeconfig,
    opts=ResourceOptions(parent=cluster, depends_on=[cluster, administrator_role]),
)

# Loop through the node group definitions and add them to the cluster
node_groups = []
node_group_security_group_ids: dict[str, Output[str]] = {}
configured_node_groups = eks_config.require_object("nodegroups")
if USE_IO_OPTIMIZED_STATEFUL_WORKLOAD_STORAGE and (
    "io-optimized" not in configured_node_groups
):
    msg = (
        "eks:stateful_workload_storage_backend is set to 'io-optimized', "
        "but the stack config does not define an 'io-optimized' nodegroup."
    )
    raise ValueError(msg)
if not USE_IO_OPTIMIZED_STATEFUL_WORKLOAD_STORAGE:
    configured_node_groups = {
        ng_name: ng_config
        for ng_name, ng_config in configured_node_groups.items()
        if ng_name != "io-optimized"
    }


def pod_subnet_ids_in_zone(zone: str | None) -> Output[list[str]]:
    """Return the pod subnets a node group may use, narrowed to one zone when asked.

    A single-zone node group is for workloads that replicate nothing across
    nodes (the telemetry archive at replication factor 1), where spreading a
    ring over three zones buys cross-AZ transfer charges and no durability.
    """
    if not zone:
        return target_vpc["k8s_pod_subnet_ids"]
    return Output.all(
        subnet_ids=target_vpc["k8s_pod_subnet_ids"],
        subnet_zones=target_vpc["k8s_pod_subnet_zones"],
    ).apply(
        lambda subnets: [
            subnet_id
            for subnet_id, subnet_zone in zip(
                subnets["subnet_ids"], subnets["subnet_zones"], strict=True
            )
            if subnet_zone == zone
        ]
    )


# Headroom past the handler's drain timeout for the delay between the hook firing
# and the drain starting: the handler polls IMDS every 2 seconds, then cordons
# and taints the node before it evicts anything.
NODE_DRAIN_HOOK_MARGIN_SECONDS = 60

for ng_name, ng_config in configured_node_groups.items():
    node_group_subnet_ids = pod_subnet_ids_in_zone(ng_config.get("availability_zone"))
    taint_list = {}
    for taint_name, taint_config in ng_config["taints"].items() or {}:
        taint_list[taint_name] = eks.TaintArgs(
            value=taint_config["value"],
            effect=taint_config["effect"],
        )
    node_group_sec_group = eks.NodeGroupSecurityGroup(
        f"{cluster_name}-eks-nodegroup-{ng_name}-secgroup",
        cluster_security_group=cast(
            Output[aws.ec2.SecurityGroup], cluster.cluster_security_group
        ),
        eks_cluster=cluster.eks_cluster,
        vpc_id=target_vpc["id"],
        tags=aws_config.tags,
    )
    node_group_security_group_ids[ng_name] = node_group_sec_group.security_group.id

    node_group = eks.NodeGroupV2(
        f"{cluster_name}-eks-nodegroup-{ng_name}",
        cluster=eks.CoreDataArgs(
            cluster=cluster.eks_cluster,
            cluster_iam_role=cluster_role,
            endpoint=cluster.eks_cluster.endpoint,
            instance_roles=[node_role],
            node_group_options=eks.ClusterNodeGroupOptionsArgs(
                node_associate_public_ip_address=False,
            ),
            provider=k8s_provider,
            subnet_ids=node_group_subnet_ids,
            vpc_id=target_vpc["id"],
        ),
        launch_template_tag_specifications=[
            aws.ec2.LaunchTemplateTagSpecificationArgs(
                resource_type="instance",
                tags=aws_config.tags,
            ),
            aws.ec2.LaunchTemplateTagSpecificationArgs(
                resource_type="volume",
                tags=aws_config.tags,
            ),
        ],
        gpu=ng_config.get("gpu") or False,
        min_refresh_percentage=eks_config.get_int("min_refresh_percentage") or 90,
        instance_type=ng_config["instance_type"],
        instance_profile=node_instance_profile,
        labels=ng_config["labels"] or {},
        node_security_group=node_group_sec_group.security_group,
        node_root_volume_size=ng_config["disk_size_gb"] or 250,
        node_root_volume_delete_on_termination=True,
        node_root_volume_type="gp3",
        node_user_data=DISABLE_SCTP_USER_DATA,
        cluster_ingress_rule=node_group_sec_group.security_group_rule,
        desired_capacity=ng_config["scaling"]["desired"] or 3,
        max_size=ng_config["scaling"]["max"] or 5,
        min_size=ng_config["scaling"]["min"] or 2,
        taints=taint_list,
        opts=ResourceOptions(
            parent=cluster,
            depends_on=cluster,
            transforms=[require_node_metadata_options],
        ),
    )
    node_groups.append(node_group)

    # Without a termination hook the ASG shuts an instance down the moment it
    # decides to terminate it, and the node termination handler (IMDS mode) only
    # sees the "Terminated" target lifecycle state after the kubelet has begun
    # shutting down. Nothing is drained, so a pod with an EBS volume waits out
    # the attach/detach controller's 6 minute force-detach timeout before it can
    # start on another node. The hook holds the instance in Terminating:Wait
    # while the handler drains it. IMDS mode cannot complete a lifecycle action,
    # so every termination waits the full timeout and then CONTINUEs.
    aws.autoscaling.LifecycleHook(
        f"{cluster_name}-eks-nodegroup-{ng_name}-drain-hook",
        name=f"{cluster_name}-eks-nodegroup-{ng_name}-drain",
        autoscaling_group_name=node_group.auto_scaling_group.name,
        lifecycle_transition="autoscaling:EC2_INSTANCE_TERMINATING",
        default_result="CONTINUE",
        heartbeat_timeout=NTH_NODE_TERMINATION_GRACE_PERIOD_SECONDS
        + NODE_DRAIN_HOOK_MARGIN_SECONDS,
        opts=ResourceOptions(parent=node_group),
    )

    allow_all_ingress_from_pod_cidrs = aws.ec2.SecurityGroupRule(
        f"{cluster_name}-eks-nodegroup-{ng_name}-all-ingress-from-pod-cidrs",
        type="ingress",
        description="Allow all traffic from pod CIDRs",
        security_group_id=node_group_sec_group.security_group.id,
        protocol="-1",
        from_port=0,
        to_port=0,
        cidr_blocks=pod_ip_blocks,
    )

export("node_group_security_group_ids", node_group_security_group_ids)


# Every cluster gets an 'operations' namespace.
# It acts as a parent resource to many other resources below.
operations_namespace = kubernetes.core.v1.Namespace(
    resource_name=f"{cluster_name}-operations-namespace",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="operations",
        labels=k8s_global_labels,
    ),
    opts=ResourceOptions(
        provider=k8s_provider,
        protect=False,
    ),
)

# Create any requested namespaces defined for the cluster
for namespace in namespaces:
    resource_name = (f"{cluster_name}-{namespace}-namespace",)
    kubernetes.core.v1.Namespace(
        resource_name=f"{cluster_name}-{namespace}-namespace",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=namespace,
            labels=k8s_global_labels,
        ),
        opts=ResourceOptions(
            provider=k8s_provider, protect=False, depends_on=[*node_groups]
        ),
    )
export("namespaces", [*namespaces, "operations"])

############################################################
# Install custom resource definitions for prometheus operator configs
############################################################
# Install CRDs for Prometheus Operator (ServiceMonitors and PodMonitors)
# These are typically bundled with kube-prometheus-stack, but we install them separately
# to allow other tools or lighter-weight Prometheus setups to use them.
#
# We install just the four custom resource definitions that alloy supports
PROMETHEUS_OPERATOR_CRD_BASE_URL = f"https://raw.githubusercontent.com/prometheus-operator/prometheus-operator/{VERSIONS['PROMETHEUS_OPERATOR']}/example/prometheus-operator-crd"

prometheus_operator_crds = kubernetes.yaml.v2.ConfigGroup(
    f"{cluster_name}-prometheus-operator-crds",
    files=[
        f"{PROMETHEUS_OPERATOR_CRD_BASE_URL}/monitoring.coreos.com_podmonitors.yaml",
        f"{PROMETHEUS_OPERATOR_CRD_BASE_URL}/monitoring.coreos.com_servicemonitors.yaml",
        f"{PROMETHEUS_OPERATOR_CRD_BASE_URL}/monitoring.coreos.com_prometheusrules.yaml",
        f"{PROMETHEUS_OPERATOR_CRD_BASE_URL}/monitoring.coreos.com_probes.yaml",
    ],
    opts=ResourceOptions(
        provider=k8s_provider, delete_before_replace=True, depends_on=[*node_groups]
    ),
)


############################################################
# Configure CSI Drivers
############################################################
csi_driver_role_parliament_config = {
    "UNKNOWN_FEDERATION_SOURCE": {"ignore_locations": [{"principal": "federated"}]},
    "PERMISSIONS_MANAGEMENT_ACTIONS": {"ignore_locations": []},
    "MALFORMED": {"ignore_lcoations": []},
}

############################################################
# Setup EBS CSI provisioner
############################################################
# Ref: https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html
export("has_ebs_storage", eks_config.get_bool("ebs_csi_provisioner"))
if eks_config.get_bool("ebs_csi_provisioner"):
    ebs_csi_driver_role_config = OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=cluster_name,
        cluster_identities=cluster.eks_cluster.identities,
        description="Trust role for allowing the ebs csi driver to provision storage "
        "from within the cluster.",
        policy_operator="StringEquals",
        role_name="ebs-csi-driver",
        service_account_identifier="system:serviceaccount:kube-system:ebs-csi-controller-sa",
        network_perimeter_policy_arn=network_perimeter_policy_arn,
        tags=aws_config.tags,
    )
    ebs_csi_driver_role = OLEKSTrustRole(
        f"{cluster_name}-ebs-csi-driver-trust-role",
        role_config=ebs_csi_driver_role_config,
        opts=ResourceOptions(parent=cluster, depends_on=cluster),
    )
    ebs_csi_driver_kms_for_encryption_policy = aws.iam.Policy(
        f"{cluster_name}-ebs-csi-driver-kms-for-encryption-policy",
        name=f"{cluster_name}-ebs-csi-driver-kms-for-encryption-policy",
        path=f"/ol-infrastructure/eks/{cluster_name}/",
        policy=cast(
            Output[str],
            kms_ebs.apply(
                lambda kms_config: lint_iam_policy(
                    {
                        "Version": IAM_POLICY_VERSION,
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "kms:CreateGrant",
                                    "kms:ListGrants",
                                    "kms:RevokeGrant",
                                ],
                                "Resource": [kms_config["arn"]],
                                "Condition": {
                                    "Bool": {"kms:GrantIsForAWSResource": "true"}
                                },
                            },
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "kms:Encrypt",
                                    "kms:Decrypt",
                                    "kms:ReEncrypt*",
                                    "kms:GenerateDataKey*",
                                    "kms:DescribeKey",
                                ],
                                "Resource": [kms_config["arn"]],
                            },
                        ],
                    },
                    parliament_config=csi_driver_role_parliament_config,
                    stringify=True,
                )
            ),
        ),
        opts=ResourceOptions(parent=ebs_csi_driver_role, depends_on=cluster),
    )
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-ebs-csi-driver-kms-policy-attachment",
        policy_arn=ebs_csi_driver_kms_for_encryption_policy.arn,
        role=ebs_csi_driver_role.role.id,
        opts=ResourceOptions(parent=ebs_csi_driver_role),
    )
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-ebs-csi-driver-EBSCSIDriverPolicy-attachment",
        policy_arn="arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy",
        role=ebs_csi_driver_role.role.id,
        opts=ResourceOptions(parent=ebs_csi_driver_role),
    )

    # iopsPerGB is the ratio the EBS CSI driver multiplies requested size by to
    # derive provisioned IOPS, clamped up to gp3's included 3,000 baseline. Every
    # IOPS above that baseline bills at $0.005/month, so on a large volume the
    # ratio, not the size, is what dominates the bill: at 50, a 100 GiB volume is
    # $8 of storage and $10 of IOPS.
    #
    # Production keeps 50 because production measurably uses it. Over the fourteen
    # days to 2026-09-15, mitxonline production Meilisearch peaked at 4,626 IOPS
    # against the 5,000 that ratio provisions -- 93% of it. The 38% figure in the
    # comment below predates the 500 MB/s VolumeAttributesClass; raising the
    # throughput ceiling is what let IOPS become the binding constraint instead.
    #
    # CI and QA get 30, the ratio at which a 100 GiB volume -- the default size for
    # typesense, starrocks FE and clickhouse -- lands exactly on the free 3,000
    # baseline. Measured over the same fourteen days, the busiest non-prod volume
    # above that baseline peaked at 639 IOPS (data-ci clickhouse), leaving 4.7x
    # headroom, and the 24 non-prod typesense volumes peaked under 60 each.
    # Volumes larger than 100 GiB still scale proportionally (200 GiB -> 6,000,
    # 500 GiB -> 15,000), so this is a lower ratio rather than a flat cap.
    #
    # Editing this replaces the StorageClass instead of updating it -- parameters
    # are immutable -- so the class is deleted and recreated, leaving the cluster
    # without a default class for the fraction of a second in between. Preview
    # reports `storageclasses.storage.k8s.io "ebs-gp3-sc" already exists` against
    # the replacement; that is the provider dry-running the create while the old
    # object is still there, not a plan that will fail. Verified against a k3d
    # cluster: the delete is ordered first and the apply succeeds. Existing
    # volumes are untouched regardless -- parameters apply at provisioning time
    # only, and changing a live volume needs a VolumeAttributesClass.
    ebs_iops_per_gb = "50" if stack_info.env_suffix == "production" else "30"

    # Default storageclass configured for nominal performance
    kubernetes.storage.v1.StorageClass(
        resource_name=f"{cluster_name}-ebs-gp3-storageclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="ebs-gp3-sc",
            labels=k8s_global_labels,
            annotations={"storageclass.kubernetes.io/is-default-class": "true"},
        ),
        provisioner="ebs.csi.aws.com",
        volume_binding_mode="WaitForFirstConsumer",
        # ref: https://github.com/kubernetes-sigs/aws-ebs-csi-driver/blob/master/docs/parameters.md
        parameters={
            "csi.storage.k8s.io/fstype": "xfs",
            "type": "gp3",
            "iopsPerGB": ebs_iops_per_gb,
            "throughput": "125",
            "encrypted": "true",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[ebs_csi_driver_role, *node_groups],
        ),
    )
    # gp3 volumes provisioned by the storageclass above get 125 MB/s, the AWS
    # default. That is a throughput ceiling, not a starting point: a volume whose
    # working set does not fit in its consumer's page cache re-reads from EBS
    # continuously and saturates it. Over fifteen consecutive minutes on 2026-09-03,
    # mitxonline production Meilisearch averaged 110 MB/s against that ceiling and
    # peaked at 122 MB/s (98% of it), while peak IOPS reached 1,904/s -- 38% of the
    # 5,000 the storageclass had already provisioned. Throughput bound it; IOPS did
    # not. Mean read size was 77 KiB, which is why.
    #
    # StorageClass parameters only apply at provisioning time, so they cannot fix an
    # existing volume. A VolumeAttributesClass can: setting it on a live PVC drives
    # ec2:ModifyVolume in place, with no pod restart and no rebind. This is declared
    # for every cluster because it costs nothing until a PVC references it by name.
    #
    # iops is pinned to 5,000 rather than omitted so the class states the full target
    # geometry instead of silently inheriting whatever the volume happens to carry.
    # That matches what `iopsPerGB: 50` yields for the 100Gi volumes this is aimed at.
    kubernetes.storage.v1.VolumeAttributesClass(
        resource_name=f"{cluster_name}-ebs-gp3-throughput-500-volumeattributesclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="ebs-gp3-throughput-500",
            labels=k8s_global_labels,
        ),
        driver_name="ebs.csi.aws.com",
        # ref: https://github.com/kubernetes-sigs/aws-ebs-csi-driver/blob/master/docs/modify-volume.md
        parameters={
            "type": "gp3",
            "iops": "5000",
            "throughput": "500",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[ebs_csi_driver_role, *node_groups],
        ),
    )
    # Rollback target for the class above, and the only way back. Clearing
    # volumeAttributesClassName on a PVC means "no class applies" -- it does not call
    # ec2:ModifyVolume, so it leaves the volume at whatever geometry it was last given.
    # Reverting the commit that set the class would therefore strand a volume at 500
    # MB/s with nothing left in the repo describing how to undo it. Rolling back means
    # pointing the PVC at this class and waiting for the modification to apply, then
    # removing the reference.
    kubernetes.storage.v1.VolumeAttributesClass(
        resource_name=f"{cluster_name}-ebs-gp3-throughput-125-volumeattributesclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="ebs-gp3-throughput-125",
            labels=k8s_global_labels,
        ),
        driver_name="ebs.csi.aws.com",
        parameters={
            "type": "gp3",
            "iops": "5000",
            "throughput": "125",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[ebs_csi_driver_role, *node_groups],
        ),
    )
    # `iopsPerGB` is a ratio, so a volume large enough makes it run away: the
    # three 1,500 GiB data-production ClickHouse volumes each carried 75,000
    # provisioned IOPS ($360/mo apiece above the free 3,000). Over the fourteen
    # days to 2026-09-21, ClickHouse's own one-second samples of the data device
    # (system.asynchronous_metric_log BlockReadOps + BlockWriteOps) peaked at
    # 1,983 ops/s combined, with p99.9 at 338 and a mean under 25; not one of the
    # 1.28M seconds sampled exceeded 3,000. The ratio is right for the 100 GiB
    # Meilisearch volumes it was measured against and 25x too generous for
    # ClickHouse, whose MergeTree writes are large sequential merges, not small
    # random I/O.
    #
    # This class pins a volume to gp3's included baseline regardless of size, so
    # a workload can opt out of the ratio by name without lowering it for every
    # other volume in the cluster. Throughput stays at the 125 MB/s default the
    # StorageClass already provisions, so this changes only the IOPS billing line.
    kubernetes.storage.v1.VolumeAttributesClass(
        resource_name=f"{cluster_name}-ebs-gp3-iops-3000-volumeattributesclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="ebs-gp3-iops-3000",
            labels=k8s_global_labels,
        ),
        driver_name="ebs.csi.aws.com",
        parameters={
            "type": "gp3",
            "iops": "3000",
            "throughput": "125",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[ebs_csi_driver_role, *node_groups],
        ),
    )
    # A PVC cannot be created under ebs-gp3-sc while naming any of the classes
    # above that set `iops`. At CreateVolume the driver overlays the class's
    # `iops` on the StorageClass parameters, keeps `iopsPerGB`, and rejects the
    # pair (`specify either IOPS or IOPSPerGb, not both`), so the classes only
    # work on volumes that already exist. This is ebs-gp3-sc with a fixed 3,000
    # IOPS in place of the ratio, for workloads whose PVC template carries one
    # of those classes: a new volume is born at the baseline and the class on
    # the PVC stays valid. ClickHouse data volumes use it.
    kubernetes.storage.v1.StorageClass(
        resource_name=f"{cluster_name}-ebs-gp3-iops-3000-storageclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="ebs-gp3-iops-3000-sc",
            labels=k8s_global_labels,
        ),
        provisioner="ebs.csi.aws.com",
        volume_binding_mode="WaitForFirstConsumer",
        # ref: https://github.com/kubernetes-sigs/aws-ebs-csi-driver/blob/master/docs/parameters.md
        parameters={
            "csi.storage.k8s.io/fstype": "xfs",
            "type": "gp3",
            "iops": "3000",
            "throughput": "125",
            "encrypted": "true",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[ebs_csi_driver_role, *node_groups],
        ),
    )
    # Rollback targets for the class above, following the throughput-125 pattern:
    # clearing volumeAttributesClassName never calls ec2:ModifyVolume, so the only
    # way back to the geometry `iopsPerGB: 50` gave the ClickHouse data volumes is
    # a class that states it. 75,000 is the 1,500 GiB data-production volumes;
    # 25,000 is the 500 GiB data-qa volume. Rolling back means setting
    # `clickhouse:data_volume_attributes_class` on that stack and applying; EBS
    # accepts one modification per volume per six hours, so a rollback issued
    # inside that window queues behind the change it reverts.
    for rollback_iops in ("75000", "25000"):
        kubernetes.storage.v1.VolumeAttributesClass(
            resource_name=f"{cluster_name}-ebs-gp3-iops-{rollback_iops}-volumeattributesclass",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=f"ebs-gp3-iops-{rollback_iops}",
                labels=k8s_global_labels,
            ),
            driver_name="ebs.csi.aws.com",
            parameters={
                "type": "gp3",
                "iops": rollback_iops,
                "throughput": "125",
            },
            opts=ResourceOptions(
                provider=k8s_provider,
                depends_on=[ebs_csi_driver_role, *node_groups],
            ),
        )
    aws_ebs_cni_driver_addon = eks.Addon(
        f"{cluster_name}-eks-addon-ebs-cni-driver-addon",
        cluster=cluster,
        addon_name="aws-ebs-csi-driver",
        addon_version=get_eks_addon_version(
            "aws-ebs-csi-driver", pinned_version=VERSIONS["EBS_CSI_DRIVER"]
        ),
        service_account_role_arn=ebs_csi_driver_role.role.arn,
        configuration_values=csi_driver_configuration(Services.aws_ebs_csi_driver),
        opts=ResourceOptions(
            parent=cluster,
            # Addons won't install properly if there are not nodes to schedule them on
            depends_on=[cluster, *node_groups],
        ),
    )
    export("ebs_storageclass", "ebs-gp3-sc")

############################################################
# Setup EFS CSI Provisioner
############################################################
# Ref: https://docs.aws.amazon.com/eks/latest/userguide/efs-csi.html
# Ref: https://github.com/kubernetes-sigs/aws-efs-csi-driver/blob/master/docs/efs-create-filesystem.md
export("has_efs_storage", eks_config.get_bool("efs_csi_provisioner"))
if eks_config.get_bool("efs_csi_provisioner"):
    efs_csi_driver_role_config = OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=cluster_name,
        cluster_identities=cluster.eks_cluster.identities,
        description="Trust role for allowing the efs csi driver to provision storage "
        "from within the cluster.",
        policy_operator="StringLike",
        role_name="efs-csi-driver",
        service_account_identifier="system:serviceaccount:kube-system:efs-csi-*",
        network_perimeter_policy_arn=network_perimeter_policy_arn,
        tags=aws_config.tags,
    )
    efs_csi_driver_role = OLEKSTrustRole(
        f"{cluster_name}-efs-csi-driver-trust-role",
        role_config=efs_csi_driver_role_config,
        opts=ResourceOptions(parent=cluster, depends_on=cluster),
    )
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-efs-csi-driver-EFSCSIDriverPolicy-attachment",
        policy_arn="arn:aws:iam::aws:policy/service-role/AmazonEFSCSIDriverPolicy",
        role=efs_csi_driver_role.role.id,
        opts=ResourceOptions(parent=efs_csi_driver_role),
    )

    efs_filesystem = aws.efs.FileSystem(
        f"{cluster_name}-eks-filesystem",
        encrypted=True,
        kms_key_id=kms_ebs["arn"],
        tags=aws_config.tags,
        throughput_mode="bursting",
        opts=ResourceOptions(parent=cluster, depends_on=cluster),
    )

    efs_security_group = aws.ec2.SecurityGroup(
        f"{cluster_name}-eks-efs-securitygroup",
        description="Allows the EKS subnets to access EFS",
        vpc_id=target_vpc["id"],
        ingress=[
            aws.ec2.SecurityGroupIngressArgs(
                protocol="tcp",
                from_port=DEFAULT_EFS_PORT,
                to_port=DEFAULT_EFS_PORT,
                cidr_blocks=target_vpc["k8s_pod_subnet_cidrs"],
                description=f"Allow traffic from EKS nodes on port {DEFAULT_EFS_PORT}",
            ),
        ],
    )

    def __create_mountpoints(pod_subnet_ids):
        for index, subnet_id in enumerate(pod_subnet_ids):
            aws.efs.MountTarget(
                f"{cluster_name}-eks-mounttarget-{index}",
                file_system_id=efs_filesystem.id,
                subnet_id=subnet_id,
                security_groups=[efs_security_group.id],
                opts=ResourceOptions(parent=efs_filesystem),
            )

    pod_subnet_ids.apply(__create_mountpoints)

    kubernetes.storage.v1.StorageClass(
        resource_name=f"{cluster_name}-efs-storageclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="efs-sc",
            labels=k8s_global_labels,
        ),
        provisioner="efs.csi.aws.com",
        volume_binding_mode="WaitForFirstConsumer",
        # ref: https://github.com/kubernetes-sigs/aws-efs-csi-driver/blob/master/docs/README.md
        parameters={
            "provisioningMode": "efs-ap",
            "fileSystemId": efs_filesystem.id,
            "directoryPerms": "700",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[efs_csi_driver_role, *node_groups],
        ),
    )
    # Access points that present their files as jovyan (uid 1000, gid 100), the
    # user Jupyter docker-stacks images run as. On efs-sc every file shows the
    # driver-assigned uid instead (50000 and up), so tools that compare file
    # ownership with the running user refuse to work, e.g. git's "dubious
    # ownership" check.
    kubernetes.storage.v1.StorageClass(
        resource_name=f"{cluster_name}-efs-jovyan-storageclass",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="efs-jovyan-sc",
            labels=k8s_global_labels,
        ),
        provisioner="efs.csi.aws.com",
        volume_binding_mode="WaitForFirstConsumer",
        parameters={
            "provisioningMode": "efs-ap",
            "fileSystemId": efs_filesystem.id,
            "directoryPerms": "700",
            "uid": "1000",
            "gid": "100",
        },
        opts=ResourceOptions(
            provider=k8s_provider,
            depends_on=[efs_csi_driver_role, *node_groups],
        ),
    )
    aws_efs_cni_driver_addon = eks.Addon(
        f"{cluster_name}-eks-addon-efs-cni-driver-addon",
        cluster=cluster,
        addon_name="aws-efs-csi-driver",
        addon_version=get_eks_addon_version(
            "aws-efs-csi-driver", pinned_version=VERSIONS["EFS_CSI_DRIVER"]
        ),
        service_account_role_arn=efs_csi_driver_role.role.arn,
        # Installed with no configuration_values, the node DaemonSet inherits the
        # addon defaults: resources {} (so efs-plugin lands in BestEffort QoS, first
        # in line to be starved) and a liveness probe of periodSeconds 2 /
        # timeoutSeconds 3 / failureThreshold 5 -- roughly 10 seconds of
        # unresponsiveness is enough for the kubelet to kill it. On
        # applications-production that combination produced ~345 efs-plugin restarts
        # per day across every node, with the liveness-probe sidecar logging
        # "Health check failed" / "context deadline exceeded" against csi.sock while
        # the driver itself logged no error and held flat at ~24Mi.
        #
        # Requests (not limits) move the container to Burstable so it has a
        # guaranteed CPU share; the probe is widened to ~50s of grace, which still
        # restarts a genuinely wedged driver but not one that is merely slow to
        # answer under node contention.
        configuration_values=csi_driver_configuration(
            Services.aws_efs_csi_driver,
            node={
                "resources": {
                    "requests": {"cpu": "25m", "memory": "64Mi"},
                },
                "livenessProbe": {
                    "httpGet": {"path": "/healthz", "port": "healthz"},
                    "initialDelaySeconds": 10,
                    "periodSeconds": 10,
                    "timeoutSeconds": 5,
                    "failureThreshold": 5,
                },
            },
        ),
        opts=ResourceOptions(
            parent=cluster,
            # Addons won't install properly if there are not nodes to schedule them on
            depends_on=[cluster, *node_groups],
        ),
    )
    export("efs_storageclass", "efs-sc")
    export("efs_jovyan_storageclass", "efs-jovyan-sc")


setup_vault_secrets_operator(
    cluster_name=cluster_name,
    cluster=cluster,
    k8s_provider=k8s_provider,
    operations_namespace=operations_namespace,
    node_groups=node_groups,
    stack_info=stack_info,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
)

setup_external_dns(
    stack_info=stack_info,
    cluster_name=cluster_name,
    cluster=cluster,
    aws_account=aws_account,
    aws_config=aws_config,
    k8s_provider=k8s_provider,
    operations_namespace=operations_namespace,
    node_groups=node_groups,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
    eks_config=eks_config,
    network_perimeter_policy_arn=network_perimeter_policy_arn,
)

cert_manager_release = setup_cert_manager(
    stack_info=stack_info,
    cluster_name=cluster_name,
    cluster=cluster,
    aws_account=aws_account,
    aws_config=aws_config,
    k8s_provider=k8s_provider,
    operations_namespace=operations_namespace,
    node_groups=node_groups,
    prometheus_operator_crds=prometheus_operator_crds,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
    network_perimeter_policy_arn=network_perimeter_policy_arn,
)

create_core_dns_resources(
    cluster_name=cluster_name,
    stack_info=stack_info,
    k8s_global_labels=k8s_global_labels,
    k8s_provider=k8s_provider,
    cluster=cluster,
    node_groups=node_groups,
    query_logging=eks_config.get_bool("coredns_query_logging") or False,
)

############################################################
# Setup Fastly provider (shared by Traefik and APISIX)
############################################################
fastly_provider = cast(Any, get_fastly_provider(wrap_in_pulumi_options=False))

############################################################
# Setup AWS integrations
# AWS Load Balancer Controller, AWS Node Termination Handler
############################################################
lb_controller = setup_aws_integrations(
    stack_info=stack_info,
    aws_account=aws_account,
    cluster_name=cluster_name,
    cluster=cluster,
    aws_config=aws_config,
    k8s_global_labels=k8s_global_labels,
    k8s_provider=k8s_provider,
    operations_tolerations=operations_tolerations,
    target_vpc=target_vpc,
    node_groups=node_groups,
    versions=VERSIONS,
    cert_manager=cert_manager_release,
    network_perimeter_policy_arn=network_perimeter_policy_arn,
)

############################################################
# Install VPA ahead of Traefik/APISIX so both gateways can be
# configured with vertical autoscaling
############################################################
vpa_release = setup_vpa(
    stack_info=stack_info,
    cluster_name=cluster_name,
    cluster=cluster,
    k8s_provider=k8s_provider,
    node_groups=node_groups,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
)

gateway_api_crds = setup_traefik(
    cluster_name=cluster_name,
    k8s_provider=k8s_provider,
    operations_namespace=operations_namespace,
    node_groups=node_groups,
    prometheus_operator_crds=prometheus_operator_crds,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
    eks_config=eks_config,
    target_vpc=target_vpc,
    aws_config=aws_config,
    cluster=cluster,
    lb_controller=lb_controller,
    fastly_provider=fastly_provider,
    vpa_release=vpa_release,
    stack_info=stack_info,
)
export("traefik_gateway_class_selector", SHARED_GATEWAY_CLASS_SELECTOR)

setup_apisix(
    cluster_name=cluster_name,
    k8s_provider=k8s_provider,
    operations_namespace=operations_namespace,
    node_groups=node_groups,
    gateway_api_crds=gateway_api_crds,
    stack_info=stack_info,
    k8s_global_labels=k8s_global_labels,
    operations_tolerations=operations_tolerations,
    versions=VERSIONS,
    eks_config=eks_config,
    target_vpc=target_vpc,
    aws_config=aws_config,
    cluster=cluster,
    lb_controller=lb_controller,
    fastly_provider=fastly_provider,
    vpa_release=vpa_release,
)

############################################################
# Install and configure metrics-server
############################################################
metrics_server_labels = cluster_addon_labels(
    base_labels=k8s_global_labels,
    stack_info=stack_info,
    service=Services.metrics_server,
    component=Component.api,
    # Every HPA in the cluster goes blind without it, but nothing scales
    # down or sheds traffic on its own while it is gone.
    alert_tier=AlertTier.notify,
)
metrics_server_release = kubernetes.helm.v3.Release(
    f"{cluster_name}-metrics-server-helm-release",
    kubernetes.helm.v3.ReleaseArgs(
        name="metrics-server",
        chart="metrics-server",
        namespace="kube-system",
        repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
            repo="https://kubernetes-sigs.github.io/metrics-server/",
        ),
        cleanup_on_fail=True,
        max_history=10,
        skip_await=False,
        values={
            "commonLabels": metrics_server_labels,
            "podLabels": metrics_server_labels,
            "tolerations": operations_tolerations,
            # Every HPA in the cluster depends on metrics-server for resource
            # metrics. A single replica means any restart or node drain leaves
            # all HPAs blind until it comes back.
            "replicas": 2,
            "podDisruptionBudget": {
                "enabled": True,
                "minAvailable": 1,
            },
            "resources": {
                "requests": {
                    "memory": "100Mi",
                    "cpu": "25m",
                },
                "limits": {
                    "memory": "100Mi",
                },
            },
        },
    ),
    opts=ResourceOptions(
        provider=k8s_provider,
        parent=cluster,
        depends_on=[node_groups[0]],
        delete_before_replace=True,
    ),
)

############################################################
# Configure AWS Backup for EKS cluster (if enabled)
############################################################
if eks_config.get_bool("backup"):
    backup_resources = setup_eks_backup(
        cluster_name=cluster_name,
        cluster=cluster,
        aws_config=aws_config,
    )
