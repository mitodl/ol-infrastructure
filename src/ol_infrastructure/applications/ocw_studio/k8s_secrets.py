# ruff: noqa: PLR0913
"""Kubernetes Secrets for the deployed OCW Studio application.

The Vault-backed ones come from the description in vault_secrets.py; the Redis
credentials are a plain Secret built from the cache's address.
"""

from typing import Any

import pulumi_kubernetes as kubernetes
from pulumi import ResourceOptions

from bridge.lib.magic_numbers import DEFAULT_REDIS_PORT
from ol_infrastructure.applications.ocw_studio.vault_secrets import vault_secrets
from ol_infrastructure.components.aws.cache import OLAmazonCache
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SResources,
    OLVaultK8SSecret,
    OLVaultRestartTarget,
)
from ol_infrastructure.lib.pulumi_helper import StackInfo
from ol_infrastructure.lib.secret_env import vault_k8s_secrets


def create_ocw_studio_k8s_secrets(
    stack_info: StackInfo,
    ocw_studio_namespace: str,
    k8s_global_labels: dict[str, str],
    vault_k8s_resources: OLVaultK8SResources,
    db_config: OLVaultDatabaseBackend,
    rds_endpoint: str,
    redis_password: str,
    redis_cache: OLAmazonCache,
    restart_deployment_names: list[str],
) -> tuple[list[str], list[OLVaultK8SSecret | kubernetes.core.v1.Secret]]:
    """Create all Kubernetes secrets required by the OCW Studio application.

    :param stack_info: Information about the current Pulumi stack.
    :param ocw_studio_namespace: The Kubernetes namespace for OCW Studio resources.
    :param k8s_global_labels: Standard labels to apply to all Kubernetes resources.
    :param vault_k8s_resources: Vault Kubernetes auth backend resources.
    :param db_config: The Vault dynamic PostgreSQL database backend.
    :param rds_endpoint: ``host:port`` of the app's database.
    :param redis_password: The Redis auth token.
    :param redis_cache: The app's Redis cache.
    :param restart_deployment_names: Deployments VSO rolls when a value in any of
        these secrets changes. They read them through ``envFrom``, so a pod left
        running keeps the values it started with.
    :returns: The names of the Secrets, in the order pods list them under
        ``envFrom``, and the resources creating them.
    """
    secrets = vault_secrets(
        env_suffix=stack_info.env_suffix,
        database_mount=db_config.db_mount.path,
        database_host=rds_endpoint,
    )
    vso_args: dict[str, Any] = {
        "resource_prefix": f"ol-ocw-studio-{stack_info.env_suffix}",
        "namespace": ocw_studio_namespace,
        "labels": k8s_global_labels,
        "vaultauth": vault_k8s_resources.auth_name,
    }
    restart_targets = [
        OLVaultRestartTarget(kind="Deployment", name=name)
        for name in restart_deployment_names
    ]
    # Pods list the Redis Secret between the dynamic and static ones. Keeping
    # that order keeps every Deployment's envFrom, and so its pods, unchanged.
    dynamic = vault_k8s_secrets(
        [secret for secret in secrets if secret.kind == "dynamic"],
        restart_targets={
            secret.name: restart_targets
            for secret in secrets
            if secret.kind == "dynamic"
        },
        **vso_args,
    )

    redis_creds_secret_name = "redis-creds"  # noqa: S105  # pragma: allowlist secret
    redis_creds = kubernetes.core.v1.Secret(
        f"ocw-studio-{stack_info.env_suffix}-redis-creds",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=redis_creds_secret_name,
            namespace=ocw_studio_namespace,
            labels=k8s_global_labels,
        ),
        string_data=redis_cache.address.apply(
            lambda address: {
                "REDIS_URL": f"rediss://default:{redis_password}@{address}:{DEFAULT_REDIS_PORT}",
                "CELERY_BROKER_URL": f"rediss://default:{redis_password}@{address}:{DEFAULT_REDIS_PORT}/1?ssl_cert_reqs=required",
                "CELERY_RESULT_BACKEND": f"rediss://default:{redis_password}@{address}:{DEFAULT_REDIS_PORT}/1?ssl_cert_reqs=required",
            }
        ),
        opts=ResourceOptions(
            depends_on=[redis_cache],
            delete_before_replace=True,
        ),
    )

    static = vault_k8s_secrets(
        [secret for secret in secrets if secret.kind == "static"],
        restart_targets={
            secret.name: restart_targets
            for secret in secrets
            if secret.kind == "static"
        },
        **vso_args,
    )

    created: list[tuple[str, OLVaultK8SSecret | kubernetes.core.v1.Secret]] = [
        *dynamic,
        (redis_creds_secret_name, redis_creds),
        *static,
    ]
    return [name for name, _ in created], [resource for _, resource in created]
