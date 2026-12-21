"""Tests for azure_app_wiring, the Azure switches learn-ai and mit-learn share."""

from unittest.mock import MagicMock

import pulumi
import pytest

from ol_infrastructure.lib import azure_workload_identity
from ol_infrastructure.lib.azure_workload_identity import azure_app_wiring

IDENTITY_KEYS = {
    "AZURE_CLIENT_ID",
    "AZURE_TENANT_ID",
    "AZURE_FEDERATED_TOKEN_FILE",
    "AZURE_AUTHORITY_HOST",
    "AZURE_TOKEN_CREDENTIALS",
}
OPENAI_KEYS = {
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_VERSION",
    "AZURE_OPENAI_DEFAULT_DEPLOYMENT",
}


@pytest.fixture(autouse=True)
def _restore_pulumi_config():
    """_config replaces the process-wide config; put it back for later tests."""
    saved = pulumi.runtime.config.CONFIG.get()
    yield
    pulumi.runtime.config.CONFIG.set(saved)


@pytest.fixture
def stack_reference(monkeypatch):
    """Stand in for the openai StackReference, which needs a Pulumi engine."""
    make_reference = MagicMock()
    monkeypatch.setattr(azure_workload_identity, "make_stack_reference", make_reference)
    return make_reference


def _config(**switches: str) -> pulumi.Config:
    pulumi.runtime.set_all_config(
        {f"myapp:{key}": value for key, value in switches.items()}
    )
    return pulumi.Config("myapp")


def test_off_references_no_stack(stack_reference):
    """An environment without the openai stack must not reference it."""
    wiring = azure_app_wiring(_config(), "myapp", "QA")

    assert wiring == ({}, [], [])
    stack_reference.assert_not_called()


@pytest.mark.usefixtures("stack_reference")
def test_decision_without_openai_is_rejected():
    """The decision endpoint is unusable without the identity env and token."""
    with pytest.raises(ValueError, match="myapp:enable_azure_decision needs"):
        azure_app_wiring(_config(enable_azure_decision="true"), "myapp", "QA")


def test_openai_only(stack_reference):
    """The identity and OpenAI env, one token volume, and no decision endpoint."""
    wiring = azure_app_wiring(_config(enable_azure_openai="true"), "myapp", "QA")

    assert set(wiring.env) == IDENTITY_KEYS | OPENAI_KEYS
    assert wiring.env["AZURE_OPENAI_API_VERSION"] == "v1"
    assert wiring.env["AZURE_OPENAI_DEFAULT_DEPLOYMENT"] == "gpt-4o"
    assert len(wiring.volumes) == len(wiring.volume_mounts) == 1
    stack_reference.assert_called_once_with("ol-infrastructure-azure-openai", "QA")


@pytest.mark.usefixtures("stack_reference")
def test_decision_adds_its_endpoint():
    """The decision switch adds only OL_LLM_AZURE_DECISION_ENDPOINT."""
    wiring = azure_app_wiring(
        _config(enable_azure_openai="true", enable_azure_decision="true"),
        "myapp",
        "Production",
    )

    assert set(wiring.env) == IDENTITY_KEYS | OPENAI_KEYS | {
        "OL_LLM_AZURE_DECISION_ENDPOINT"
    }
