"""Tests for get_app_version, the version an app reports (Sentry release, OTEL)."""

import pytest

from ol_infrastructure.lib.pulumi_helper import get_app_version

DIGEST = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for suffix in ("DOCKER_TAG", "DOCKER_SHA", "RELEASE_VERSION"):
        monkeypatch.delenv(f"MYAPP_{suffix}", raising=False)


def test_release_workflow_reports_the_release_not_the_digest(monkeypatch):
    """QA and Production deploy by digest; the version is the release."""
    monkeypatch.setenv("MYAPP_DOCKER_SHA", DIGEST)
    monkeypatch.setenv("MYAPP_RELEASE_VERSION", "2026.12.21.1")

    assert get_app_version("MYAPP") == "2026.12.21.1"


def test_without_a_release_the_image_ref_is_the_version(monkeypatch):
    """CI and the legacy pipelines set no release version."""
    monkeypatch.setenv("MYAPP_DOCKER_TAG", "v0.89.4")

    assert get_app_version("MYAPP") == "v0.89.4"


def test_the_image_ref_checks_still_run(monkeypatch):
    """A release version does not excuse a missing image ref."""
    monkeypatch.setenv("MYAPP_RELEASE_VERSION", "2026.12.21.1")

    with pytest.raises(OSError, match="must be set"):
        get_app_version("MYAPP")
