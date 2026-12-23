"""The `production/*` tag ruleset: who may write a Production tag, and on which repos.

A Production tag authorizes a stable API-client publish, so the ruleset has to
exist on every repo whose releases write one, and let only ol-release-bot (and
org owners, for a hand-made recovery) through.
"""

import asyncio
from typing import Any

import pulumi
import pulumi_github as github
import pytest

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from bridge.settings import apps
from bridge.settings.apps import (
    APPS,
    PRODUCTION_TAG_PREFIX,
    RELEASE_BOT_APP_ID,
    github_repo,
    release_resource_workflow,
    release_workflow_repos,
)
from ol_infrastructure.saas.github.repositories import archetypes, rulesets
from tests.ol_infrastructure.recording_mocks import RecordingMocks


def _build(repo: dict[str, Any]) -> dict[str, pulumi.runtime.MockResourceArgs]:
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        repository = github.Repository(f"mitodl-repo-{repo['name']}", name=repo["name"])
        rulesets.build_production_tags(repo, repository)

    register()
    return {
        args.name: args
        for args in recording.resources
        if args.typ == "github:index/repositoryRuleset:RepositoryRuleset"
    }


def _ruleset(name: str) -> dict[str, Any]:
    (args,) = _build({"name": name}).values()
    return args.inputs


@pytest.mark.parametrize("app", [app for app in APPS if release_resource_workflow(app)])
def test_every_repo_that_writes_production_tags_protects_them(app):
    name = github_repo(app).removeprefix("mitodl/")
    assert list(_build({"name": name})) == [f"mitodl-repo-production-tags-{name}"]


def test_the_release_workflow_repos_are_exactly_the_opted_in_apps(monkeypatch):
    """A registered app that has not opted in is left out of the set.

    Checked against a registry of its own, so moving a real app back to the
    legacy workflow does not fail this test. What leaving a repo out does to
    its rulesets is the next tests.
    """
    monkeypatch.setattr(
        apps,
        "APPS",
        {
            "modern": apps.AppRegistration(release_resource_workflow=True),
            "legacy": apps.AppRegistration(),
            "elsewhere": apps.AppRegistration(
                github_repo="mitodl/other", release_resource_workflow=True
            ),
        },
    )

    assert release_workflow_repos() == frozenset({"mitodl/modern", "mitodl/other"})


def test_a_repo_on_the_workflow_gets_the_release_bot_bypass(monkeypatch):
    monkeypatch.setattr(
        rulesets, "_RELEASE_WORKFLOW_REPOS", frozenset({"mitodl/mitxpro"})
    )

    assert rulesets._required_checks_bypass("mitxpro") == [
        *rulesets._BYPASS,
        rulesets._RELEASE_BOT_BYPASS,
    ]
    assert list(_build({"name": "mitxpro"})) == ["mitodl-repo-production-tags-mitxpro"]


def test_a_repo_off_the_workflow_gets_no_release_bot_bypass(monkeypatch):
    monkeypatch.setattr(rulesets, "_RELEASE_WORKFLOW_REPOS", frozenset())

    assert rulesets._required_checks_bypass("mitxpro") == rulesets._BYPASS
    assert list(_build({"name": "mitxpro"})) == []


def test_only_the_release_bot_and_org_owners_may_write_them():
    inputs = _ruleset("mitxonline")

    assert inputs["name"] == rulesets.PRODUCTION_TAGS_RULESET_NAME
    assert inputs["target"] == "tag"
    assert inputs["enforcement"] == "active"
    assert inputs["conditions"]["refName"] == {
        "includes": [
            f"refs/tags/{PRODUCTION_TAG_PREFIX.rstrip('/')}",
            f"refs/tags/{PRODUCTION_TAG_PREFIX}**/*",
        ],
        "excludes": [],
    }
    assert inputs["rules"] == {"creation": True, "update": True, "deletion": True}
    assert inputs["bypassActors"] == [
        {
            "actorType": "Team",
            "actorId": archetypes.TEAM_IDS["odl-engineering-owners"],
            "bypassMode": "always",
        },
        {
            "actorType": "Integration",
            "actorId": RELEASE_BOT_APP_ID,
            "bypassMode": "always",
        },
    ]


def test_a_repo_outside_the_release_registry_gets_none():
    assert _build({"name": "ol-infrastructure"}) == {}


def test_an_archived_repo_gets_none():
    """GitHub refuses ruleset writes on an archived repo."""
    assert _build({"name": "mitxonline", "archived": True}) == {}
