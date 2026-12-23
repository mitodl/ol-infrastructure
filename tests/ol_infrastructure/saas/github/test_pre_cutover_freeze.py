"""The pre-cutover freeze: only org owners may update a mirror repo's default branch.

`odl-engineering` and `arbisoft-contractors` bypass the org rulesets at
`pull_request`, so without this ruleset either team could merge into a repo that
must not change before cutover.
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

from ol_infrastructure.saas.github.repositories import archetypes, rulesets
from tests.ol_infrastructure.recording_mocks import RecordingMocks


def _build(repo: dict[str, Any]) -> dict[str, pulumi.runtime.MockResourceArgs]:
    recording = RecordingMocks()
    pulumi.runtime.set_mocks(recording, preview=False)

    @pulumi.runtime.test
    def register():
        repository = github.Repository(f"mitodl-repo-{repo['name']}", name=repo["name"])
        rulesets.build_pre_cutover_freeze(repo, repository)

    register()
    return {
        args.name: args
        for args in recording.resources
        if args.typ == "github:index/repositoryRuleset:RepositoryRuleset"
    }


def test_no_declaration_builds_nothing():
    assert _build({"name": "mit-learn"}) == {}


def test_false_builds_nothing():
    assert _build({"name": "learn-frontend", "pre_cutover_freeze": False}) == {}


def test_only_org_owners_may_update_the_default_branch():
    (args,) = _build({"name": "learn-frontend", "pre_cutover_freeze": True}).values()
    inputs = args.inputs

    assert args.name == "mitodl-repo-pre-cutover-freeze-learn-frontend"
    assert inputs["name"] == rulesets.PRE_CUTOVER_FREEZE_RULESET_NAME
    assert inputs["repository"] == "learn-frontend"
    assert inputs["target"] == "branch"
    assert inputs["enforcement"] == "active"
    assert inputs["conditions"]["refName"] == {
        "includes": ["~DEFAULT_BRANCH"],
        "excludes": [],
    }
    assert inputs["rules"] == {"update": True}
    # The two `pull_request` teams are the ones the freeze exists to stop.
    assert inputs["bypassActors"] == [
        {
            "actorType": "Team",
            "actorId": archetypes.TEAM_IDS["odl-engineering-owners"],
            "bypassMode": "always",
        },
    ]


def test_learn_frontend_is_no_longer_frozen():
    """The cutover lifted the freeze: the release bot's `finish` must be able to
    merge into learn-frontend's main.
    """
    fleet = {repo["name"]: repo for repo in archetypes.load_fleet()}
    assert archetypes.PRE_CUTOVER_FREEZE_KEY not in fleet["learn-frontend"]


@pytest.mark.parametrize("bad", ["true", 1, None])
def test_rejects_a_non_bool_declaration(bad: Any) -> None:
    with pytest.raises(ValueError, match="must be a bool"):
        archetypes._check_ruleset_options([{"name": "repo", "pre_cutover_freeze": bad}])


def test_rejects_a_freeze_on_an_archived_repo() -> None:
    with pytest.raises(ValueError, match="archived"):
        archetypes._check_ruleset_options(
            [{"name": "old", "archived": True, "pre_cutover_freeze": True}]
        )
