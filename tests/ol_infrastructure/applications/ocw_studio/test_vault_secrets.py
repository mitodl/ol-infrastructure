"""Tests for OCW Studio's Vault-backed variable description."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from ol_infrastructure.applications.ocw_studio.vault_secrets import (
    APP_SECRET,
    secret_env_names,
    vault_secrets,
)
from ol_infrastructure.lib.secret_env import secret_named
from tests.ol_infrastructure.applications.vso_capture import templated_env_names

from .test_k8s_secrets import FIXTURE, STACKS

SOPS_DIR = Path(__file__).parents[4] / "src/bridge/secrets/ocw_studio"
# The key the deployed program adds beside the sops file's before writing Vault.
PROGRAM_ADDED_KEYS = {("sentry_dsn",)}


@pytest.mark.parametrize("stack", STACKS)
def test_secret_env_names_are_every_variable_the_stack_templates(stack):
    assert secret_env_names() == templated_env_names(FIXTURE, stack)


def key_paths(node: dict[str, Any], prefix: tuple[str, ...] = ()) -> Iterator[tuple]:
    for key, value in node.items():
        if isinstance(value, dict):
            yield from key_paths(value, (*prefix, key))
        else:
            yield (*prefix, key)


def sops_key_paths(env: str) -> set[tuple]:
    # sops encrypts values and leaves keys readable, so the file's key paths are
    # what the program writes to secret-ocw-studio/collected for that stack.
    data = yaml.safe_load((SOPS_DIR / f"ocw_studio.{env}.yaml").read_text())
    return set(key_paths(data["collected_secrets"]))


@pytest.mark.parametrize("env", ["ci", "qa", "production"])
def test_the_collected_secret_describes_exactly_what_each_stack_writes(env):
    # VSO fails to render the whole Secret when a mapped nested key is missing.
    collected = secret_named(
        vault_secrets(env_suffix=env, database_mount="", database_host=""),
        APP_SECRET,
    )
    assert set(collected.env.values()) == sops_key_paths(env) | PROGRAM_ADDED_KEYS
