"""Pin the VSO resources ocw_studio's deployed program creates.

``vso_secrets_main.json`` was generated once by ``capture_stacks`` from
k8s_secrets.py as it stood on main at 2c581b0e3, before the variables were
described as data. It proves the description reproduces that file for each
stack; a difference here is a change to what deployed stacks get, so
regenerate the fixture only on purpose.
Every secret's ``restart_targets`` were added on purpose afterwards, so a rotated
value rolls the Deployments that read it.
"""

import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from ol_infrastructure.lib.pulumi_helper import StackInfo
from tests.ol_infrastructure.applications.vso_capture import (
    MountSpec,
    capture_vso_secrets,
)

FIXTURE = Path(__file__).parent / "fixtures" / "vso_secrets_main.json"
DEPLOYMENTS = [
    "ocw-studio-app",
    "ocw-studio-default-celery-worker",
    "ocw-studio-publish-celery-worker",
    "ocw-studio-batch-celery-worker",
    "ocw-studio-celery-beat",
]
STACKS = ["CI", "QA", "Production"]
MOUNTS = {"db": MountSpec("postgres-ocw-studio", "database", "<database mount>")}


def capture(module: ModuleType, stack: str) -> dict[str, Any]:
    """Call ``module.create_ocw_studio_k8s_secrets`` with ``stack``'s inputs."""
    env_suffix = stack.lower()

    def create(mounts, cache):
        names, resources = module.create_ocw_studio_k8s_secrets(
            stack_info=StackInfo(
                name=stack,
                namespace="applications.ocw_studio",
                env_suffix=env_suffix,
                env_prefix="applications",
                full_name=f"applications.ocw_studio.{stack}",
                k8s_name=env_suffix,
            ),
            ocw_studio_namespace="ocw-studio",
            k8s_global_labels={"ol.mit.edu/application": "ocw-studio"},
            vault_k8s_resources=SimpleNamespace(auth_name="ocw-studio"),
            db_config=SimpleNamespace(db_mount=mounts["db"]),
            rds_endpoint=f"ocw-studio-db-{env_suffix}.example:5432",
            redis_password="redis-password",  # pragma: allowlist secret
            redis_cache=cache,
            restart_deployment_names=DEPLOYMENTS,
        )
        return names, [], resources

    return capture_vso_secrets(
        project="ol-application-ocw-studio", stack=stack, mounts=MOUNTS, create=create
    )


def capture_stacks(module: ModuleType) -> dict[str, Any]:
    return {stack: capture(module, stack) for stack in STACKS}


@pytest.mark.parametrize("stack", STACKS)
def test_the_vso_resources_match_main_before_the_description(stack):
    # Imported here, not at module level: k8s_secrets pulls in an ElastiCache
    # helper that builds a boto3 client on import, and conftest only sets
    # AWS_REGION once collection is over.
    from ol_infrastructure.applications.ocw_studio import (  # noqa: PLC0415
        k8s_secrets,
    )

    assert capture(k8s_secrets, stack) == json.loads(FIXTURE.read_text())[stack]
