"""Tests for MIT Learn's Vault-backed variable description."""

import pytest

from ol_infrastructure.applications.mit_learn.vault_secrets import secret_env_names
from tests.ol_infrastructure.applications.vso_capture import templated_env_names

from .test_k8s_secrets import FIXTURE, STACKS


@pytest.mark.parametrize("stack", STACKS)
def test_secret_env_names_are_every_variable_the_stack_templates(stack):
    shape = STACKS[stack]
    assert secret_env_names(
        starrocks_mount="database-starrocks" if shape["starrocks"] else None,
    ) == templated_env_names(FIXTURE, stack)


def test_conditional_secrets_add_only_their_own_variables():
    base = secret_env_names(starrocks_mount=None)
    full = secret_env_names(starrocks_mount="database-starrocks")
    assert sorted(set(full) - set(base)) == [
        "STARROCKS_PASSWORD",
        "STARROCKS_USER",
    ]
    assert set(base) < set(full)
