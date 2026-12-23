"""Common components for deploying applications to EKS."""

import json
from pathlib import Path
from typing import Any

import pulumi_kubernetes as kubernetes
from pulumi import ComponentResource, Config, Output, ResourceOptions
from pulumi_aws import get_caller_identity, iam
from pulumi_vault import Policy
from pulumi_vault import kubernetes as vault_kubernetes
from pydantic import BaseModel, model_validator

from ol_infrastructure.components.aws.eks import OLEKSTrustRole, OLEKSTrustRoleConfig
from ol_infrastructure.components.services.vault import (
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
)
from ol_infrastructure.lib.aws.eks_helper import irsa_service_account_annotations
from ol_infrastructure.lib.aws.iam_helper import lint_iam_policy
from ol_infrastructure.lib.ol_types import AWSBase, K8sGlobalLabels
from ol_infrastructure.lib.pulumi_helper import StackInfo, parse_stack


class OLEKSAuthBindingConfig(BaseModel):
    """Configuration for EKS application services.

    This component is intended to simplify the deployment of applications on EKS that
    interact with AWS services and Vault. It will provision the required IAM and Vault
    policies and roles to allow the application to authenticate with both AWS (via IRSA)
    and Vault (via Kubernetes service account).
    """

    application_name: str
    namespace: str
    stack_info: StackInfo
    aws_config: AWSBase
    # An Output when the policy names a resource created in the same stack; it is
    # linted once the Output resolves.
    iam_policy_document: dict[str, Any] | Output[dict[str, Any]] | None = None
    vault_policy_path: Path | None = None
    vault_policy_text: str | None = None
    cluster_name: str | Output[str]
    # From cluster stack reference
    cluster_identities: Output[Any]
    vault_auth_endpoint: Output[str]
    # Name(s) of the k8s service account(s) that will be used for IRSA
    # Can be a single string or a list of strings
    irsa_service_account_name: str | list[str]
    # Name(s) of the k8s service account(s) used for vault secret sync
    # Can be a single string or a list of strings
    vault_sync_service_account_names: str | list[str] = "vault-secrets"
    # Labels to apply to k8s resources created by the component
    k8s_labels: K8sGlobalLabels
    # Optional parliament config for IAM policy linting
    parliament_config: dict[str, Any] | None = None
    # When True, create the K8s ServiceAccount object(s) for irsa_service_account_name
    # with the eks.amazonaws.com/role-arn annotation so pods can reference them.
    # Set to False (default) when the ServiceAccount is managed externally (e.g. by
    # Helm) or already exists in the cluster.
    create_irsa_service_account: bool = False
    # Maximum STS session duration for the IRSA role (seconds).
    # AWS default is 3600 (1 hour); maximum allowed by AWS is 43200 (12 hours).
    # Increase this for deployments that run long pipeline jobs (e.g. bulk S3 loads)
    # that would otherwise hit ExpiredToken after 1 hour.
    irsa_max_session_duration: int = 3600

    @model_validator(mode="after")
    def validate_vault_policy(self):
        """Ensure exactly one of vault_policy_path or vault_policy_text is provided."""
        if self.vault_policy_path is None and self.vault_policy_text is None:
            msg = "Either vault_policy_path or vault_policy_text must be provided"
            raise ValueError(msg)
        if self.vault_policy_path is not None and self.vault_policy_text is not None:
            msg = "Only one of vault_policy_path or vault_policy_text can be provided"
            raise ValueError(msg)
        return self

    class Config:
        """Pydantic model configuration."""

        arbitrary_types_allowed = True


class OLEKSAuthBinding(ComponentResource):
    """A component for deploying applications to EKS."""

    irsa_role: iam.Role
    iam_policy: iam.Policy | None
    vault_policy: Policy
    vault_k8s_resources: OLVaultK8SResources
    irsa_service_accounts: list[kubernetes.core.v1.ServiceAccount]

    def __init__(
        self,
        config: OLEKSAuthBindingConfig,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the EKS application component.

        :param config: The configuration for the application.
        :param opts: The Pulumi resource options.
        """
        super().__init__(
            "ol:infrastructure:aws:eks:OLEKSApplication",
            config.application_name,
            {},
            opts,
        )
        stack_info = parse_stack()
        aws_account = get_caller_identity()

        # Only create IAM policy if iam_policy_document is provided
        if config.iam_policy_document is not None:
            self.iam_policy = iam.Policy(
                f"{config.application_name}-policy-{config.stack_info.env_suffix}",
                name=f"{config.application_name}-policy-{config.stack_info.env_suffix}",
                path=f"/ol-data/{config.application_name}-policy-{config.stack_info.env_suffix}/",
                policy=Output.from_input(config.iam_policy_document).apply(
                    lambda document: json.dumps(
                        lint_iam_policy(
                            document, parliament_config=config.parliament_config
                        )
                    )
                ),
                description=(
                    f"Policy for granting access for {config.application_name} to AWS"
                    " resources"
                ),
                opts=ResourceOptions(parent=self),
            )
        else:
            self.iam_policy = None

        self.trust_role = OLEKSTrustRole(
            f"{config.application_name}-irsa-trust-role-{config.stack_info.env_suffix}",
            role_config=OLEKSTrustRoleConfig(
                account_id=aws_account.account_id,
                cluster_name=config.cluster_name,
                cluster_identities=config.cluster_identities,
                description=(
                    f"Trust role for {config.application_name} k8s service account"
                ),
                policy_operator="StringEquals",
                role_name=config.application_name,
                service_account_name=config.irsa_service_account_name,
                service_account_namespace=config.namespace,
                max_session_duration=config.irsa_max_session_duration,
                tags=config.aws_config.tags,
            ),
            opts=ResourceOptions(parent=self),
        )

        # Only attach IAM policy if it was created
        if self.iam_policy is not None:
            iam.RolePolicyAttachment(
                f"{config.application_name}-irsa-policy-attach-{config.stack_info.env_suffix}",
                policy_arn=self.iam_policy.arn,
                role=self.trust_role.role.name,
                opts=ResourceOptions(parent=self),
            )
        self.irsa_role = self.trust_role.role

        if config.create_irsa_service_account:
            sa_names = (
                [config.irsa_service_account_name]
                if isinstance(config.irsa_service_account_name, str)
                else config.irsa_service_account_name
            )
            self.irsa_service_accounts = [
                kubernetes.core.v1.ServiceAccount(
                    f"{config.application_name}-{sa_name}-irsa-service-account",
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        name=sa_name,
                        namespace=config.namespace,
                        labels=config.k8s_labels.model_dump(),
                        annotations=irsa_service_account_annotations(
                            self.irsa_role.arn
                        ),
                    ),
                    opts=ResourceOptions(parent=self),
                )
                for sa_name in sa_names
            ]
        else:
            self.irsa_service_accounts = []

        # Read Vault policy from file or use provided text
        vault_policy_text = (
            config.vault_policy_path.read_text()
            if config.vault_policy_path
            else config.vault_policy_text
        )

        self.vault_policy = Policy(
            f"{config.application_name}-server-vault-policy",
            name=f"{config.application_name}-server",
            policy=vault_policy_text,
            opts=ResourceOptions(parent=self),
        )

        # Convert service account names to list if it's a single string
        service_account_names = (
            [config.vault_sync_service_account_names]
            if isinstance(config.vault_sync_service_account_names, str)
            else config.vault_sync_service_account_names
        )

        k8s_auth_backend_role = vault_kubernetes.AuthBackendRole(
            f"{config.application_name}-k8s-vault-auth-backend-role-{config.stack_info.env_suffix}",
            role_name=config.application_name,
            backend=config.vault_auth_endpoint,
            bound_service_account_names=service_account_names,
            bound_service_account_namespaces=[config.namespace],
            token_policies=[self.vault_policy.name],
            opts=ResourceOptions(parent=self),
        )

        vault_k8s_resources_config = OLVaultK8SResourcesConfig(
            application_name=config.application_name,
            namespace=config.namespace,
            labels=config.k8s_labels.model_dump(),
            vault_address=Config("vault").get("address")
            or f"https://vault-{stack_info.env_suffix}.odl.mit.edu",
            vault_auth_endpoint=config.vault_auth_endpoint,
            vault_auth_role_name=k8s_auth_backend_role.role_name,
        )
        self.vault_k8s_resources = OLVaultK8SResources(
            resource_config=vault_k8s_resources_config,
            opts=ResourceOptions(
                delete_before_replace=True,
                depends_on=[k8s_auth_backend_role],
                parent=self,
            ),
        )

        self.register_outputs(
            {
                "iam_policy": self.iam_policy,
                "irsa_role": self.irsa_role,
                "irsa_service_accounts": self.irsa_service_accounts,
                "vault_policy": self.vault_policy,
                "vault_k8s_auth_role": k8s_auth_backend_role,
                "vault_k8s_resources": self.vault_k8s_resources,
            }
        )
