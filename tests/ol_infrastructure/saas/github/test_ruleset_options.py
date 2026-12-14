"""Tests for the `required_status_checks_strict`, `copilot_code_review` and
`path_reviewers` guard.

rulesets.py reads the first two with `bool()`, so bad data there gives a wrong answer
instead of an error. These cases are the ones where that would happen.
"""

from typing import Any

import pytest

from ol_infrastructure.saas.github.repositories import archetypes


def _check(*repos: dict[str, Any]) -> None:
    archetypes._check_ruleset_options(list(repos))


def test_no_declaration_is_fine() -> None:
    """Most of the fleet declares neither, and that must stay silent."""
    _check({"name": "quiet"})


def test_accepts_well_formed_declarations() -> None:
    _check(
        {
            "name": "ol-analytics-api",
            "required_status_checks": ["test"],
            "required_status_checks_strict": True,
        },
        {
            "name": "open-edx-plugins",
            "copilot_code_review": {
                "review_draft_pull_requests": True,
                "review_on_push": False,
            },
        },
    )


def test_rejects_a_string_strict_flag() -> None:
    """`"false"` is a non-empty string, so `bool()` would turn it into true."""
    with pytest.raises(ValueError, match="must be a bool"):
        _check(
            {
                "name": "repo",
                "required_status_checks": ["test"],
                "required_status_checks_strict": "false",
            }
        )


def test_rejects_strict_without_required_checks() -> None:
    """With no checks there is no ruleset for the flag to apply to."""
    with pytest.raises(ValueError, match="needs required_status_checks"):
        _check({"name": "repo", "required_status_checks_strict": True})


def test_rejects_copilot_review_on_an_archived_repo() -> None:
    """GitHub refuses ruleset writes on an archived repo, so it is unsatisfiable."""
    with pytest.raises(ValueError, match="archived"):
        _check(
            {
                "name": "old",
                "archived": True,
                "copilot_code_review": {"review_on_push": False},
            }
        )


@pytest.mark.parametrize("bad", [{}, True, "yes", ["review_on_push"]])
def test_rejects_a_copilot_review_that_is_not_a_mapping(bad: Any) -> None:
    """`copilot_code_review: true` reads naturally in YAML and would build nothing."""
    with pytest.raises(ValueError, match="non-empty mapping"):
        _check({"name": "repo", "copilot_code_review": bad})


def test_rejects_a_misspelled_copilot_parameter() -> None:
    """A typo would be dropped and the real parameter would default to false."""
    with pytest.raises(ValueError, match="unknown keys"):
        _check({"name": "repo", "copilot_code_review": {"review_on_pusj": True}})


def test_rejects_a_non_bool_copilot_parameter() -> None:
    with pytest.raises(ValueError, match="must be bools"):
        _check({"name": "repo", "copilot_code_review": {"review_on_push": "no"}})


def _reviewers(**overrides: Any) -> dict[str, Any]:
    entry = {
        "team": "odl-engineering",
        "minimum_approvals": 2,
        "file_patterns": ["src/ol_infrastructure/substructure/keycloak/**"],
    }
    entry.update(overrides)
    return {
        "name": "repo",
        "teams": {"odl-engineering": "maintain", "devops": "pull"},
        "path_reviewers": [entry],
    }


def test_accepts_well_formed_path_reviewers() -> None:
    _check(_reviewers())


@pytest.mark.parametrize("bad", [[], {}, "odl-engineering", None])
def test_rejects_path_reviewers_that_are_not_a_list(bad: Any) -> None:
    with pytest.raises(ValueError, match="non-empty list"):
        _check({"name": "repo", "path_reviewers": bad})


def test_rejects_an_unknown_team() -> None:
    """rulesets.py looks the id up unguarded; name the repo before that KeyError."""
    with pytest.raises(ValueError, match="unknown team 'odl-engineerng'"):
        _check(_reviewers(team="odl-engineerng"))


@pytest.mark.parametrize("team", ["devops", "ol-data"])
def test_rejects_a_team_without_write_access(team: str) -> None:
    """Read-only or no grant: its approvals never count and every PR blocks."""
    with pytest.raises(ValueError, match="needs push, maintain or admin"):
        _check(_reviewers(team=team))


@pytest.mark.parametrize("bad", [0, 11, "2", True, 1.5])
def test_rejects_bad_minimum_approvals(bad: Any) -> None:
    """0 requires nothing, 11 is past GitHub's cap, and `true` would mean 1."""
    with pytest.raises(ValueError, match="minimum_approvals must be an int"):
        _check(_reviewers(minimum_approvals=bad))


@pytest.mark.parametrize("bad", [[], "src/**", [""], [None]])
def test_rejects_bad_file_patterns(bad: Any) -> None:
    with pytest.raises(ValueError, match="file_patterns must be"):
        _check(_reviewers(file_patterns=bad))


def test_rejects_a_misspelled_path_reviewer_field() -> None:
    """`file_pattern` would leave `file_patterns` missing as well."""
    repo = _reviewers()
    repo["path_reviewers"][0]["file_pattern"] = repo["path_reviewers"][0].pop(
        "file_patterns"
    )
    with pytest.raises(ValueError, match="unknown keys") as caught:
        _check(repo)
    assert "missing ['file_patterns']" in str(caught.value)


def test_rejects_a_team_listed_twice() -> None:
    repo = _reviewers()
    repo["path_reviewers"].append(dict(repo["path_reviewers"][0]))
    with pytest.raises(ValueError, match="more than once"):
        _check(repo)


def test_rejects_path_reviewers_on_an_archived_repo() -> None:
    repo = _reviewers()
    repo["archived"] = True
    with pytest.raises(ValueError, match="archived"):
        _check(repo)


def test_error_names_every_offender_at_once() -> None:
    """Reporting one repo per run makes fixing a fleet a game of whack-a-mole."""
    with pytest.raises(ValueError, match="ruleset options") as caught:
        _check(
            {"name": "alpha", "required_status_checks_strict": True},
            {"name": "beta", "copilot_code_review": {}},
        )
    assert "alpha" in str(caught.value)
    assert "beta" in str(caught.value)
