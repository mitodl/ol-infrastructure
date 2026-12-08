"""Tests for OCW Studio's Vault-backed variable description."""

import json

import pytest

from ol_infrastructure.applications.ocw_studio.vault_secrets import secret_env_names

from .test_k8s_secrets import FIXTURE, STACKS


@pytest.mark.parametrize("stack", STACKS)
def test_secret_env_names_are_every_variable_the_stack_templates(stack):
    templated = [
        name
        for config in json.loads(FIXTURE.read_text())[stack]["vso_secrets"]
        for name, _ in config["templates"]
    ]
    assert secret_env_names() == templated
