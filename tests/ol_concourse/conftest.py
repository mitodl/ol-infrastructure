"""Shared fixtures for the Concourse pipeline tests.

``legacy_app``: a legacy (release-candidate/release-branch) app for tests of the
legacy shape.

Every app in ``bridge.settings.apps.APPS`` runs the release-resource workflow
since mit-learn flipped, so no real app builds ``_build_legacy_app_pipeline``
any more. The tests that check what the legacy shape does *not* get (no release
issue, no gate, no abandon job, no supersede step) still need one, so this
re-registers mit-learn with ``release_resource_workflow`` off for the length of
a test. mit-learn keeps its real Pulumi project and pipeline params, so the
generated pipeline is the one it had before the flip.
"""

import dataclasses

import pytest

from bridge.settings import apps

LEGACY_APP = "mit-learn"


@pytest.fixture
def legacy_app(monkeypatch: pytest.MonkeyPatch) -> str:
    """Register LEGACY_APP as a legacy app for one test and return its name."""
    monkeypatch.setitem(
        apps.APPS,
        LEGACY_APP,
        dataclasses.replace(apps.APPS[LEGACY_APP], release_resource_workflow=False),
    )
    return LEGACY_APP
