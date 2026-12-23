"""CloudNativePG operator and shared PostgreSQL cluster for local-dev."""

from collections.abc import Callable
from dataclasses import dataclass

import pulumi_kubernetes as k8s
from pulumi import ResourceOptions


@dataclass
class DatabaseResources:
    cnpg_release: k8s.helm.v3.Release
    credentials: k8s.core.v1.Secret
    cluster: k8s.apiextensions.CustomResource
    """The CNPG Cluster CR — pass as a dependency to workloads that need Postgres."""


def create_database(
    _k8s: Callable[..., ResourceOptions],
    local_infra_ns: k8s.core.v1.Namespace,
    cnpg_version: str,
    postgres_version: str,
    *,
    memory_limit: str,
    max_connections: int,
) -> DatabaseResources:
    """Deploy the CloudNativePG operator and a shared PostgreSQL cluster.

    A single CNPG cluster hosts all app databases.  A fixed-password credential
    Secret is used so app DATABASE_URLs are predictable and don't require reading
    a CNPG-generated random password at deploy time.
    """
    cnpg_release = k8s.helm.v3.Release(
        "cnpg-operator",
        k8s.helm.v3.ReleaseArgs(
            name="cnpg",
            chart="cloudnative-pg",
            version=cnpg_version,
            namespace="local-infra",
            repository_opts=k8s.helm.v3.RepositoryOptsArgs(
                repo="https://cloudnative-pg.github.io/charts",
            ),
            cleanup_on_fail=True,
            timeout=600,
            values={
                "replicaCount": 1,
                "resources": {
                    "limits": {"memory": "256Mi"},
                },
            },
        ),
        opts=_k8s(parent=local_infra_ns),
    )

    credentials = k8s.core.v1.Secret(
        "pg-credentials",
        metadata={"name": "pg-app-credentials", "namespace": "local-infra"},
        string_data={
            "username": "app",
            "password": "localdev",  # pragma: allowlist secret
        },
        opts=_k8s(parent=local_infra_ns),
    )

    cluster = k8s.apiextensions.CustomResource(
        "local-pg-cluster",
        api_version="postgresql.cnpg.io/v1",
        kind="Cluster",
        metadata={
            "name": "local-pg",
            "namespace": "local-infra",
        },
        spec={
            "instances": 1,
            "imageName": f"ghcr.io/cloudnative-pg/postgresql:{postgres_version}",
            "storage": {"size": "10Gi"},
            "bootstrap": {
                "initdb": {
                    "database": "app",
                    "owner": "app",
                    "secret": {"name": "pg-app-credentials"},
                    # Deliberately not extended for optional apps. This block
                    # only runs when initdb bootstraps an empty data directory,
                    # so adding a database here would do nothing for anyone who
                    # already has a cluster -- while still producing a spec diff
                    # against an immutable initdb section. Apps added after this
                    # point create their own databases from an init container
                    # (see local-dev/apps/ocw-studio/deployment.yaml).
                    "postInitSQL": [
                        # Django test runners (and pytest-django) create and
                        # drop a throwaway test database, which requires the
                        # app role to have the CREATEDB privilege.
                        "ALTER ROLE app CREATEDB;",
                        "CREATE DATABASE mitlearn OWNER app;",
                        "CREATE DATABASE learnai OWNER app;",
                        "CREATE DATABASE mitxonline OWNER app;",
                        "CREATE DATABASE odlvideo OWNER app;",
                        "CREATE DATABASE keycloak OWNER app;",
                        "CREATE DATABASE litellm OWNER app;",
                    ],
                }
            },
            "postgresql": {
                "parameters": {"max_connections": str(max_connections)},
            },
            # The shared cluster every local app's database lives in, Keycloak's
            # included; a CPU request for the same reason as Keycloak's own
            # (identity_core.py).
            "resources": {
                "requests": {"cpu": "250m"},
                "limits": {"memory": memory_limit},
            },
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[cnpg_release, credentials]),
    )

    return DatabaseResources(
        cnpg_release=cnpg_release,
        credentials=credentials,
        cluster=cluster,
    )
