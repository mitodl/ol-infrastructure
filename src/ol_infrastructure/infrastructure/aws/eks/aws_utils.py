# ruff: noqa: E501, PLR0913
"""Pulumi components for configuring AWS integrations into EKS."""

import json

import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
from pulumi import Output, ResourceOptions

from ol_infrastructure.components.aws.eks import OLEKSTrustRole, OLEKSTrustRoleConfig
from ol_infrastructure.lib.aws.eks_helper import irsa_service_account_annotations
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION
from ol_infrastructure.lib.k8s_crds import adopt_helm_chart_crds
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Component,
    Services,
    cluster_addon_labels,
)
from ol_infrastructure.lib.pulumi_helper import StackInfo

# How long the node termination handler waits for a drain to finish before giving
# up. The node group termination lifecycle hooks in __main__.py are sized from
# this, so the instance stays up for the whole drain.
NTH_NODE_TERMINATION_GRACE_PERIOD_SECONDS = 120


def setup_aws_integrations(
    aws_account,
    cluster_name,
    cluster,
    aws_config,
    k8s_global_labels,
    k8s_provider,
    operations_tolerations,
    target_vpc,
    node_groups,
    versions,
    cert_manager,
    stack_info: StackInfo,
    network_perimeter_policy_arn: Output[str],
):
    """
    Set up AWS integrations for EKS.

    This includes the AWS Load Balancer Controller and the AWS Node Termination Handler.

    :param network_perimeter_policy_arn: The cluster's network perimeter policy.
    """
    lb_controller_labels = cluster_addon_labels(
        base_labels=k8s_global_labels,
        stack_info=stack_info,
        service=Services.aws_load_balancer_controller,
        component=Component.controller,
        # Its mservice/mtargetgroupbinding webhooks are failurePolicy: Fail with
        # no namespace selector, so losing the last replica blocks Service and
        # TargetGroupBinding admission cluster-wide -- and a replacement cannot
        # cold start to fix it.
        alert_tier=AlertTier.page,
    )
    node_termination_labels = cluster_addon_labels(
        base_labels=k8s_global_labels,
        stack_info=stack_info,
        service=Services.aws_node_termination_handler,
        component=Component.agent,
        # Losing it means spot reclaims and ASG lifecycle events stop draining
        # gracefully; workloads restart harder, nothing goes dark.
        alert_tier=AlertTier.notify,
    )
    ############################################################
    # Install and configure AWS Load Balancer Controller
    ############################################################
    # Ref: https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/deploy/installation/
    # Ref: https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/v3.7.0/docs/install/iam_policy.json
    # Renovate bumps the chart, not this policy: diff it against the new
    # release's iam_policy.json on every controller upgrade.

    aws_load_balancer_controller_policy_document = {
        "Version": IAM_POLICY_VERSION,
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["iam:CreateServiceLinkedRole"],
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "iam:AWSServiceName": "elasticloadbalancing.amazonaws.com"
                    }
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "ec2:DescribeAccountAttributes",
                    "ec2:DescribeAddresses",
                    "ec2:DescribeAvailabilityZones",
                    "ec2:DescribeInternetGateways",
                    "ec2:DescribeVpcs",
                    "ec2:DescribeVpcPeeringConnections",
                    "ec2:DescribeSubnets",
                    "ec2:DescribeSecurityGroups",
                    "ec2:DescribeInstances",
                    "ec2:DescribeNetworkInterfaces",
                    "ec2:DescribeTags",
                    "ec2:GetCoipPoolUsage",
                    "ec2:DescribeCoipPools",
                    "ec2:GetSecurityGroupsForVpc",
                    "ec2:ValidateSecurityGroupQuotasForInterface",
                    "ec2:DescribeIpamPools",
                    "ec2:DescribeRouteTables",
                    "elasticloadbalancing:DescribeLoadBalancers",
                    "elasticloadbalancing:DescribeLoadBalancerAttributes",
                    "elasticloadbalancing:DescribeListeners",
                    "elasticloadbalancing:DescribeListenerCertificates",
                    "elasticloadbalancing:DescribeSSLPolicies",
                    "elasticloadbalancing:DescribeRules",
                    "elasticloadbalancing:DescribeTargetGroups",
                    "elasticloadbalancing:DescribeTargetGroupAttributes",
                    "elasticloadbalancing:DescribeTargetHealth",
                    "elasticloadbalancing:DescribeTags",
                    "elasticloadbalancing:DescribeTrustStores",
                    "elasticloadbalancing:DescribeListenerAttributes",
                    "elasticloadbalancing:DescribeCapacityReservation",
                ],
                "Resource": "*",
            },
            {
                "Effect": "Allow",
                "Action": [
                    "cognito-idp:DescribeUserPoolClient",
                    "acm:ListCertificates",
                    "acm:DescribeCertificate",
                    "iam:ListServerCertificates",
                    "iam:GetServerCertificate",
                    "waf-regional:GetWebACL",
                    "waf-regional:GetWebACLForResource",
                    "waf-regional:AssociateWebACL",
                    "waf-regional:DisassociateWebACL",
                    "wafv2:GetWebACL",
                    "wafv2:GetWebACLForResource",
                    "wafv2:AssociateWebACL",
                    "wafv2:DisassociateWebACL",
                    "shield:GetSubscriptionState",
                    "shield:DescribeProtection",
                    "shield:CreateProtection",
                    "shield:DeleteProtection",
                ],
                "Resource": "*",
            },
            {
                "Effect": "Allow",
                "Action": [
                    "ec2:AuthorizeSecurityGroupIngress",
                    "ec2:RevokeSecurityGroupIngress",
                ],
                "Resource": "*",
            },
            {"Effect": "Allow", "Action": ["ec2:CreateSecurityGroup"], "Resource": "*"},
            {
                "Effect": "Allow",
                "Action": ["ec2:CreateTags"],
                "Resource": "arn:aws:ec2:*:*:security-group/*",
                "Condition": {
                    "StringEquals": {"ec2:CreateAction": "CreateSecurityGroup"},
                    "Null": {"aws:RequestTag/elbv2.k8s.aws/cluster": "false"},
                },
            },
            {
                "Effect": "Allow",
                "Action": ["ec2:CreateTags", "ec2:DeleteTags"],
                "Resource": "arn:aws:ec2:*:*:security-group/*",
                "Condition": {
                    "Null": {
                        "aws:RequestTag/elbv2.k8s.aws/cluster": "true",
                        "aws:ResourceTag/elbv2.k8s.aws/cluster": "false",
                    }
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "ec2:AuthorizeSecurityGroupIngress",
                    "ec2:RevokeSecurityGroupIngress",
                    "ec2:DeleteSecurityGroup",
                ],
                "Resource": "*",
                "Condition": {
                    "Null": {"aws:ResourceTag/elbv2.k8s.aws/cluster": "false"}
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:CreateLoadBalancer",
                    "elasticloadbalancing:CreateTargetGroup",
                ],
                "Resource": "*",
                "Condition": {
                    "Null": {"aws:RequestTag/elbv2.k8s.aws/cluster": "false"}
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:CreateListener",
                    "elasticloadbalancing:DeleteListener",
                    "elasticloadbalancing:CreateRule",
                    "elasticloadbalancing:DeleteRule",
                ],
                "Resource": "*",
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:AddTags",
                    "elasticloadbalancing:RemoveTags",
                ],
                "Resource": [
                    "arn:aws:elasticloadbalancing:*:*:targetgroup/*/*",
                    "arn:aws:elasticloadbalancing:*:*:loadbalancer/net/*/*",
                    "arn:aws:elasticloadbalancing:*:*:loadbalancer/app/*/*",
                ],
                "Condition": {
                    "Null": {
                        "aws:RequestTag/elbv2.k8s.aws/cluster": "true",
                        "aws:ResourceTag/elbv2.k8s.aws/cluster": "false",
                    }
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:AddTags",
                    "elasticloadbalancing:RemoveTags",
                ],
                "Resource": [
                    "arn:aws:elasticloadbalancing:*:*:listener/net/*/*/*",
                    "arn:aws:elasticloadbalancing:*:*:listener/app/*/*/*",
                    "arn:aws:elasticloadbalancing:*:*:listener-rule/net/*/*/*",
                    "arn:aws:elasticloadbalancing:*:*:listener-rule/app/*/*/*",
                ],
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:ModifyLoadBalancerAttributes",
                    "elasticloadbalancing:SetIpAddressType",
                    "elasticloadbalancing:SetSecurityGroups",
                    "elasticloadbalancing:SetSubnets",
                    "elasticloadbalancing:DeleteLoadBalancer",
                    "elasticloadbalancing:ModifyTargetGroup",
                    "elasticloadbalancing:ModifyTargetGroupAttributes",
                    "elasticloadbalancing:DeleteTargetGroup",
                    "elasticloadbalancing:ModifyListenerAttributes",
                    "elasticloadbalancing:ModifyCapacityReservation",
                    "elasticloadbalancing:ModifyIpPools",
                ],
                "Resource": "*",
                "Condition": {
                    "Null": {"aws:ResourceTag/elbv2.k8s.aws/cluster": "false"}
                },
            },
            {
                "Effect": "Allow",
                "Action": ["elasticloadbalancing:AddTags"],
                "Resource": [
                    "arn:aws:elasticloadbalancing:*:*:targetgroup/*/*",
                    "arn:aws:elasticloadbalancing:*:*:loadbalancer/net/*/*",
                    "arn:aws:elasticloadbalancing:*:*:loadbalancer/app/*/*",
                ],
                "Condition": {
                    "StringEquals": {
                        "elasticloadbalancing:CreateAction": [
                            "CreateTargetGroup",
                            "CreateLoadBalancer",
                        ]
                    },
                    "Null": {"aws:RequestTag/elbv2.k8s.aws/cluster": "false"},
                },
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:RegisterTargets",
                    "elasticloadbalancing:DeregisterTargets",
                ],
                "Resource": "arn:aws:elasticloadbalancing:*:*:targetgroup/*/*",
            },
            {
                "Effect": "Allow",
                "Action": [
                    "elasticloadbalancing:SetWebAcl",
                    "elasticloadbalancing:ModifyListener",
                    "elasticloadbalancing:AddListenerCertificates",
                    "elasticloadbalancing:RemoveListenerCertificates",
                    "elasticloadbalancing:ModifyRule",
                    "elasticloadbalancing:SetRulePriorities",
                ],
                "Resource": "*",
            },
        ],
    }

    aws_lb_controller_service_account_name = "aws-load-balancer-controller"

    aws_load_balancer_controller_role_config = OLEKSTrustRoleConfig(
        account_id=aws_account.account_id,
        cluster_name=cluster_name,
        cluster_identities=cluster.eks_cluster.identities,
        description="Trust role for allowing the AWS Load Balancer Controller to manage ALBs/NLBs.",
        policy_operator="StringEquals",
        role_name=aws_lb_controller_service_account_name,
        service_account_identifier="system:serviceaccount:kube-system:aws-load-balancer-controller",
        network_perimeter_policy_arn=network_perimeter_policy_arn,
        tags=aws_config.tags,
    )
    aws_load_balancer_controller_role = OLEKSTrustRole(
        f"{cluster_name}-aws-load-balancer-controller-trust-role",
        role_config=aws_load_balancer_controller_role_config,
        opts=ResourceOptions(parent=cluster, depends_on=cluster),
    )

    kubernetes.core.v1.ServiceAccount(
        "aws-lb-controller-service-account",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=aws_lb_controller_service_account_name,
            namespace="kube-system",
            labels=k8s_global_labels,
            annotations=irsa_service_account_annotations(
                aws_load_balancer_controller_role.role.arn
            ),
        ),
        automount_service_account_token=True,
        opts=ResourceOptions(
            provider=k8s_provider,
            parent=cluster,
            depends_on=[
                cluster,
            ],
        ),
    )

    aws_load_balancer_controller_policy = aws.iam.Policy(
        f"{cluster_name}-aws-load-balancer-controller-policy",
        name=f"{cluster_name}-aws-load-balancer-controller-policy",
        path=f"/ol-infrastructure/eks/{cluster_name}/",
        policy=json.dumps(
            aws_load_balancer_controller_policy_document,
        ),
        opts=ResourceOptions(
            parent=aws_load_balancer_controller_role, depends_on=cluster
        ),
    )
    aws.iam.RolePolicyAttachment(
        f"{cluster_name}-aws-load-balancer-controller-attachment",
        policy_arn=aws_load_balancer_controller_policy.arn,
        role=aws_load_balancer_controller_role.role.id,
        opts=ResourceOptions(parent=aws_load_balancer_controller_role),
    )

    # The chart ships crds/crds.yaml and crds/gateway-crds.yaml, which Helm only
    # writes on install, so they froze at whatever chart version first landed on
    # each cluster while AWS_LOAD_BALANCER_CONTROLLER_CHART was upgraded repeatedly.
    #
    # Unlike the other charts with this bug, TargetGroupBinding is written by the
    # controller itself rather than by this repo, and the frozen schema is missing
    # spec.targetGroupProtocol plus the whole status.conditions[] block. A
    # controller writing status.conditions against a schema that has no such
    # property gets it pruned, which quietly removes the health signal the newer
    # controller reports -- closer to active degradation than a latent trap.
    lb_controller_crds = adopt_helm_chart_crds(
        f"{cluster_name}-aws-load-balancer-controller-crds",
        kubeconfig=cluster.kubeconfig,
        repo="https://aws.github.io/eks-charts",
        chart="aws-load-balancer-controller",
        version=versions["AWS_LOAD_BALANCER_CONTROLLER_CHART"],
        opts=ResourceOptions(parent=cluster, depends_on=[cluster]),
    )

    lb_controller = kubernetes.helm.v3.Release(
        f"{cluster_name}-aws-load-balancer-controller-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            name="aws-load-balancer-controller",
            chart="aws-load-balancer-controller",
            version=versions["AWS_LOAD_BALANCER_CONTROLLER_CHART"],
            namespace="kube-system",
            cleanup_on_fail=True,
            max_history=10,
            timeout=600,
            # The CRDs are applied above as their own Pulumi resource. Helm would
            # only write them on a fresh install anyway, which is the bug.
            skip_crds=True,
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://aws.github.io/eks-charts",
            ),
            values={
                "clusterName": cluster_name,
                "enableCertManager": True,
                "keepTLSSecret": False,
                "serviceAccount": {
                    "create": False,
                    "name": aws_lb_controller_service_account_name,
                    "annotations": irsa_service_account_annotations(
                        aws_load_balancer_controller_role.role.arn
                    ),
                },
                "vpcId": target_vpc["id"],
                "region": aws.get_region().name,
                "podLabels": lb_controller_labels,
                "additionalLabels": lb_controller_labels,
                "tolerations": operations_tolerations,
                # Sized for the cold-start Pod informer sync, not steady state.
                # The controller builds a cluster-wide Pod cache (the "podInfo
                # repo") for readiness gates and IP targets, so startup has to
                # decode a LIST of every pod in the cluster before the cache is
                # trimmed. Trimming keeps steady state cheap -- 66Mi at 4.2k pods
                # in data-production vs ~30Mi at ~120 elsewhere -- but the
                # transient during that first LIST is what blew the old 128Mi
                # ceiling, killing the container one second in at "starting
                # podInfo repo". Only cold starts failed, so the pod that synced
                # before a dagster burst survived while every replacement
                # CrashLooped, leaving the deployment one replica deep for days.
                # That matters because mservice/mtargetgroupbinding are
                # failurePolicy: Fail with no namespace selector: losing the last
                # replica blocks Service and TargetGroupBinding admission
                # cluster-wide, and a replacement cannot cold start to fix it.
                "resources": {
                    "requests": {
                        "cpu": "25m",
                        "memory": "256Mi",
                    },
                    "limits": {
                        "memory": "1Gi",
                    },
                },
                # Soft limit ~90% of limits.memory so the Go runtime collects
                # hard through the initial LIST instead of the cgroup OOMKiller
                # winning. This chart takes env as a map, not a list.
                "env": {
                    "GOMEMLIMIT": "900MiB",
                },
            },
            skip_await=False,
        ),
        opts=ResourceOptions(
            provider=k8s_provider,
            parent=cluster,
            depends_on=[
                cluster,
                *node_groups,
                cert_manager,
                lb_controller_crds,
                aws_load_balancer_controller_role,
                aws_load_balancer_controller_policy,
            ],
            delete_before_replace=True,
        ),
    )

    ############################################################
    # Install AWS Node Termination Handler
    ############################################################
    # Ref: https://github.com/aws/aws-node-termination-handler/blob/v1.25.2/config/helm/aws-node-termination-handler/values.yaml
    kubernetes.helm.v3.Release(
        f"{cluster_name}-aws-node-termination-handler-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            name="aws-node-termination-handler",
            chart="oci://public.ecr.aws/aws-ec2/helm/aws-node-termination-handler",
            version=versions["AWS_NODE_TERMINATION_HANDLER_CHART"],
            namespace="kube-system",
            cleanup_on_fail=True,
            max_history=10,
            skip_await=True,
            values={
                "podLabels": node_termination_labels,
                "customLabels": node_termination_labels,
                "serviceAccount": {
                    "labels": k8s_global_labels,
                },
                "targetNodeOs": "linux",
                "enableProbesServer": True,
                "enableSqsTerminationDraining": False,
                "enableSpotInterruptionDraining": True,
                "enableASGLifecycleDraining": True,
                "enableScheduledEventDraining": True,
                # Ignore rebalance recommendations. Draining on them is meant for
                # ASGs that replace the instance on rebalance, and Karpenter nodes
                # aren't in one. In Production, rebalance drains outnumbered real
                # spot interruptions 431 to 142 over 14 days, and a drain blocked
                # by a PDB retries every 5 s until the node goes away (one handler
                # pod logged ~16k rejections in that window). Cordon-only is no
                # better: it leaves the node unschedulable with no replacement,
                # which is why Karpenter's interruption queue omits rebalance
                # events (src/ol_infrastructure/substructure/aws/eks/karpenter.py).
                # Spot interruption notices are still drained here and by
                # Karpenter.
                "enableRebalanceMonitoring": False,
                "enableRebalanceDraining": False,
                "emitKubernetesEvents": True,
                "nodeTerminationGracePeriod": NTH_NODE_TERMINATION_GRACE_PERIOD_SECONDS,
                "podTerminationGracePeriod": 30,
                # 24Mi (set in #3560, never revisited) is fine for idle
                # steady-state -- 5 of 6 daemonset pods are healthy at
                # exactly this limit. It's only insufficient while actively
                # processing a real interruption/rebalance event
                # (draining/cordoning the node, talking to the API server),
                # and the pod re-discovers the same pending event via IMDS
                # on every restart, so an undersized limit here means a
                # crash loop that never clears on its own until the node is
                # replaced. Burstable rather than Guaranteed: keep the
                # request at the real idle footprint (cheap across every
                # node, since this is a daemonset) and only raise the limit
                # to cover the occasional burst.
                "resources": {
                    "requests": {
                        "cpu": "50m",
                        "memory": "24Mi",
                    },
                    "limits": {
                        "cpu": "50m",
                        "memory": "64Mi",
                    },
                },
            },
        ),
        opts=ResourceOptions(
            provider=k8s_provider,
            parent=cluster,
            delete_before_replace=True,
            depends_on=[*node_groups],
        ),
    )

    return lb_controller
