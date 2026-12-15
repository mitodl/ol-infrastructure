"""Tests for security_fix_owners: picking owners for Renovate security fixes."""

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
import security_fix_owners as so

NOW = datetime(2026, 12, 10, 14, 30, tzinfo=UTC)
DRY = so.Settings()
ASSIGN = so.Settings(assign=True)


def _user(login, kind="User"):
    return SimpleNamespace(login=login, type=kind)


def _commit(login, email=None, kind="User"):
    author = None if login is None else _user(login, kind)
    return SimpleNamespace(
        author=author, commit=SimpleNamespace(author=SimpleNamespace(email=email))
    )


def _issue(number, title, *, state="open", assignees=(), is_pr=True):
    issue = MagicMock()
    issue.number = number
    issue.title = title
    issue.state = state
    issue.html_url = f"https://github.com/mitodl/repo/pull/{number}"
    issue.assignees = [_user(a) for a in assignees]
    issue.pull_request = object() if is_pr else None
    # Like PyGithub, adding assignees refreshes the issue from GitHub's reply.
    issue.add_to_assignees.side_effect = lambda *logins: issue.assignees.extend(
        _user(login) for login in logins
    )
    # No assignment history unless a test gives it one (see _assigned).
    issue.requester.graphql_query.return_value = (
        {},
        {"data": {"node": {"timelineItems": {"nodes": []}}}},
    )
    return issue


def _logins(assignment):
    return tuple(o.login for o in assignment.owners)


def _pr(number):
    return so.FixPR("mitodl/repo", number, f"fix {number}", f"u/{number}")


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Update dependency filelock to v4.3.0 [SECURITY]", True),
        ("Lock file maintenance", True),
        ("chore(deps): lock file maintenance", True),
        ("chore(deps): update dependency soupsieve to v4 [security]", True),
        ("Update dependency prek to v0.6.0", False),
        ("Update material-ui monorepo (major)", False),
    ],
)
def test_is_fix_title(title, expected):
    assert so.is_fix_title(title) is expected


def test_recent_committers_skips_bots_and_unlinked_and_keeps_newest_email():
    commits = [
        _commit("alice", "alice@new.example"),
        _commit("renovate[bot]", "bot@renovate"),
        _commit("ci", None, kind="Bot"),
        _commit(None, "ghost@example"),
        _commit("bob", "bob@example"),
        _commit("alice", "alice@old.example"),
    ]
    owners = so.recent_committers(commits)
    assert owners == [
        so.Owner("alice", "alice@new.example"),
        so.Owner("bob", "bob@example"),
    ]
    assert [o.commits for o in owners] == [2, 1]


def test_recent_committers_leaves_out_excluded_logins_case_insensitively():
    commits = [_commit("Alice"), _commit("odlbot"), _commit("bob")]
    owners = so.recent_committers(commits, frozenset({"alice", "odlbot"}))
    assert [o.login for o in owners] == ["bob"]


def test_never_owner_logins_always_include_machine_accounts(monkeypatch):
    monkeypatch.setenv("NON_DEVELOPER_GITHUB_LOGINS", '["Carol"]')
    assert so.never_owner_logins() == {"odlbot", "carol"}
    monkeypatch.delenv("NON_DEVELOPER_GITHUB_LOGINS")
    assert so.never_owner_logins() == {"odlbot"}


def test_pick_owners_takes_people_in_turn_within_one_run():
    people = [so.Owner("carol"), so.Owner("alice"), so.Owner("bob")]
    picks = so.pick_owners([_pr(1), _pr(2), _pr(3)], people, Counter())
    assert [_logins(a) for a in picks] == [
        ("alice", "bob"),
        ("carol", "alice"),
        ("bob", "carol"),
    ]


def test_pick_owners_breaks_ties_by_most_commits():
    people = [
        so.Owner("alice", None, 1),
        so.Owner("bob", None, 9),
        so.Owner("zed", None, 5),
    ]
    pick = so.pick_owners([_pr(1)], people, Counter())[0]
    assert _logins(pick) == ("bob", "zed")


def test_pick_owners_starts_with_whoever_has_the_fewest_earlier_turns():
    people = [so.Owner("alice"), so.Owner("bob"), so.Owner("carol")]
    picks = so.pick_owners([_pr(1)], people, Counter({"alice": 3, "bob": 1}))
    assert _logins(picks[0]) == ("carol", "bob")


def test_pick_owners_with_one_or_no_committers():
    one = so.pick_owners([_pr(1)], [so.Owner("alice")], Counter())[0]
    assert _logins(one) == ("alice",)
    none = so.pick_owners([_pr(1)], [], Counter())[0]
    assert none.owners == ()


@pytest.fixture
def repo(monkeypatch):
    repo = MagicMock()
    client = MagicMock()
    client.get_repo.return_value = repo
    monkeypatch.setattr(so, "_get_client", lambda: client)
    return repo


def _issues_by_state(repo, issues):
    def get_issues(*, creator, state, **_filters):
        assert creator == "renovate[bot]"
        return [i for i in issues if state in ("all", i.state)]

    repo.get_issues.side_effect = get_issues


def test_repo_owners_counts_turns_and_only_picks_open_unassigned_fixes(repo):
    open_fix = _issue(12, "Update x to v2 [SECURITY]")
    older_fix = _issue(10, "Lock file maintenance")
    _issues_by_state(
        repo,
        [
            open_fix,
            _issue(11, "Update y to v3"),  # routine update
            _issue(9, "Update z [SECURITY]", state="closed", assignees=["alice"]),
            _issue(8, "Update w [SECURITY]", assignees=["bob", "alice"]),
            _issue(7, "Update v [SECURITY]", is_pr=False),  # an issue, not a PR
            older_fix,
        ],
    )
    repo.get_commits.return_value = [
        _commit("alice", "a@x"),
        _commit("bob", "b@x"),
        _commit("carol", "c@x"),
    ]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert result.error is None
    # Oldest first. Earlier turns: alice 2, bob 1, carol 0.
    assert [(a.pr.number, *_logins(a)) for a in result.assignments] == [
        (10, "carol", "bob"),
        (12, "carol", "alice"),
    ]
    open_fix.add_to_assignees.assert_not_called()
    older_fix.add_to_assignees.assert_not_called()
    # Open fixes are read with no date filter, so an untouched old one counts.
    open_call = next(
        c for c in repo.get_issues.call_args_list if c.kwargs["state"] == "open"
    )
    assert "since" not in open_call.kwargs


def test_repo_owners_assigns_two_owners_and_comments_when_enabled(repo):
    fix = _issue(5, "Update x [SECURITY]")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    so.repo_owners("mitodl/repo", NOW, ASSIGN)

    # The primary in its own call, so the PR's history shows them first.
    assert [c.args for c in fix.add_to_assignees.call_args_list] == [
        ("alice",),
        ("bob",),
    ]
    (comment,) = fix.create_comment.call_args.args
    assert comment.startswith(
        f"@alice owns this dependency update ({so._TRACKING_ISSUE}), with @bob as "
        "backup. @alice: please review and merge it"
    )
    assert comment.endswith("@bob: please step in if @alice is out.")


def test_repo_owners_skips_reading_commits_when_nothing_needs_an_owner(repo):
    _issues_by_state(repo, [_issue(5, "Update x [SECURITY]", assignees=["a", "b"])])
    assert so.repo_owners("mitodl/repo", NOW, ASSIGN).assignments == []
    repo.get_commits.assert_not_called()


def test_repo_owners_reports_a_failure_instead_of_raising(repo):
    repo.get_issues.side_effect = type("E", (Exception,), {"status": 404})()
    assert so.repo_owners("mitodl/repo", NOW, DRY).error == "404"


def test_is_configured_needs_all_three(monkeypatch):
    for name in ("ID", "INSTALLATION_ID", "PRIVATE_KEY"):
        monkeypatch.delenv(f"SECURITY_FIXES_GITHUB_APP_{name}", raising=False)
    assert not so.is_configured()
    monkeypatch.setenv("SECURITY_FIXES_GITHUB_APP_ID", "1")
    monkeypatch.setenv("SECURITY_FIXES_GITHUB_APP_INSTALLATION_ID", "2")
    assert not so.is_configured()
    monkeypatch.setenv("SECURITY_FIXES_GITHUB_APP_PRIVATE_KEY", "k")
    assert so.is_configured()


def test_repo_owners_fills_only_the_missing_owner_and_keeps_the_assignee(repo):
    fix = _issue(5, "Update x [SECURITY]", assignees=["dave"])
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("dave"), _commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN)

    (a,) = result.assignments
    assert _logins(a) == ("dave", "alice")
    fix.add_to_assignees.assert_called_once_with("alice")


def test_repo_owners_only_offers_people_who_can_be_assigned(repo):
    _issues_by_state(repo, [_issue(5, "Update x [SECURITY]")])
    repo.get_commits.return_value = [_commit("outsider"), _commit("alice")]
    repo.has_in_assignees.side_effect = lambda login: login != "outsider"

    (a,) = so.repo_owners("mitodl/repo", NOW, DRY).assignments

    assert _logins(a) == ("alice",)


def test_repo_owners_reports_a_failed_assign_and_keeps_the_others(repo):
    bad = _issue(5, "Update x [SECURITY]")
    bad.add_to_assignees.side_effect = type("E", (Exception,), {"status": 422})()
    good = _issue(6, "Update y [SECURITY]")
    _issues_by_state(repo, [bad, good])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN)

    assert result.error is None
    assert [(pr.number, status) for pr, status in result.assign_failures] == [
        (5, "422")
    ]
    assert [a.pr.number for a in result.assignments] == [6]


def test_repo_owners_takes_a_fixed_repos_owners_in_turn(repo, monkeypatch):
    """The listed people own every fix, never-owners included; committers don't."""
    monkeypatch.setenv(
        "SECURITY_FIX_REPO_OWNERS", '{"mitodl/repo": ["ops1", "ops2", "ops3"]}'
    )
    monkeypatch.setenv("NON_DEVELOPER_GITHUB_LOGINS", '["ops1", "ops2", "ops3"]')
    fixes = [_issue(5, "Update x [SECURITY]"), _issue(6, "Update y [SECURITY]")]
    _issues_by_state(repo, fixes)
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [_logins(a) for a in result.assignments] == [
        ("ops1", "ops2"),
        ("ops3", "ops1"),
    ]
    repo.get_commits.assert_not_called()


@pytest.mark.parametrize("value", ["", "not json", '["a"]', '{"r": "a"}', '{"r": [1]}'])
def test_repo_owner_overrides_falls_back_to_none_on_a_bad_value(monkeypatch, value):
    monkeypatch.setenv("SECURITY_FIX_REPO_OWNERS", value)
    assert so.repo_owner_overrides() == {}


def test_owner_comment_with_one_owner():
    a = so.Assignment(_pr(1), (so.Owner("alice"),))
    assert so.owner_comment(a) == (
        f"@alice owns this dependency update ({so._TRACKING_ISSUE}). @alice: please "
        "review and merge it, or comment here if it can't go in."
    )
    assert "picked at random" not in so.owner_comment(a)


def test_owner_comment_says_why_a_team_member_was_picked():
    one = so.Assignment(_pr(1), (so.Owner("alice"), so.Owner("tina", from_team=True)))
    assert so.owner_comment(one).endswith(
        " @tina was picked at random from the engineering teams, because this repo"
        " has too few developers with recent commits."
    )
    both = so.Assignment(
        _pr(1),
        (so.Owner("tina", from_team=True), so.Owner("tom", from_team=True)),
    )
    assert "@tina and @tom were picked at random" in so.owner_comment(both)


def test_repo_owners_comments_nothing_when_there_is_nobody_new(repo):
    fix = _issue(5, "Update x [SECURITY]", assignees=["alice"])
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice")]

    (a,) = so.repo_owners("mitodl/repo", NOW, ASSIGN).assignments

    assert _logins(a) == ("alice",)
    fix.add_to_assignees.assert_not_called()
    fix.create_comment.assert_not_called()


def test_repo_owners_reads_commits_from_the_configured_window(repo):
    _issues_by_state(repo, [_issue(5, "Update x [SECURITY]")])
    repo.get_commits.return_value = []
    so.repo_owners("mitodl/repo", NOW, so.Settings(committer_days=30))
    assert repo.get_commits.call_args.kwargs["since"] == NOW - timedelta(days=30)


def test_summarize_one_line_per_pr_and_failure():
    pr = so.FixPR("mitodl/repo", 5, "t", "u", ("dave",))
    results = [
        so.RepoResult(
            "mitodl/repo",
            [
                so.Assignment(pr, (so.Owner("dave"), so.Owner("alice"))),
                so.Assignment(so.FixPR("mitodl/repo", 8, "t", "x"), (so.Owner("eve"),)),
                so.Assignment(
                    so.FixPR("mitodl/repo", 9, "t", "y"),
                    (so.Owner("eve"), so.Owner("finn", from_team=True)),
                ),
                so.Assignment(so.FixPR("mitodl/repo", 7, "t", "w"), ()),
            ],
            assign_failures=[(so.FixPR("mitodl/repo", 6, "t", "v"), "422")],
        ),
        so.RepoResult("mitodl/hacksnack", error="404"),
    ]
    assert so.summarize(results, assign=False) == [
        "mitodl/repo#6: couldn't assign owners (422)",
        "mitodl/repo#5: would assign (dry run) dave (already assigned), alice",
        "mitodl/repo#8: would assign (dry run) eve; no second developer to pick",
        "mitodl/repo#9: would assign (dry run) eve, finn (team fallback)",
        "mitodl/repo#7: no owner, no committer or team member to pick",
        "mitodl/hacksnack: couldn't read it (404)",
    ]


def test_load_settings_defaults(monkeypatch):
    for name in (
        "ASSIGN",
        "RUN_AT",
        "TIMEZONE",
        "COMMITTER_DAYS",
        "POST",
        "CHANNEL",
        "FOLLOW_UP_DAYS",
        "CRITICAL_FOLLOW_UP_DAYS",
        "ALERT_DAYS",
        "HEALTH_WEEKDAY",
        "STALE_DAYS",
    ):
        monkeypatch.delenv(f"SECURITY_FIX_OWNERS_{name}", raising=False)
    assert so.load_settings() == so.Settings()


def test_load_settings_reads_each_env_var(monkeypatch):
    monkeypatch.setenv("SECURITY_FIX_OWNERS_ASSIGN", "TRUE")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_RUN_AT", "08:15")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_TIMEZONE", "UTC")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_COMMITTER_DAYS", "30")
    assert so.load_settings() == so.Settings(
        assign=True, run_at=time(8, 15), timezone=ZoneInfo("UTC"), committer_days=30
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RUN_AT", "9.30am"),
        ("RUN_AT", "23:30"),
        ("RUN_AT", "09:30:15"),
        ("TIMEZONE", "Mars/Olympus"),
        ("COMMITTER_DAYS", "0"),
        ("COMMITTER_DAYS", "ninety"),
        ("ASSIGN", "yes"),
        ("POST", "yes"),
        ("FOLLOW_UP_DAYS", "0"),
        ("CRITICAL_FOLLOW_UP_DAYS", "two"),
        ("ALERT_DAYS", "-1"),
        ("HEALTH_WEEKDAY", "saturday"),
        ("STALE_DAYS", "0"),
    ],
)
def test_load_settings_falls_back_on_a_bad_value(monkeypatch, name, value):
    monkeypatch.setenv(f"SECURITY_FIX_OWNERS_{name}", value)
    assert so.load_settings() == so.Settings()


@pytest.mark.parametrize(
    ("local", "last_run", "due"),
    [
        ("2026-12-10 09:29", None, False),  # Thursday, before the window
        ("2026-12-10 09:30", None, True),
        ("2026-12-10 10:29", None, True),
        ("2026-12-10 10:30", None, False),  # window closed
        ("2026-12-10 09:45", "2026-12-10", False),  # already ran today
        ("2026-12-10 09:45", "2026-12-09", True),
        ("2026-12-12 09:45", None, False),  # Saturday
    ],
)
def test_is_due_weekday_mornings_once(local, last_run, due):
    settings = so.Settings()
    now = datetime.strptime(local, "%Y-%m-%d %H:%M").replace(tzinfo=settings.timezone)
    ran = date.fromisoformat(last_run) if last_run else None
    assert so.is_due(now, ran, settings) is due


def test_is_due_follows_the_configured_time_and_timezone():
    settings = so.Settings(run_at=time(7, 0), timezone=ZoneInfo("UTC"))
    assert so.is_due(datetime(2026, 12, 10, 7, 5, tzinfo=UTC), None, settings)
    assert not so.is_due(datetime(2026, 12, 10, 9, 35, tzinfo=UTC), None, settings)


async def test_run_security_fix_owners_logs_each_line_and_flags_failures(
    monkeypatch, caplog
):
    import bot  # noqa: PLC0415

    def run_sync(_repos, _settings):
        return [so.RepoResult("mitodl/hacksnack", error="404")]

    monkeypatch.setattr(so, "run_sync", run_sync)
    with caplog.at_level("INFO"):
        ok = await bot._run_security_fix_owners(["mitodl/hacksnack"], DRY)
    assert ok is False
    assert "mitodl/hacksnack: couldn't read it (404)" in caplog.text


def test_repo_owners_keeps_the_assignment_when_the_comment_fails(repo):
    fix = _issue(5, "Update x [SECURITY]")
    fix.create_comment.side_effect = RuntimeError("boom")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN)

    assert result.assign_failures == []
    assert [_logins(a) for a in result.assignments] == [("alice", "bob")]
    assert [(pr.number, status) for pr, status in result.comment_failures] == [
        (5, "RuntimeError")
    ]
    assert so.summarize([result], assign=True)[0] == (
        "mitodl/repo#5: assigned, but couldn't comment (RuntimeError)"
    )


def test_get_client_honours_the_api_base_url(monkeypatch):
    seen = {}

    class FakeGithub:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(so, "_client", None)
    monkeypatch.setattr(so, "Github", FakeGithub)
    monkeypatch.setattr(so.github_client, "_build_auth", lambda prefix: prefix)
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://ghe.example/api/v3")
    so._get_client()
    assert seen["base_url"] == "https://ghe.example/api/v3"
    assert seen["auth"] == "SECURITY_FIXES_GITHUB_APP"
    monkeypatch.setattr(so, "_client", None)


def test_pick_owners_fills_from_the_fallback_only_after_committers():
    fallback = [so.Owner("tina", from_team=True), so.Owner("tom", from_team=True)]
    (one,) = so.pick_owners([_pr(1)], [so.Owner("alice")], Counter(), fallback)
    assert _logins(one) == ("alice", "tina")
    assert one.owners[1].from_team


def test_pick_owners_spreads_fallback_people_across_prs():
    fallback = [so.Owner(name, from_team=True) for name in ("tina", "tom", "uma")]
    assignments = so.pick_owners([_pr(1), _pr(2)], [], Counter({"tina": 1}), fallback)
    # tina already has a turn, so the others go first; the order is otherwise
    # the fallback's (random) order.
    assert [_logins(a) for a in assignments] == [("tom", "uma"), ("tina", "tom")]


def test_pick_owners_never_repeats_an_assignee_from_the_fallback():
    pr = so.FixPR("mitodl/repo", 1, "t", "u", ("tina",))
    (one,) = so.pick_owners([pr], [], Counter(), [so.Owner("tina", from_team=True)])
    assert _logins(one) == ("tina",)


def test_repo_owners_uses_team_members_when_committers_are_short(repo, monkeypatch):
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fix = _issue(5, "Update x [SECURITY]")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice")]
    # GitHub's check says no to team members with private org membership
    # under the App's token; they are picked anyway.
    repo.has_in_assignees.side_effect = lambda login: login == "alice"

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["alice", "tina", "tom"])

    assert [c.args for c in fix.add_to_assignees.call_args_list] == [
        ("alice",),
        ("tina",),
    ]
    (assignment,) = result.assignments
    assert [o.from_team for o in assignment.owners] == [False, True]


def test_repo_owners_fills_every_slot_from_the_teams(repo, monkeypatch):
    """No committers: each PR gets two team members, spread across the team."""
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    _issues_by_state(repo, [_issue(n, "Update x [SECURITY]") for n in (1, 2)])
    repo.get_commits.return_value = []
    repo.has_in_assignees.return_value = False

    result = so.repo_owners("mitodl/repo", NOW, DRY, ["tina", "tom", "uma", "val"])

    assert [_logins(a) for a in result.assignments] == [
        ("tina", "tom"),
        ("uma", "val"),
    ]


def test_repo_owners_leaves_the_teams_alone_with_two_committers(repo):
    _issues_by_state(repo, [_issue(5, "Update x [SECURITY]")])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, DRY, ["tina"])

    assert _logins(result.assignments[0]) == ("alice", "bob")


def test_repo_owners_keeps_team_committers_the_assignee_check_rejects(repo):
    """Under the App's token the check says no to private org members."""
    _issues_by_state(repo, [_issue(5, "Update x [SECURITY]")])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]
    repo.has_in_assignees.return_value = False

    result = so.repo_owners("mitodl/repo", NOW, DRY, ["alice", "tina"])

    # alice is on a team, so she stays a committer; bob isn't, so he's dropped
    # and tina fills in from the team.
    (assignment,) = result.assignments
    assert [(o.login, o.from_team) for o in assignment.owners] == [
        ("alice", False),
        ("tina", True),
    ]


def _drops(issue, *dropped):
    """Make GitHub silently leave *dropped* out when they're assigned to *issue*."""
    issue.add_to_assignees.side_effect = lambda *logins: issue.assignees.extend(
        _user(login) for login in logins if login not in dropped
    )


def test_repo_owners_reports_an_assignee_github_dropped_and_nobody_replaced(repo):
    fix = _issue(5, "Update x [SECURITY]")
    _drops(fix, "bob")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, [])

    # alice stuck, so she is an owner and gets the comment; bob's slot is
    # reported as unfilled.
    assert [_logins(a) for a in result.assignments] == [("alice",)]
    assert [(pr.number, s) for pr, s in result.assign_failures] == [
        (5, "not assigned: bob")
    ]
    fix.create_comment.assert_called_once()


def test_repo_owners_replaces_a_dropped_team_member_for_the_whole_run(
    repo, monkeypatch
):
    """Mbilal has no access here: tina replaces him, and #7 never tries him."""
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fixes = [_issue(n, f"Update {n} [SECURITY]") for n in (5, 6, 7)]
    for fix in fixes:
        _drops(fix, "mbilal")
    _issues_by_state(repo, fixes)
    repo.get_commits.return_value = [_commit("alice")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["mbilal", "tina"])

    # Planned: #5 mbilal, #6 tina, #7 mbilal again (two people, three slots).
    assert result.assign_failures == []
    assert [_logins(a) for a in result.assignments] == [("alice", "tina")] * 3
    first, _, last = fixes
    assert [c.args for c in first.add_to_assignees.call_args_list] == [
        ("alice",),
        ("mbilal",),
        ("tina",),
    ]
    assert [c.args for c in last.add_to_assignees.call_args_list] == [
        ("alice",),
        ("tina",),
    ]
    # The comment names who GitHub actually kept.
    assert "tina" in first.create_comment.call_args.args[0]
    assert "mbilal" not in first.create_comment.call_args.args[0]


def test_repo_owners_gives_up_after_the_last_try(repo, monkeypatch):
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fix = _issue(5, "Update x [SECURITY]")
    _drops(fix, "a", "b", "c", "d")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["a", "b", "c", "d"])

    # One try per replacement: alice and a, then b, then c.
    assert [c.args for c in fix.add_to_assignees.call_args_list] == [
        ("alice",),
        ("a",),
        ("b",),
        ("c",),
    ]
    assert [(pr.number, s) for pr, s in result.assign_failures] == [
        (5, "not assigned: a, b, c")
    ]
    assert [_logins(a) for a in result.assignments] == [("alice",)]


def test_repo_owners_still_assigns_the_committer_when_no_replacement_is_left(
    repo, monkeypatch
):
    """mbilal, dropped on #5, is planned again on #6 with nobody to replace him."""
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fixes = [_issue(n, f"Update {n} [SECURITY]") for n in (5, 6)]
    for fix in fixes:
        _drops(fix, "mbilal")
    _issues_by_state(repo, fixes)
    repo.get_commits.return_value = [_commit("alice")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["mbilal"])

    second = fixes[1]
    second.add_to_assignees.assert_called_once_with("alice")
    assert [_logins(a) for a in result.assignments] == [("alice",), ("alice",)]
    assert [(pr.number, s) for pr, s in result.assign_failures] == [
        (5, "not assigned: mbilal"),
        (6, "not assigned: mbilal"),
    ]
    assert "alice" in second.create_comment.call_args.args[0]


def test_repo_owners_never_treats_an_existing_assignee_as_dropped(repo):
    """Dave was dropped elsewhere this run but is already on #6: he stays."""
    fixes = [
        _issue(5, "Update 5 [SECURITY]"),
        _issue(6, "Update 6 [SECURITY]", assignees=("dave",)),
    ]
    _drops(fixes[0], "dave")
    _drops(fixes[1])
    _issues_by_state(repo, fixes)
    repo.get_commits.return_value = [_commit("alice"), _commit("dave")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, [])

    assert _logins(result.assignments[-1]) == ("dave", "alice")
    assert (6, "not assigned: dave") not in [
        (pr.number, s) for pr, s in result.assign_failures
    ]


def test_team_members_dedupes_and_excludes_bots_and_non_developers(monkeypatch):
    teams = {
        "eng": [_user("alice"), _user("Skurchak"), _user("dependabot[bot]", "Bot")],
        "contractors": [_user("bob"), _user("alice")],
    }
    client = MagicMock()
    client.get_organization.return_value.get_team_by_slug.side_effect = lambda slug: (
        SimpleNamespace(get_members=lambda: teams[slug])
    )
    monkeypatch.setattr(so, "_get_client", lambda: client)

    members, errors = so.team_members(
        ["mitodl/eng", "mitodl/contractors"], frozenset({"skurchak"})
    )

    assert members == ["alice", "bob"]
    assert errors == []
    client.get_organization.assert_called_with("mitodl")


def test_run_sync_reports_an_unreadable_team_and_carries_on(monkeypatch):
    client = MagicMock()
    client.get_organization.side_effect = type("E", (Exception,), {"status": 403})()
    monkeypatch.setattr(so, "_get_client", lambda: client)
    monkeypatch.setenv("SECURITY_FIX_OWNER_TEAMS", '["mitodl/eng"]')
    seen = []
    monkeypatch.setattr(
        so,
        "repo_owners",
        lambda repo, _now, _s, team: seen.append(team) or so.RepoResult(repo),
    )

    results = so.run_sync(["mitodl/repo"], DRY)

    assert [(r.repo, r.error) for r in results] == [
        ("team mitodl/eng", "403"),
        ("mitodl/repo", None),
    ]
    assert seen == [[]]


def test_repo_owners_prefers_team_members_with_fewer_turns_in_the_repo(
    repo, monkeypatch
):
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    _issues_by_state(
        repo,
        [
            _issue(5, "Update x [SECURITY]"),
            _issue(4, "Update y [SECURITY]", state="closed", assignees=["tina"]),
        ],
    )
    repo.get_commits.return_value = [_commit("alice")]

    result = so.repo_owners("mitodl/repo", NOW, DRY, ["tina", "tom"])

    assert _logins(result.assignments[0]) == ("alice", "tom")


def test_team_members_skips_a_malformed_team_and_reads_the_rest(monkeypatch):
    client = MagicMock()
    team = client.get_organization.return_value.get_team_by_slug.return_value
    team.get_members.return_value = [_user("alice")]
    monkeypatch.setattr(so, "_get_client", lambda: client)

    members, errors = so.team_members(["odl-engineering", "mitodl/eng"], frozenset())

    assert members == ["alice"]
    assert [(e.repo, e.error) for e in errors] == [
        ("team odl-engineering", "ValueError")
    ]


def test_repo_owners_lets_an_assignee_of_one_fix_fill_another(repo, monkeypatch):
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    first = _issue(5, "Update x [SECURITY]", assignees=["alice"])
    second = _issue(6, "Update y [SECURITY]", assignees=["bob"])
    _issues_by_state(repo, [first, second])
    repo.get_commits.return_value = []

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["alice", "bob"])

    first.add_to_assignees.assert_called_once_with("bob")
    second.add_to_assignees.assert_called_once_with("alice")
    # The existing assignee isn't described as a team pick; the new one is.
    (comment,) = first.create_comment.call_args.args
    assert "@bob was picked at random" in comment
    assert "@alice and @bob was" not in comment
    assert [o.from_team for o in result.assignments[0].owners] == [False, True]


@pytest.mark.parametrize("value", ["mitodl/eng", '"mitodl/eng"', "5", "{}"])
def test_fallback_teams_ignores_a_malformed_value(monkeypatch, value):
    monkeypatch.setenv("SECURITY_FIX_OWNER_TEAMS", value)
    assert so.fallback_teams() == []


def _alert(  # noqa: PLR0913
    package,
    severity="high",
    days_ago=10,
    relationship="direct",
    ecosystem="npm",
    manifest="yarn.lock",
):
    return SimpleNamespace(
        security_advisory=SimpleNamespace(severity=severity),
        dependency=SimpleNamespace(
            package=SimpleNamespace(name=package, ecosystem=ecosystem),
            relationship=relationship,
            manifest_path=manifest,
        ),
        created_at=NOW - timedelta(days=days_ago),
    )


def _assigned(issue, *events):
    """Give *issue* `assigned` events, each a (login, days ago) pair."""
    nodes = [
        {
            "createdAt": (NOW - timedelta(days=days)).isoformat(),
            "assignee": {"login": u},
        }
        for u, days in events
    ]
    issue.requester.graphql_query.return_value = (
        {},
        {"data": {"node": {"timelineItems": {"nodes": nodes}}}},
    )
    return issue


def test_load_settings_reads_the_follow_up_settings(monkeypatch):
    monkeypatch.setenv("SECURITY_FIX_OWNERS_POST", "true")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_DISCUSSION_REPO", "mitodl/other")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_DISCUSSION_CATEGORY", "Standups")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_FOLLOW_UP_DAYS", "5")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_CRITICAL_FOLLOW_UP_DAYS", "1")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_ALERT_DAYS", "3")
    assert so.load_settings() == so.Settings(
        post=True,
        discussion_repo="mitodl/other",
        discussion_category="Standups",
        follow_up_days=5,
        critical_follow_up_days=1,
        alert_days=3,
    )


@pytest.mark.parametrize(
    ("title", "alert", "fixes"),
    [
        ("Update dependency tar to v7.5.2 [SECURITY]", _alert("tar"), True),
        ("Update dependency lodash-merge [SECURITY]", _alert("lodash.merge"), False),
        (
            "chore(deps): update dependency gitpython [security]",
            _alert("GitPython"),
            True,
        ),
        ("Update dependency tarball to v2 [SECURITY]", _alert("tar"), False),
        ("Lock file maintenance", _alert("ws", relationship="transitive"), True),
        ("Lock file maintenance", _alert("ws", relationship="unknown"), True),
        ("Lock file maintenance", _alert("ws", relationship="direct"), False),
        # The refresh touches yarn.lock only, not the alert's lock file.
        (
            "Lock file maintenance",
            _alert("idna", relationship="transitive", manifest="uv.lock"),
            False,
        ),
        (
            "Update dependency python-multipart [SECURITY]",
            _alert("python_multipart", ecosystem="pip"),
            True,
        ),
        (
            "Update dependency zope.interface [SECURITY]",
            _alert("zope-interface", ecosystem="pip"),
            True,
        ),
    ],
)
def test_fixes_alert(title, alert, fixes):
    assert so.fixes_alert(title, alert, frozenset({"yarn.lock"})) is fixes


def test_repo_owners_follows_up_a_fix_a_week_after_its_owners_were_assigned(repo):
    due = _assigned(
        _issue(4, "Update x [SECURITY]", assignees=["alice", "bob"]),
        ("carol", 20),  # unassigned since, so not counted
        ("alice", 8),
        ("bob", 7),  # the newest owner has had their week too
    )
    recent = _assigned(_issue(5, "Update y [SECURITY]", assignees=["bob"]), ("bob", 6))
    unassigned = _issue(6, "Update z [SECURITY]")
    _issues_by_state(repo, [due, recent, unassigned])
    repo.get_commits.return_value = []

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [
        (f.pr.number, f.pr.assignees, f.assigned_at) for f in result.follow_ups
    ] == [(4, ("alice", "bob"), NOW - timedelta(days=8))]
    unassigned.requester.graphql_query.assert_not_called()
    (query, variables) = due.requester.graphql_query.call_args.args
    assert "ASSIGNED_EVENT" in query
    assert "... on Bot { login }" in query  # a bot assignee still counts
    assert variables == {"id": due.node_id}


def test_repo_owners_follows_up_a_critical_fix_sooner(repo):
    critical = _assigned(
        _issue(4, "Update dependency tar [SECURITY]", assignees=["a"]), ("a", 2)
    )
    high = _assigned(
        _issue(5, "Update dependency ws [SECURITY]", assignees=["a"]), ("a", 2)
    )
    _issues_by_state(repo, [critical, high])
    repo.get_dependabot_alerts.return_value = [
        _alert("tar", "critical"),
        _alert("tar", "medium"),
        _alert("ws", "high"),
    ]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [(f.pr.number, f.severity) for f in result.follow_ups] == [(4, "critical")]
    # Every open fix's severity is kept for the comment, due or not.
    assert result.severities == {4: "critical", 5: "high"}
    repo.get_dependabot_alerts.assert_called_once_with(state="open")


def test_a_past_due_fix_lists_its_first_assignee_as_primary(repo):
    """GitHub lists zed first, but al was assigned first, so al is primary.

    Zed's earlier stint, before being unassigned, doesn't count: their latest
    assignment is the one that made them an owner.
    """
    fix = _assigned(
        _issue(4, "Update dependency tar [SECURITY]", assignees=["zed", "al"]),
        ("zed", 10),
        ("al", 9),
        ("zed", 8),
    )
    _issues_by_state(repo, [fix])
    repo.get_dependabot_alerts.return_value = [_alert("tar", "critical")]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [f.pr.assignees for f in result.follow_ups] == [("al", "zed")]


def test_repo_owners_still_follows_up_when_alerts_cannot_be_read(repo):
    fix = _assigned(_issue(4, "Update x [SECURITY]", assignees=["a", "b"]), ("a", 7))
    _issues_by_state(repo, [fix])
    repo.get_dependabot_alerts.side_effect = type("E", (Exception,), {"status": 403})()

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert result.error is None
    assert result.follow_up_error == "alerts: 403"
    assert [(f.pr.number, f.severity) for f in result.follow_ups] == [(4, None)]
    assert "mitodl/repo: follow-ups may be incomplete (alerts: 403)" in so.summarize(
        [result], assign=False
    )


def test_repo_owners_still_assigns_when_an_assignment_history_fails(repo):
    broken = _issue(4, "Update x [SECURITY]", assignees=["alice"])
    broken.requester.graphql_query.side_effect = RuntimeError("timeout")
    _issues_by_state(repo, [broken])
    repo.get_commits.return_value = [_commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN)

    assert result.error is None
    assert result.follow_up_error == "#4: RuntimeError"
    broken.add_to_assignees.assert_called_once_with("bob")


def test_repo_owners_counts_a_critical_fix_from_its_report(repo):
    """A Critical alert reported 5 days ago, assigned today: due already."""
    fix = _assigned(
        _issue(4, "Update dependency tar [SECURITY]", assignees=["a"]), ("a", 0)
    )
    _issues_by_state(repo, [fix])
    repo.get_dependabot_alerts.return_value = [_alert("tar", "critical", days_ago=5)]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [(f.pr.number, f.severity) for f in result.follow_ups] == [(4, "critical")]


def test_repo_owners_reports_an_assigned_fix_with_no_assignment_found(repo):
    _issues_by_state(repo, [_issue(4, "Update x [SECURITY]", assignees=["a", "b"])])

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert result.follow_ups == []
    assert result.follow_up_error == "#4: no assignment found"


def test_repo_owners_assigns_even_when_follow_ups_fail(repo):
    fix = _issue(4, "Update x [SECURITY]")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]
    # An alert missing its dependency breaks the follow-up code.
    repo.get_dependabot_alerts.return_value = [
        SimpleNamespace(
            security_advisory=SimpleNamespace(severity="high"),
            created_at=NOW - timedelta(days=30),
        )
    ]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN)

    assert result.error is None
    assert result.follow_up_error == "AttributeError"
    assert [c.args for c in fix.add_to_assignees.call_args_list] == [
        ("alice",),
        ("bob",),
    ]


def test_repo_owners_gives_a_critical_fix_four_days_from_its_report(repo):
    fix = _assigned(
        _issue(4, "Update dependency tar [SECURITY]", assignees=["a"]), ("a", 1)
    )
    _issues_by_state(repo, [fix])
    repo.get_dependabot_alerts.return_value = [_alert("tar", "critical", days_ago=3)]

    assert so.repo_owners("mitodl/repo", NOW, DRY).follow_ups == []


def test_repo_owners_follows_up_an_urgent_fix_that_has_no_owners(repo):
    """Its alert counts as having a fix PR, so it must show up here instead."""
    critical = _issue(4, "Update dependency tar [SECURITY]")
    high = _issue(5, "Update dependency ws [SECURITY]")
    medium = _issue(6, "Update dependency pyyaml [SECURITY]")
    young = _issue(7, "Update dependency vite [SECURITY]")
    _issues_by_state(repo, [critical, high, medium, young])
    repo.get_commits.return_value = []
    repo.get_dependabot_alerts.return_value = [
        _alert("tar", "critical", days_ago=4),
        _alert("ws", "high", days_ago=7),
        _alert("pyyaml", "medium", days_ago=30),
        _alert("vite", "high", days_ago=6),
    ]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert [(f.pr.number, f.assigned_at, f.severity) for f in result.follow_ups] == [
        (4, None, "critical"),
        (5, None, "high"),
    ]
    assert result.follow_up_error is None


def test_repo_owners_reports_a_lock_refresh_it_cannot_read(repo):
    lock = _issue(5, "Lock file maintenance", assignees=["a", "b"])
    _issues_by_state(repo, [_assigned(lock, ("a", 1))])
    repo.get_pull.side_effect = type("E", (Exception,), {"status": 502})()
    repo.get_dependabot_alerts.return_value = [
        _alert("tar", "high", days_ago=30, relationship="transitive")
    ]

    result = so.repo_owners("mitodl/repo", NOW, DRY)

    assert result.follow_up_error == "#5: 502"


def test_repo_owners_replaces_a_dropped_committer_with_the_next_committer(
    repo, monkeypatch
):
    """Bob is dropped; carol, a third committer, fills in before any team member."""
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fix = _issue(5, "Update x [SECURITY]")
    _drops(fix, "bob")
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [
        _commit("alice"),
        _commit("alice"),
        _commit("bob"),
        _commit("bob"),
        _commit("carol"),
    ]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["tina"])

    assert [_logins(a) for a in result.assignments] == [("alice", "carol")]
    assert result.assign_failures == []


def test_repo_owners_keeps_the_primary_when_the_backups_call_fails(repo):
    fix = _issue(5, "Update x [SECURITY]")

    def add(*logins):
        if logins == ("bob",):
            msg = "GitHub is down"
            raise RuntimeError(msg)
        fix.assignees.extend(_user(x) for x in logins)

    fix.add_to_assignees.side_effect = add
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice"), _commit("bob")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, [])

    assert [_logins(a) for a in result.assignments] == [("alice",)]
    assert [(pr.number, s) for pr, s in result.assign_failures] == [
        (5, "not assigned: bob")
    ]


def test_repo_owners_keeps_owners_assigned_before_a_retry_fails(repo, monkeypatch):
    monkeypatch.setattr(so.random, "sample", lambda seq, _k: list(seq))
    fix = _issue(5, "Update x [SECURITY]")
    calls = []

    def add(*logins):
        # First try: alice, then mbilal (dropped). The retry with tina fails.
        calls.append(logins)
        if len(calls) > 2:
            msg = "GitHub is down"
            raise RuntimeError(msg)
        fix.assignees.extend(_user(x) for x in logins if x != "mbilal")

    fix.add_to_assignees.side_effect = add
    _issues_by_state(repo, [fix])
    repo.get_commits.return_value = [_commit("alice")]

    result = so.repo_owners("mitodl/repo", NOW, ASSIGN, ["mbilal", "tina"])

    assert [_logins(a) for a in result.assignments] == [("alice",)]
    assert [(pr.number, s) for pr, s in result.assign_failures] == [
        (5, "not assigned: mbilal, tina")
    ]
    fix.create_comment.assert_called_once()


@pytest.mark.parametrize(
    ("day", "title"),
    [
        (date(2026, 12, 15), "Tuesday, December 15th, 2026"),
        (date(2026, 12, 1), "Tuesday, December 1st, 2026"),
        (date(2026, 12, 22), "Tuesday, December 22nd, 2026"),
        (date(2026, 12, 23), "Wednesday, December 23rd, 2026"),
        (date(2026, 12, 11), "Friday, December 11th, 2026"),
        (date(2026, 12, 12), "Saturday, December 12th, 2026"),
        (date(2026, 12, 13), "Sunday, December 13th, 2026"),
    ],
)
def test_standup_title_matches_hqs_workflow(day, title):
    assert so.standup_title(day) == title


def test_discussion_text_is_none_when_nothing_happened():
    assert so.discussion_text([so.RepoResult("mitodl/repo")], NOW) is None


def test_discussion_text_lists_assigned_by_owner_then_past_due():
    new = so.FixPR(
        "mitodl/repo",
        7,
        "chore(deps): update dependency @scope/pkg for #1 &#64;org [security]",
        "u7",
    )
    lock = so.FixPR("mitodl/repo", 8, "Lock file maintenance", "u8")
    owners = (so.Owner("alice"), so.Owner("tina", from_team=True))
    critical = so.FixPR("mitodl/repo", 4, "t", "u4", ("bob", "carol"))
    high = so.FixPR("mitodl/other", 9, "t", "u9", ("dave",))
    unowned = so.FixPR("mitodl/repo", 5, "Lock file maintenance", "u5")
    result = so.RepoResult(
        "mitodl/repo",
        assignments=[
            so.Assignment(new, owners),
            so.Assignment(lock, (so.Owner("alice"),)),
        ],
        follow_ups=[
            so.FollowUp(high, NOW - timedelta(days=8), "high", NOW - timedelta(30)),
            so.FollowUp(
                critical, NOW - timedelta(days=1), "critical", NOW - timedelta(5)
            ),
            so.FollowUp(unowned, None, "critical", NOW - timedelta(days=6)),
        ],
        severities={7: "medium", 8: "critical"},
    )

    text = so.discussion_text([result], NOW, settings=so.Settings())
    lines = text.splitlines()

    assert lines[0] == "### [Security fixes](https://github.com/mitodl/hq/issues/14414)"
    # The intro links the policy and states the follow-up days from settings.
    assert so._POLICY in lines[2]
    assert "open 4 days after its report" in lines[2]
    assert "open 7 days after it was last assigned" in lines[2]
    assert lines[3:] == [
        "",
        "#### Assigned today (2 PRs, 1 person)",
        "",
        # Each fix once, under its primary, most severe first, naming the
        # backup. A lock file refresh says what it does instead of its title.
        "**alice** (2)",
        "- [repo#8](u8) Critical: Lock file refresh, picks up fixed versions "
        "(no backup)",
        # The title loses Renovate's wrapping, and can't mention anyone or
        # add markup; owners have no @.
        "- [repo#7](u7) Medium: Update dependency @\u2060scope/pkg for "
        "#\u20601 \\&#\u206064;org (backup: tina)",
        "",
        # Grouped by primary like the assigned list; unowned fixes first.
        "#### Past due (3: 2 Critical, 1 High)",
        "",
        "**No owners yet** (1)",
        "- [repo#5](u5) Critical: Lock file refresh, picks up fixed versions, "
        "reported 6 days ago",
        "",
        "**bob** (1)",
        "- [repo#4](u4) Critical: T (backup: carol), assigned 1 day ago, "
        "reported 5 days ago",
        "",
        "**dave** (1)",
        "- [other#9](u9) High: T (no backup), assigned 8 days ago, "
        "reported 30 days ago",
    ]
    assert "@scope" not in text
    assert "&#64;" not in text


def test_discussion_text_puts_a_fix_with_no_matching_alert_last():
    prs = [
        so.FixPR("mitodl/repo", n, f"Update x{n} [SECURITY]", f"u{n}")
        for n in (1, 2, 3)
    ]
    result = so.RepoResult(
        "mitodl/repo",
        assignments=[so.Assignment(pr, (so.Owner("al"),)) for pr in prs],
        severities={2: "low", 3: "high"},
    )

    text = so.discussion_text([result], NOW)

    assert [
        line.split(")")[0] for line in text.splitlines() if line.startswith("- ")
    ] == [
        "- [repo#3](u3",
        "- [repo#2](u2",
        "- [repo#1](u1",
    ]


def test_discussion_text_says_would_assign_when_assigning_is_off():
    pr = so.FixPR("mitodl/repo", 4, "t", "u4")
    result = so.RepoResult("mitodl/repo", [so.Assignment(pr, (so.Owner("al"),))])
    text = so.discussion_text([result], NOW, assigned_for_real=False)
    assert "#### Would assign (dry run) (1 PR, 1 person)" in text
    assert "Assigned today" not in text


def test_discussion_text_shows_owners_assigned_in_this_pass_on_a_past_due_fix():
    pr = so.FixPR("mitodl/repo", 4, "t", "u4")
    result = so.RepoResult(
        "mitodl/repo",
        assignments=[so.Assignment(pr, (so.Owner("alice"), so.Owner("bob")))],
        follow_ups=[so.FollowUp(pr, None, "critical", NOW - timedelta(days=9))],
    )

    text = so.discussion_text([result], NOW)

    assert (
        "**alice** (1)\n- [repo#4](u4) Critical: T (backup: bob), assigned today, "
        "reported 9 days ago"
    ) in text


def test_discussion_text_keeps_an_earlier_owners_date_and_drops_assigned_highs():
    """Jk was assigned 4 days ago; only rh is new. The High fix just got owners."""
    critical = so.FixPR("mitodl/repo", 4, "t", "u4", ("jk",))
    high = so.FixPR("mitodl/repo", 5, "t", "u5")
    result = so.RepoResult(
        "mitodl/repo",
        assignments=[
            so.Assignment(critical, (so.Owner("jk"), so.Owner("rh"))),
            so.Assignment(high, (so.Owner("al"), so.Owner("bo"))),
        ],
        follow_ups=[
            so.FollowUp(critical, NOW - timedelta(4), "critical", NOW - timedelta(1)),
            so.FollowUp(high, None, "high", NOW - timedelta(days=30)),
        ],
    )

    text = so.discussion_text([result], NOW)

    assert (
        "**jk** (1)\n- [repo#4](u4) Critical: T (backup: rh), assigned 4 days ago, "
        "backup added today, reported 1 day ago"
    ) in text
    assert "#### Past due (1: 1 Critical)" in text
    assert "<b>High" not in text


def test_discussion_text_collapses_a_long_assigned_list():
    assignments = [
        so.Assignment(so.FixPR("mitodl/repo", n, "t", f"u{n}"), (so.Owner("a"),))
        for n in range(so._OPEN_LIMIT + 1)
    ]
    text = so.discussion_text([so.RepoResult("mitodl/repo", assignments)], NOW)
    assert (
        f"<details><summary><b>Assigned today ({so._OPEN_LIMIT + 1} PRs, 1 person)</b>"
        in text
    )


def test_discussion_text_never_collapses_past_due():
    follow_ups = [
        so.FollowUp(so.FixPR("mitodl/repo", n, "t", f"u{n}"), None, "critical", NOW)
        for n in range(so._OPEN_LIMIT + 1)
    ]
    text = so.discussion_text(
        [so.RepoResult("mitodl/repo", follow_ups=follow_ups)], NOW
    )
    assert (
        f"#### Past due ({so._OPEN_LIMIT + 1}: {so._OPEN_LIMIT + 1} Critical)" in text
    )
    assert "<details>" not in text


def test_discussion_text_leaves_out_prs_that_needed_no_one_new():
    pr = so.FixPR("mitodl/repo", 4, "t", "u4", ("alice", "bob"))
    owners = (so.Owner("alice"), so.Owner("bob"))
    result = so.RepoResult("mitodl/repo", [so.Assignment(pr, owners)])
    assert so.discussion_text([result], NOW) is None


def _discussions(*titles, category="Check-ins"):
    nodes = [
        {"id": f"D{n}", "title": title, "url": f"d{n}", "category": {"name": category}}
        for n, title in enumerate(titles)
    ]
    return {"data": {"repository": {"discussions": {"nodes": nodes}}}}


def test_post_discussion_comment_comments_on_todays_standup(monkeypatch):
    client = MagicMock()
    client.requester.graphql_query.side_effect = [
        (
            {},
            _discussions(
                "Wednesday, December 16th, 2026", "Tuesday, December 15th, 2026"
            ),
        ),
        ({}, {"data": {"addDiscussionComment": {"comment": {"url": "c1"}}}}),
    ]
    monkeypatch.setattr(so, "_get_client", lambda: client)

    url = so.post_discussion_comment("hi", date(2026, 12, 15), so.Settings())

    assert url == "c1"
    query, variables = client.requester.graphql_query.call_args_list[0].args
    assert variables == {"owner": "mitodl", "name": "hq"}
    mutation, variables = client.requester.graphql_query.call_args_list[1].args
    assert "addDiscussionComment" in mutation
    assert variables == {"id": "D1", "body": "hi"}


def test_post_discussion_comment_refuses_without_todays_standup(monkeypatch):
    client = MagicMock()
    client.requester.graphql_query.return_value = (
        {},
        _discussions("Tuesday, December 15th, 2026", category="Ideas"),
    )
    monkeypatch.setattr(so, "_get_client", lambda: client)

    with pytest.raises(LookupError, match="Check-ins"):
        so.post_discussion_comment("hi", date(2026, 12, 15), so.Settings())
    assert client.requester.graphql_query.call_count == 1


def test_discussion_text_keeps_real_owners_on_past_due_fixes_in_a_dry_run():
    critical = so.FixPR("mitodl/repo", 4, "t", "u4")
    high = so.FixPR("mitodl/repo", 5, "t", "u5")
    result = so.RepoResult(
        "mitodl/repo",
        assignments=[
            so.Assignment(critical, (so.Owner("al"), so.Owner("bo"))),
            so.Assignment(high, (so.Owner("cy"), so.Owner("di"))),
        ],
        follow_ups=[
            so.FollowUp(critical, None, "critical", NOW - timedelta(days=9)),
            so.FollowUp(high, None, "high", NOW - timedelta(days=30)),
        ],
    )

    text = so.discussion_text([result], NOW, assigned_for_real=False)

    assert "**No owners yet** (2)" in text
    assert "- [repo#4](u4) Critical: T, reported 9 days ago" in text
    assert "- [repo#5](u5) High: T, reported 30 days ago" in text
    assert "assigned today" not in text


def test_a_high_fix_waits_follow_up_days_from_its_newest_owner(repo):
    """Jk sat on it 10 days; rh was added 2 days ago, so it isn't due yet."""
    fix = _issue(5, "Update dependency ws [SECURITY]", assignees=["jk", "rh"])
    _issues_by_state(repo, [_assigned(fix, ("jk", 10), ("rh", 2))])
    repo.get_dependabot_alerts.return_value = [_alert("ws", "high", days_ago=30)]

    assert so.repo_owners("mitodl/repo", NOW, DRY).follow_ups == []

    _assigned(fix, ("jk", 10), ("rh", 8))
    (follow_up,) = so.repo_owners("mitodl/repo", NOW, DRY).follow_ups
    # Shown from the first owner's date.
    assert follow_up.assigned_at == NOW - timedelta(days=10)


def test_a_critical_fix_still_counts_from_its_first_owner_or_report(repo):
    fix = _issue(5, "Update dependency ws [SECURITY]", assignees=["jk", "rh"])
    _issues_by_state(repo, [_assigned(fix, ("jk", 10), ("rh", 1))])
    repo.get_dependabot_alerts.return_value = [_alert("ws", "critical", days_ago=2)]

    (follow_up,) = so.repo_owners("mitodl/repo", NOW, DRY).follow_ups
    assert follow_up.severity == "critical"


def test_load_settings_reads_the_health_settings(monkeypatch):
    monkeypatch.setenv("SECURITY_FIX_OWNERS_HEALTH_WEEKDAY", "Thursday")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_STALE_DAYS", "10")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_HEALTH_POST", "true")
    monkeypatch.setenv("SECURITY_FIX_OWNERS_HEALTH_CHANNEL", "infra-alerts")
    assert so.load_settings() == so.Settings(
        health_weekday=3, stale_days=10, health_post=True, health_channel="infra-alerts"
    )


def test_discussion_text_lists_a_fix_with_no_history_under_primary_unknown():
    pr = so.FixPR("mitodl/repo", 4, "Update x [SECURITY]", "https://x/4", ("zed", "al"))
    result = so.RepoResult(
        "mitodl/repo",
        follow_ups=[so.FollowUp(pr, None, "critical", NOW - timedelta(9))],
    )

    text = so.discussion_text([result], NOW, assigned_for_real=True)

    assert "**Primary unknown** (1)" in text
    assert "**zed**" not in text
    assert "backup" not in text.split("Past due")[1]
    assert "assigned to zed, al, assignment date unknown" in text
