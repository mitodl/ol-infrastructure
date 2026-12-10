"""Secure SDLC pilot repos keep tier-1 and stay unarchived, however quiet they get.

The pilot (https://github.com/mitodl/hq/issues/14407) depends on the tier-1 org
rulesets. hacksnack is in it and has gone long stretches without commits, which makes
it look like an archive candidate. These tests make lowering its tier, or any pilot
repo's, fail before preview.
"""

import re
from typing import Any

import pytest

from bridge.settings.security_fix_owners import SECURITY_PILOT_REPOS
from ol_infrastructure.saas.github import audit
from ol_infrastructure.saas.github.repositories import archetypes
from ol_infrastructure.saas.github.tiers import (
    SECURITY_PILOT_REPO_NAMES,
    TIER_ONE,
    TIER_STANDARD,
    TIER_UNMANAGED,
)


def _pilot_fleet(**overrides: dict[str, Any]) -> list[dict[str, Any]]:
    """Every pilot repo at tier-1 and active, with per-name overrides applied."""
    return [
        {
            "name": name,
            "archetype": "library",
            "archived": False,
            "tier": TIER_ONE,
            **overrides.get(name, {}),
        }
        for name in sorted(SECURITY_PILOT_REPO_NAMES)
    ]


def test_names_are_the_bridge_list_without_the_org() -> None:
    """Fleet YAML is keyed by bare name, the bridge list by `mitodl/<name>`."""
    assert len(SECURITY_PILOT_REPO_NAMES) == len(SECURITY_PILOT_REPOS)
    assert "hacksnack" in SECURITY_PILOT_REPO_NAMES
    assert not any("/" in name for name in SECURITY_PILOT_REPO_NAMES)


def test_committed_fleet_keeps_every_pilot_repo_at_tier_one() -> None:
    """The real data, through the same loader the Pulumi project uses."""
    fleet = {repo["name"]: repo for repo in archetypes.load_fleet()}
    for name in SECURITY_PILOT_REPO_NAMES:
        assert fleet[name]["tier"] == TIER_ONE, name
        assert not fleet[name].get("archived"), name


def test_all_tier_one_passes() -> None:
    """The state the fleet is in today must load."""
    archetypes._check_security_pilot_tiers(_pilot_fleet())


def test_non_pilot_repos_may_have_any_tier() -> None:
    """The check constrains pilot repos only."""
    fleet = [
        *_pilot_fleet(),
        {"name": "not-in-pilot", "archived": False, "tier": TIER_STANDARD},
        {"name": "retired", "archived": True, "tier": TIER_UNMANAGED},
    ]
    archetypes._check_security_pilot_tiers(fleet)


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"tier": TIER_STANDARD}, "tier 'standard'"),
        ({"tier": TIER_UNMANAGED}, "tier 'unmanaged'"),
        (
            {"archetype": "archived", "archived": True, "tier": TIER_UNMANAGED},
            "archived",
        ),
    ],
)
def test_lowering_hacksnack_fails(override: dict[str, Any], expected: str) -> None:
    """Re-tiering, re-archetyping and archiving all count as lowering."""
    with pytest.raises(ValueError, match="hacksnack") as excinfo:
        archetypes._check_security_pilot_tiers(_pilot_fleet(hacksnack=override))
    assert expected in str(excinfo.value)


def test_missing_pilot_repo_fails() -> None:
    """A pilot repo with no YAML would sit at GitHub's `standard` default."""
    fleet = [repo for repo in _pilot_fleet() if repo["name"] != "hacksnack"]
    expected = re.escape("hacksnack: no data/repos/hacksnack.yaml")
    with pytest.raises(ValueError, match=expected):
        archetypes._check_security_pilot_tiers(fleet)


def test_every_offender_is_reported_in_one_run() -> None:
    """Report all offenders at once rather than one per preview."""
    fleet = _pilot_fleet(
        hacksnack={"tier": TIER_STANDARD},
        **{"ol-llm": {"archived": True}},
    )
    with pytest.raises(ValueError, match="hacksnack") as excinfo:
        archetypes._check_security_pilot_tiers(fleet)
    assert "ol-llm: archived" in str(excinfo.value)


def test_dx07_never_proposes_archiving_a_pilot_repo() -> None:
    """A stale pilot repo is not an archive candidate; other stale repos still are."""
    stale = {"archived": False, "_pushed_at": "2020-01-01T00:00:00Z"}
    pilot = {"name": "hacksnack", "archetype": "library", **stale}
    other = {"name": "stale-owned", "archetype": "library", **stale}
    dx07 = {f.repo for f in audit.evaluate([pilot, other]) if f.rule_id == "DX-07"}
    assert dx07 == {"stale-owned"}
