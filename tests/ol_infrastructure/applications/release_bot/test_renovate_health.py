"""Tests for renovate_health: the weekly check that Renovate is still running."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import renovate_health as rh
import security_fix_owners as so

NOW = datetime(2026, 12, 14, 14, 30, tzinfo=UTC)

DASHBOARD = """This issue lists Renovate updates.

## Repository Problems

These problems occurred while renovating this repository.

 - ⚠️ WARN: Branch not created because artifact update failed
 - ⚠️ WARN: Some upgrade(s) did not have a releaseTimestamp, proceeding.
 - ⚠️ WARN: Detected empty commit - aborting git push

## Rate-Limited

 - [ ] <!-- unlimit-branch=renovate/x -->chore(deps): update x to v2
 - [ ] <!-- unlimit-branch=renovate/y -->Update dependency y to v3 [SECURITY]

## Detected Dependencies

<details><summary>pep621 (1)</summary>
<blockquote>
<details><summary>pyproject.toml (12)</summary>
</details>
</blockquote>
</details>
<details><summary>npm (1)</summary>
<blockquote>
<details><summary>frontend/package.json (40)</summary>
</details>
</blockquote>
</details>
"""


def _issue(title, *, updated_days_ago=1, body=None, number=1):
    return SimpleNamespace(
        title=title,
        number=number,
        body=body,
        html_url=f"https://github.com/mitodl/repo/issues/{number}",
        updated_at=NOW - timedelta(days=updated_days_ago),
        created_at=NOW - timedelta(days=updated_days_ago),
    )


def _alert(manifest, ecosystem="npm", severity="high"):
    return SimpleNamespace(
        dependency=SimpleNamespace(
            manifest_path=manifest, package=SimpleNamespace(ecosystem=ecosystem)
        ),
        security_advisory=SimpleNamespace(severity=severity),
    )


@pytest.fixture
def repo(monkeypatch):
    repo = MagicMock()
    repo.has_issues = True
    repo.get_contents.side_effect = type("E", (Exception,), {"status": 404})()
    repo.get_dependabot_alerts.return_value = []
    _branches(repo)
    client = MagicMock()
    client.get_repo.return_value = repo
    monkeypatch.setattr(so, "_get_client", lambda: client)
    return repo


def _node(author, days):
    when = (NOW - timedelta(days=days)).isoformat()
    return {"target": {"committedDate": when, "author": {"name": author}}}


def _branches(repo, *commits):
    """Give *repo* renovate/ branch heads, each an (author, days ago) pair."""
    nodes = [_node(author, days) for author, days in commits]
    repo.requester.graphql_query.return_value = (
        {},
        {"data": {"repository": {"refs": {"nodes": nodes}}}},
    )


def _renovate_issues(repo, *, recent, open_issues):
    def get_issues(*, creator, state, **_):
        assert creator == "renovate[bot]"
        return recent if state == "all" else open_issues

    repo.get_issues.side_effect = get_issues


def test_dashboard_problems_skips_expected_warnings_and_routine_rate_limits():
    assert rh.dashboard_problems(DASHBOARD) == [
        "⚠️ WARN: Branch not created because artifact update failed",
        "1 security update(s) waiting behind Renovate's PR limit",
    ]


def test_managed_files_reads_detected_dependencies():
    assert rh.managed_files(DASHBOARD) == {
        "pep621",
        "pyproject.toml",
        "npm",
        "frontend/package.json",
    }


@pytest.mark.parametrize(
    ("lock_file", "ecosystem", "managed"),
    [
        ("uv.lock", "pip", True),  # pyproject.toml next to it
        ("frontend/yarn.lock", "npm", True),  # frontend/package.json
        ("yarn.lock", "npm", False),  # no package.json at the root
        ("pyproject.toml", "pip", True),  # listed itself
        ("go.sum", "go", False),
        ("mix.lock", "hex", None),  # ecosystem we can't judge
    ],
)
def test_is_managed(lock_file, ecosystem, managed):
    assert rh.is_managed(lock_file, ecosystem, rh.managed_files(DASHBOARD)) is managed


def test_disabled_in_config():
    config = {
        "extends": ["local>mitodl/.github:renovate-config"],
        "npm": {"enabled": False},
        "pre-commit": {"enabled": True},
        "packageRules": [{"matchPackageNames": ["x"], "enabled": False}],
        "enabledManagers": ["pep621"],
    }
    assert rh.disabled_in_config(config) == ["`npm`", "every manager but `pep621`"]


def test_check_repo_flags_each_problem(repo):
    _renovate_issues(
        repo,
        recent=[_issue("Update x", updated_days_ago=9)],
        open_issues=[
            _issue(
                "Dependency Dashboard", body=DASHBOARD, number=2, updated_days_ago=9
            ),
            _issue("Action Required: Fix Renovate Configuration", number=3),
        ],
    )
    repo.get_dependabot_alerts.return_value = [
        _alert("yarn.lock", severity="critical"),
        _alert("yarn.lock"),
        _alert("uv.lock", ecosystem="pip"),
    ]
    repo.get_contents.side_effect = None
    repo.get_contents.return_value = SimpleNamespace(
        decoded_content=json.dumps({"npm": {"enabled": False}}).encode()
    )

    result = rh.check_repo("mitodl/repo", NOW, 8)

    assert result.error is None
    assert result.problems == [
        "no Renovate activity for 9 days",
        "config error: <https://github.com/mitodl/repo/issues/3|#3>",
        "dashboard: ⚠️ WARN: Branch not created because artifact update failed",
        "dashboard: 1 security update(s) waiting behind Renovate's PR limit",
        "Renovate doesn't manage `yarn.lock`, which has 2 open alerts "
        "(1 critical, 1 high); is its manager turned off?",
        "`renovate.json` turns off `npm`",
    ]


def test_check_repo_is_quiet_when_renovate_is_healthy(repo):
    _renovate_issues(
        repo,
        recent=[_issue("Update x")],
        open_issues=[_issue("Dependency Dashboard", body="## Detected Dependencies")],
    )
    assert rh.check_repo("mitodl/repo", NOW, 8).problems == []


def test_check_repo_without_issues_reads_prs_and_says_why(repo):
    repo.has_issues = False
    repo.get_pulls.return_value = [
        SimpleNamespace(user=_user, created_at=NOW - timedelta(days=1))
        for _user in (SimpleNamespace(login="alice"), None)
    ]

    result = rh.check_repo("mitodl/repo", NOW, 8)

    repo.get_issues.assert_not_called()
    assert result.problems == [
        "Renovate has never opened a PR here",
        "issues are turned off, so Renovate has no dashboard or config-error issue",
    ]


def test_check_repo_flags_a_missing_dashboard(repo):
    _renovate_issues(repo, recent=[_issue("Update x")], open_issues=[])
    assert rh.check_repo("mitodl/repo", NOW, 8).problems == ["no Dependency Dashboard"]


def test_check_repo_reports_a_failure_instead_of_raising(repo):
    repo.get_issues.side_effect = type("E", (Exception,), {"status": 403})()
    assert rh.check_repo("mitodl/repo", NOW, 8).error == "issues: 403; activity: 403"


def test_check_repo_reports_an_unreadable_repo(monkeypatch):
    client = MagicMock()
    client.get_repo.side_effect = type("E", (Exception,), {"status": 404})()
    monkeypatch.setattr(so, "_get_client", lambda: client)
    assert rh.check_repo("mitodl/repo", NOW, 8).error == "404"


def test_health_text():
    results = [
        rh.HealthResult("mitodl/a", problems=["no Dependency Dashboard"]),
        rh.HealthResult("mitodl/b"),
        rh.HealthResult("mitodl/c", error="403"),
    ]
    assert rh.health_text(results).splitlines() == [
        "*Renovate health* (<https://github.com/mitodl/hq/issues/14441|hq#14441>)",
        "• a: no Dependency Dashboard",
        "• c: couldn't check it (403)",
    ]
    assert rh.health_text([rh.HealthResult("mitodl/b")]) is None


def test_repo_text_reaches_slack_inert():
    body = "## Repository Problems\n\n - <!channel> see <https://evil|here> & `x`\n"
    assert rh.dashboard_problems(body) == [
        "&lt;!channel&gt; see &lt;https://evil|here&gt; &amp; `x`"
    ]
    config = {"<!here>`": {"enabled": False}, "enabledManagers": ["a>b"]}
    assert rh.disabled_in_config(config) == [
        "`&lt;!here&gt;'`",
        "every manager but `a&gt;b`",
    ]


def test_one_failing_check_keeps_the_others_findings(repo):
    _renovate_issues(
        repo,
        recent=[_issue("Update x", updated_days_ago=20)],
        open_issues=[
            _issue("Dependency Dashboard", body=DASHBOARD, updated_days_ago=20)
        ],
    )
    repo.get_dependabot_alerts.side_effect = type("E", (Exception,), {"status": 403})()
    repo.get_contents.side_effect = None
    repo.get_contents.return_value = SimpleNamespace(
        decoded_content=b'{ // a comment\n "npm": {"enabled": false} }'
    )

    result = rh.check_repo("mitodl/repo", NOW, 8)

    assert result.error == "alerts: 403"
    assert result.problems[0] == "no Renovate activity for 20 days"
    assert "dashboard: 1 security update(s) waiting behind Renovate's PR limit" in (
        result.problems
    )


def test_disabled_in_config_catches_the_whole_repo_and_manager_rules():
    config = {
        "enabled": False,
        "packageRules": [
            {"matchManagers": ["npm"], "enabled": False},
            {"matchManagers": ["pep621"], "matchPackageNames": ["x"], "enabled": False},
        ],
    }
    assert rh.disabled_in_config(config) == [
        "Renovate itself",
        "`npm` (in packageRules)",
    ]


def test_managed_files_tolerates_heading_case_and_missing_counts():
    body = "## Detected dependencies\n<details><summary>package.json</summary>"
    assert rh.managed_files(body) == {"package.json"}


def test_activity_ignores_people_and_counts_renovates_own_commits(repo):
    """A comment on an old PR doesn't count; a Renovate rebase does."""
    old_pr = _issue("Update x", updated_days_ago=0)
    old_pr.created_at = NOW - timedelta(days=30)
    _renovate_issues(repo, recent=[old_pr], open_issues=[])
    _branches(repo, ("autofix-ci[bot]", 0), ("renovate[bot]", 12))

    assert (
        "no Renovate activity for 12 days"
        in rh.check_repo("mitodl/repo", NOW, 8).problems
    )
    (query, variables) = repo.requester.graphql_query.call_args.args
    assert 'refPrefix: "refs/heads/renovate/"' in query
    assert variables == {"owner": "mitodl", "name": "repo", "after": None}

    _branches(repo, ("renovate[bot]", 2))
    assert rh.check_repo("mitodl/repo", NOW, 8).problems == ["no Dependency Dashboard"]


def test_activity_counts_a_dashboard_renovate_rewrote_with_nothing_to_push(repo):
    old_pr = _issue("Update x", updated_days_ago=30)
    dashboard = _issue("Dependency Dashboard", body="", updated_days_ago=1)
    _renovate_issues(repo, recent=[old_pr], open_issues=[dashboard])
    _branches(repo, ("renovate[bot]", 9))

    assert rh.check_repo("mitodl/repo", NOW, 8).problems == []


def test_activity_reads_every_page_and_takes_the_newest_commit(repo):
    """Branch refs come back in name order, so the newest can be anywhere."""
    _renovate_issues(repo, recent=[], open_issues=[])
    pages = [
        {
            "nodes": [_node("renovate[bot]", 20), _node("renovate[bot]", 2)],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
        {
            "nodes": [_node("renovate[bot]", 1)],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    ]
    repo.requester.graphql_query.side_effect = [
        ({}, {"data": {"repository": {"refs": page}}}) for page in pages
    ]

    assert rh.last_activity(repo, "mitodl/repo") == NOW - timedelta(days=1)
    assert repo.requester.graphql_query.call_args.args[1]["after"] == "c1"


def test_dashboard_problems_are_capped_per_repo():
    problems = "\n".join(f"- problem {i} " + "x" * 500 for i in range(9))
    found = rh.dashboard_problems(f"## Repository problems\n{problems}")

    assert len(found) == rh._MAX_DASHBOARD_LINES
    assert found[-1] == "5 more on the dashboard"
    assert all(len(line) <= rh._MAX_LINE for line in found)
