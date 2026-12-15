"""The path-reviewers ruleset: extra required approvals on PRs that touch named paths.

ol-infrastructure requires two odl-engineering approvals on the Keycloak projects,
and Optibot reviews the same paths against stricter instructions. These tests pin
the ruleset's shape and keep the two lists from drifting apart.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pulumi
import pulumi_github as github
import yaml

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.saas.github.repositories import archetypes, rulesets
from tests.ol_infrastructure.recording_mocks import RecordingMocks

REPO_ROOT = Path(__file__).resolve().parents[4]
OL_INFRASTRUCTURE_YAML = archetypes.REPOS_DIR / "ol-infrastructure.yaml"
KEYCLOAK_PATTERNS = [
    "src/ol_infrastructure/applications/keycloak/**",
    "src/ol_infrastructure/applications/keycloak/**/*",
    "src/ol_infrastructure/substructure/keycloak/**",
    "src/ol_infrastructure/substructure/keycloak/**/*",
]


def _directory(pattern: str) -> str:
    """`<dir>/**/*` and `<dir>/**` both name `<dir>`."""
    return pattern.removesuffix("/*").removesuffix("/**")


def _required_directories() -> set[str]:
    return {
        _directory(pattern)
        for entry in _ol_infrastructure()[archetypes.PATH_REVIEWERS_KEY]
        for pattern in entry["file_patterns"]
    }


def _build(repo: dict[str, Any]) -> dict[str, pulumi.runtime.MockResourceArgs]:
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        repository = github.Repository(f"mitodl-repo-{repo['name']}", name=repo["name"])
        rulesets.build_path_reviewers(repo, repository)

    register()
    return {
        args.name: args
        for args in recording.resources
        if args.typ == "github:index/repositoryRuleset:RepositoryRuleset"
    }


def _ol_infrastructure() -> dict[str, Any]:
    return yaml.safe_load(OL_INFRASTRUCTURE_YAML.read_text())


def test_a_repo_without_path_reviewers_gets_none():
    assert _build({"name": "mitxonline"}) == {}


def test_ol_infrastructure_requires_two_engineering_approvals_on_keycloak():
    (args,) = _build(_ol_infrastructure()).values()
    inputs = args.inputs

    assert args.name == "mitodl-repo-path-reviewers-ol-infrastructure"
    assert inputs["name"] == rulesets.PATH_REVIEWERS_RULESET_NAME
    assert inputs["target"] == "branch"
    assert inputs["enforcement"] == "active"
    assert inputs["conditions"]["refName"] == {
        "includes": ["~DEFAULT_BRANCH"],
        "excludes": [],
    }
    pull_request = inputs["rules"]["pullRequest"]
    # The org baseline already requires one approval on every PR; this ruleset
    # only adds the per-team count.
    assert pull_request["requiredApprovingReviewCount"] == 0
    assert pull_request["requiredReviewers"] == [
        {
            "filePatterns": KEYCLOAK_PATTERNS,
            "minimumApprovals": 2,
            "reviewer": {
                "id": archetypes.TEAM_IDS["odl-engineering"],
                "type": "Team",
            },
        }
    ]


def test_only_org_owners_may_bypass():
    """odl-engineering must not bypass a rule that asks odl-engineering to approve."""
    (args,) = _build(_ol_infrastructure()).values()
    assert args.inputs["bypassActors"] == [
        {
            "actorType": "Team",
            "actorId": archetypes.TEAM_IDS["odl-engineering-owners"],
            "bypassMode": "always",
        }
    ]


def test_every_directory_pattern_matches_a_real_directory():
    """A pattern that matches nothing fails silently: GitHub never asks for the team.

    Only ol-infrastructure's own patterns can be checked from this checkout.
    """
    for directory in _required_directories():
        assert (REPO_ROOT / directory).is_dir(), directory


def test_every_directory_covers_nested_files_too():
    """Under fnmatch a bare `<dir>/**` may not reach `<dir>/files/olapps/x.xml`."""
    for entry in _ol_infrastructure()[archetypes.PATH_REVIEWERS_KEY]:
        patterns = set(entry["file_patterns"])
        for directory in {_directory(p) for p in patterns}:
            assert {f"{directory}/**", f"{directory}/**/*"} <= patterns, directory


def test_optibot_reviews_every_path_that_needs_a_second_reviewer():
    """The two halves of the rule cover the same directories.

    Optibot scopes a directory instruction file to the directory it sits in, so each
    `<dir>/**` pattern needs a registered `<dir>/REVIEW.md`, and each registered file
    needs a matching pattern.
    """
    optibot = json.loads((REPO_ROOT / ".optibot").read_text())
    instructions = optibot["directoryInstructions"]
    assert instructions["enabled"] is True

    reviewed = {str(Path(path).parent) for path in instructions["paths"]}
    assert reviewed == _required_directories()
    for path in instructions["paths"]:
        assert (REPO_ROOT / path).is_file(), path
