"""Assign two owners to every open security fix (hq#14414).

Renovate opens `[SECURITY]` and lock file maintenance PRs in the Secure SDLC
pilot repos, and nobody owns them, so they sit for weeks
(mitodl/mitxonline#4058). Once a weekday this makes sure each one has two
owners: people with commits on the repo's default branch in the last 90 days,
bots and non-developers excluded, taken in turn. When a repo has fewer than
two, random members of the fallback teams (FALLBACK_OWNER_TEAMS) fill the
gap. A repo in REPO_OWNERS instead always takes its owners from that list,
in turn. It assigns them on GitHub,
which notifies them, and comments on the PR saying why. The first owner is
the primary, who does the work; the second is the backup, who steps in when
the primary is out. An assignee already on the PR stays primary. GitHub lists
assignees in no particular order, so the primary is read back as the first
current assignee in the PR's assignment history; the job assigns the primary
first, and its PR comment names both roles.

Each pass leaves one comment on that day's standup discussion in
`discussion_repo` (the Check-ins post hq's standup workflow opens the day
before), and none when there is nothing to say. It lists the fixes assigned in
the pass and the fixes past due: open `follow_up_days` after their owners were
assigned, or, for a Critical fix, `critical_follow_up_days` after the alert was
reported, so it lands before VM-4's 7-day deadline even when the fix was
assigned late. Owners are named without an @: assigning already notified them.
Alerts with no fix PR are left out; the weekly Renovate health check reports
the repos where Renovate can't open one.

"In turn" needs no stored state. Every assignee on a Renovate fix PR from the
same window counts as one turn, and the person with the fewest turns goes
next. A restart or a missed day therefore picks up where it left off.

DRY RUN UNLESS `SECURITY_FIX_OWNERS_ASSIGN=true`. A dry run only logs what it
would assign, so the picks can be checked before anyone is assigned. Likewise
the comment is only logged unless `SECURITY_FIX_OWNERS_POST=true`.

Every setting is an env var with a default, set from the release bot's Pulumi
config (`release_bot:security_fix_owners_*` in Pulumi.default.yaml); see
`load_settings`. The repos, the non-developers and the fallback teams are
lists in bridge.settings.security_fix_owners.

ITS OWN GITHUB APP, NOT ol-release-bot. ol-release-bot is an `always` bypass
actor on `baseline-default-branch`: it can push straight to a default branch
on every repo it is installed on. This job needs every pilot repo, including
libraries the release flow never touches, so reusing that App would extend
the push path to all of them. Its key is also shared with every Concourse
pipeline (`shared/github_app`). This App holds no bypass: read access plus
Issues and Pull requests write (assigning a PR and commenting on it need
Pull requests write; without it GitHub answers 403), organization Members
read (for the fallback teams), and Discussions write for the standup comment,
so it is also installed on `discussion_repo` (mitodl/hq). Its credentials are the
`SECURITY_FIXES_GITHUB_APP_*` env vars; without them the job does not start.
"""

import json
import logging
import os
import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import github_client
from github import Github

log = logging.getLogger(__name__)

ENV_PREFIX = "SECURITY_FIXES_GITHUB_APP"
_RENOVATE = "renovate[bot]"
# A restart inside this window reruns the day's pass; outside it, the pass waits
# for the next weekday.
_RUN_WINDOW = timedelta(hours=1)
_SATURDAY = 5
_LATEST_RUN_AT = time(23, 0)
_TRACKING_ISSUE = "https://github.com/mitodl/hq/issues/14414"
# Machine accounts that GitHub types as ordinary users, so `_is_bot` can't
# tell. People who commit but aren't developers come from
# NON_DEVELOPER_GITHUB_LOGINS (bridge.settings.security_fix_owners).
_MACHINE_ACCOUNTS = frozenset({"odlbot"})
# Tries per PR when GitHub drops an assignee and a team member replaces them.
_ASSIGN_TRIES = 3

_client: Github | None = None


def is_configured() -> bool:
    """Return whether this job's own App credentials are all set."""
    return all(
        os.environ.get(f"{ENV_PREFIX}_{name}", "").strip()
        for name in ("ID", "INSTALLATION_ID", "PRIVATE_KEY")
    )


def never_owner_logins() -> frozenset[str]:
    """Return the lowercased logins never picked: machine accounts, non-developers."""
    raw = os.environ.get("NON_DEVELOPER_GITHUB_LOGINS", "").strip() or "[]"
    return _MACHINE_ACCOUNTS | {login.strip().lower() for login in json.loads(raw)}


def fallback_teams() -> list[str]:
    """Return the `org/team-slug` teams that fill in for missing committers."""
    raw = os.environ.get("SECURITY_FIX_OWNER_TEAMS", "").strip() or "[]"
    try:
        teams = json.loads(raw)
    except ValueError:
        teams = None
    if not isinstance(teams, list):
        # Like load_settings: a bad value degrades to committers only.
        log.warning("SECURITY_FIX_OWNER_TEAMS=%r is invalid; using no teams", raw)
        return []
    return teams


@dataclass(frozen=True)
class Settings:
    """The job's tunables. Defaults apply when an env var is unset or invalid."""

    # Assign on GitHub; otherwise a dry run that only logs its picks.
    assign: bool = False
    # When the weekday pass runs, in `timezone`; see parse_run_at.
    run_at: time = time(9, 30)
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("America/New_York"))
    # How far back a commit makes someone a candidate owner, and how far back
    # assignments count as turns.
    committer_days: int = 90
    # Comment on the standup discussion; otherwise only log the comment.
    post: bool = False
    # The repo and discussion category holding the daily standup posts.
    discussion_repo: str = "mitodl/hq"
    discussion_category: str = "Check-ins"
    # Days after its owners were assigned that an open fix gets a follow-up.
    follow_up_days: int = 7
    # Days after a Critical alert was reported (or its fix assigned, if
    # earlier) that it gets a follow-up. VM-4's deadline is 7 days from the
    # report; 4 keeps a weekend from pushing the weekday post past it.
    critical_follow_up_days: int = 4
    # Days a High fix PR with no owners waits, from its alert's report.
    alert_days: int = 7
    # The weekday (0 = Monday) the pass also runs the Renovate health check.
    health_weekday: int = 0
    # Days without Renovate activity before the health check flags a repo.
    stale_days: int = 8
    # Post the health check to health_channel; otherwise only log it. Separate
    # from post so the health check can go live before the standup comment.
    health_post: bool = False
    # The Slack channel the health check posts to.
    health_channel: str = "devops-warnings"


def load_settings() -> Settings:
    """Read the settings from SECURITY_FIX_OWNERS_* env vars.

    A bad value is logged and replaced by its default rather than stopping
    the bot, which also runs the release commands.
    """
    defaults = Settings()

    def env(name: str) -> str:
        return os.environ.get(f"SECURITY_FIX_OWNERS_{name}", "").strip()

    def parsed(name: str, parse: Any, default: Any) -> Any:
        raw = env(name)
        if not raw:
            return default
        try:
            return parse(raw)
        except (ValueError, KeyError) as exc:
            log.warning(
                "SECURITY_FIX_OWNERS_%s=%r is invalid (%s); using %r",
                name,
                raw,
                exc,
                default,
            )
            return default

    return Settings(
        assign=parsed("ASSIGN", _true_or_false, defaults.assign),
        run_at=parsed("RUN_AT", parse_run_at, defaults.run_at),
        timezone=parsed("TIMEZONE", ZoneInfo, defaults.timezone),
        committer_days=parsed("COMMITTER_DAYS", _positive_int, defaults.committer_days),
        post=parsed("POST", _true_or_false, defaults.post),
        discussion_repo=env("DISCUSSION_REPO") or defaults.discussion_repo,
        discussion_category=env("DISCUSSION_CATEGORY") or defaults.discussion_category,
        follow_up_days=parsed("FOLLOW_UP_DAYS", _positive_int, defaults.follow_up_days),
        critical_follow_up_days=parsed(
            "CRITICAL_FOLLOW_UP_DAYS", _positive_int, defaults.critical_follow_up_days
        ),
        alert_days=parsed("ALERT_DAYS", _positive_int, defaults.alert_days),
        health_weekday=parsed("HEALTH_WEEKDAY", parse_weekday, defaults.health_weekday),
        stale_days=parsed("STALE_DAYS", _positive_int, defaults.stale_days),
        health_post=parsed("HEALTH_POST", _true_or_false, defaults.health_post),
        health_channel=env("HEALTH_CHANNEL") or defaults.health_channel,
    )


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")


def parse_weekday(raw: str) -> int:
    """Parse a weekday name; the pass only runs Monday to Friday."""
    try:
        return _WEEKDAYS.index(raw.lower())
    except ValueError:
        msg = f"must be one of {', '.join(_WEEKDAYS)}"
        raise ValueError(msg) from None


def parse_run_at(raw: str) -> time:
    """Parse an HH:MM run time, which must be before 23:00.

    The pass runs within _RUN_WINDOW of this time on the same day, so a later
    time would leave too short a window for the 5-minute poll to catch.
    """
    if len(raw) != len("HH:MM"):
        msg = "must be HH:MM"
        raise ValueError(msg)
    run_at = time.fromisoformat(raw)
    if run_at >= _LATEST_RUN_AT:
        msg = "must be before 23:00"
        raise ValueError(msg)
    return run_at


def _true_or_false(raw: str) -> bool:
    if raw.lower() not in {"true", "false"}:
        msg = 'must be "true" or "false"'
        raise ValueError(msg)
    return raw.lower() == "true"


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        msg = "must be at least 1"
        raise ValueError(msg)
    return value


def is_due(now: datetime, last_run: date | None, settings: Settings) -> bool:
    """Return whether *now* is in today's weekday window and today hasn't run.

    *last_run* lives in process memory, so a restart inside the window runs
    again, which is harmless: PRs that already have two owners are skipped.
    """
    local = now.astimezone(settings.timezone)
    if local.weekday() >= _SATURDAY or local.date() == last_run:
        return False
    start = datetime.combine(local.date(), settings.run_at, tzinfo=settings.timezone)
    return start <= local < start + _RUN_WINDOW


def _get_client() -> Github:
    global _client  # noqa: PLW0603
    if _client is None:
        # Same API override as github_client._get_client, so the whole bot
        # talks to one GitHub.
        base_url = os.environ.get("GITHUB_API_BASE_URL", "").strip()
        _client = Github(
            auth=github_client._build_auth(ENV_PREFIX),  # noqa: SLF001
            per_page=100,
            **({"base_url": base_url} if base_url else {}),
        )
    return _client


def repo_owner_overrides() -> dict[str, list[str]]:
    """Return the repos whose owners come from a fixed list, not committers."""
    raw = os.environ.get("SECURITY_FIX_REPO_OWNERS", "").strip() or "{}"
    try:
        owners = json.loads(raw)
    except ValueError:
        owners = None
    if not isinstance(owners, dict) or not all(
        isinstance(v, list) and all(isinstance(x, str) for x in v)
        for v in owners.values()
    ):
        # Like fallback_teams: a bad value degrades to committers everywhere.
        log.warning("SECURITY_FIX_REPO_OWNERS=%r is invalid; using none", raw)
        return {}
    return owners


@dataclass(frozen=True)
class Owner:
    login: str
    # The newest commit email from the window.
    email: str | None = None
    # Commits in the window; the most active person goes first on a tie.
    commits: int = field(default=0, compare=False)
    # Picked from a fallback team because the repo had too few committers.
    from_team: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class FixPR:
    repo: str
    number: int
    title: str
    url: str
    # Logins already assigned, kept as owners; fewer than two, or it needs nothing.
    assignees: tuple[str, ...] = ()


@dataclass(frozen=True)
class Assignment:
    pr: FixPR
    # Up to two: existing assignees first, then the people this job picked.
    owners: tuple[Owner, ...]

    def new_logins(self) -> list[str]:
        """Return the owners this job picked, leaving out existing assignees."""
        return [o.login for o in self.owners if o.login not in self.pr.assignees]


@dataclass(frozen=True)
class FollowUp:
    """An open fix due a follow-up: its owners have had long enough, or it
    fixes an urgent alert and has no owners (or no readable assignment).
    """

    pr: FixPR
    # When the first of its current owners was assigned; None when unknown.
    assigned_at: datetime | None
    # The highest severity among the open alerts it fixes; None when none match.
    severity: str | None = None
    # When the first alert of that severity was reported.
    reported_at: datetime | None = None


@dataclass
class RepoResult:
    repo: str
    assignments: list[Assignment] = field(default_factory=list)
    # Reading the repo failed, so it has no assignments.
    error: str | None = None
    follow_ups: list[FollowUp] = field(default_factory=list)
    # Reading alerts or a fix's assignment history failed, so the follow-ups
    # may be incomplete (e.g. without alerts every fix waits the full
    # follow_up_days); the owner assignments are unaffected.
    follow_up_error: str | None = None
    # Assigning failed for these PRs (with the HTTP status); left out of
    # `assignments`, which then lists only what actually happened.
    assign_failures: list[tuple[FixPR, str]] = field(default_factory=list)
    # Assigned, but the explanatory comment failed (e.g. the App can't comment).
    comment_failures: list[tuple[FixPR, str]] = field(default_factory=list)
    # Each open fix's highest severity among the open alerts it fixes, by PR
    # number; a fix that matches no open alert is left out.
    severities: dict[int, str] = field(default_factory=dict)


def is_fix_title(title: str) -> bool:
    """Return whether a Renovate PR title is a security fix or a lock refresh.

    Titles vary with the repo's semantic-commit setting, which lowercases the
    whole title: "Update x [SECURITY]" becomes "chore(deps): update x
    [security]", and "Lock file maintenance" becomes "chore(deps): lock file
    maintenance". So match without case.
    """
    title = title.lower()
    return "[security]" in title or is_lockfile_title(title)


def is_lockfile_title(title: str) -> bool:
    """Return whether a Renovate PR title is a lock file refresh."""
    return "lock file maintenance" in title.lower()


def _is_bot(user: Any) -> bool:
    return getattr(user, "type", "") == "Bot" or user.login.endswith("[bot]")


def recent_committers(
    commits: Iterable[Any], excluded: frozenset[str] = frozenset()
) -> list[Owner]:
    """Return the people behind *commits* with their commit counts.

    Bots and *excluded* logins are skipped, and so is a commit whose author
    has no GitHub account (``author`` is None): it can't be assigned, so it
    is not guessed at. The email kept is the newest one.
    """
    emails: dict[str, str | None] = {}
    counts: Counter[str] = Counter()
    for commit in commits:
        user = commit.author
        if user is None or _is_bot(user) or user.login.lower() in excluded:
            continue
        emails.setdefault(user.login, commit.commit.author.email or None)
        counts[user.login] += 1
    return [Owner(login, email, counts[login]) for login, email in emails.items()]


def pick_owners(
    prs: list[FixPR],
    committers: list[Owner],
    turns: Counter[str],
    fallback: Iterable[Owner] = (),
) -> list[Assignment]:
    """Fill each PR up to two owners from the committers with the fewest turns.

    Existing assignees stay; only the missing slots are picked.
    Ties go to whoever committed most in the window, then by login, so a first
    run starts with the people most active in the repo. Slots the committers
    can't fill go to *fallback* people (already in random order), fewest
    turns first.

    *prs* in the order they should be served (oldest first); *turns* counts
    how often each login is already an assignee on a recent fix PR. Every pick
    here counts as a turn too, so one run spreads its PRs across people.
    """
    by_login = {c.login: c for c in committers}
    spares = {o.login: o for o in fallback if o.login not in by_login}
    everyone = {**by_login, **spares}
    counts = Counter({login: turns.get(login, 0) for login in everyone})
    assignments = []
    for pr in prs:
        need = max(0, 2 - len(pr.assignees))
        picked = sorted(
            (login for login in by_login if login not in pr.assignees),
            key=lambda login: (counts[login], -by_login[login].commits, login.lower()),
        )[:need]
        # A stable sort keeps the random order among people with equal turns.
        picked += sorted(
            (login for login in spares if login not in pr.assignees),
            key=lambda login: counts[login],
        )[: need - len(picked)]
        for login in picked:
            counts[login] += 1
        owners = (
            *(by_login.get(login) or Owner(login) for login in pr.assignees),
            *(everyone[login] for login in picked),
        )
        assignments.append(Assignment(pr, owners))
    return assignments


def team_members(
    teams: Iterable[str], excluded: frozenset[str]
) -> tuple[list[str], list["RepoResult"]]:
    """Return the fallback teams' members, and a failed result per unreadable team.

    Bots and *excluded* logins are left out. Reading a team needs the App's
    organization Members read permission.
    """
    members: dict[str, None] = {}
    errors = []
    for team in teams:
        try:
            # A malformed entry fails this team only, not the whole pass.
            org, slug = team.split("/", 1)
            for user in (
                _get_client().get_organization(org).get_team_by_slug(slug).get_members()
            ):
                if not _is_bot(user) and user.login.lower() not in excluded:
                    members.setdefault(user.login)
        except Exception as exc:
            log.exception("Security fix owners: failed to read team %s", team)
            status = getattr(exc, "status", None)
            errors.append(
                RepoResult(f"team {team}", error=f"{status or type(exc).__name__}")
            )
    return list(members), errors


def _fallback_owners(
    members: list[str], skip: set[str], slots: int, turns: Counter[str]
) -> list[Owner]:
    """Return up to *slots* *members*, fewest *turns* in this repo first.

    Random among equals. Every team member counts, whatever GitHub's
    assignee check says: under the App's token it answers no for anyone
    whose org membership is private.
    """
    # Picking people, not a secret, so the default generator is fine.
    shuffled = random.sample(members, len(members))
    # A stable sort keeps the random order among people with equal turns.
    eligible = [
        login
        for login in sorted(shuffled, key=lambda login: turns.get(login, 0))
        if login not in skip
    ]
    return [Owner(login, from_team=True) for login in eligible[:slots]]


def _renovate_fixes(repo: Any, **filters: Any) -> list[Any]:
    """Return *repo*'s Renovate security and lock file PRs matching *filters*."""
    return [
        issue
        for issue in repo.get_issues(creator=_RENOVATE, **filters)
        if issue.pull_request is not None and is_fix_title(issue.title)
    ]


_SEVERITIES = ("low", "medium", "high", "critical")
_URGENT = frozenset({"high", "critical"})


def _severity(alert: Any) -> str:
    return alert.security_advisory.severity.lower()


def _highest(severities: Iterable[str]) -> str | None:
    return max(severities, key=_SEVERITIES.index, default=None)


def fixes_alert(title: str, alert: Any, changed: frozenset[str] = frozenset()) -> bool:
    """Return whether the fix PR titled *title* fixes *alert*.

    Renovate names the package in a fix's title ("Update dependency tar to
    v7.5.2 [SECURITY]"). Lock file maintenance names none, but it is what
    updates indirect dependencies, so it counts for an alert that isn't on a
    direct one, when the PR's *changed* files include the alert's lock file: a
    refresh of uv.lock does nothing for an alert in yarn.lock.
    """
    # shortcut: assumes a lock refresh that touches the alert's lock file fixes
    # it, so one held back by a version cap reads as having a fix; read the
    # PR's diff if that turns out to hide stuck alerts.
    # shortcut: a grouped fix ("Update all non-major dependencies") names no
    # package, so its alerts read as having no fix PR; match on the PR's
    # changed files if Renovate groups security updates.
    title = title.lower()
    if is_lockfile_title(title):
        return (
            alert.dependency.relationship != "direct"
            and alert.dependency.manifest_path in changed
        )
    package = alert.dependency.package
    if package.ecosystem != "pip":
        return package.name.lower() in title.split()
    return _pypi_key(package.name) in {_pypi_key(word) for word in title.split()}


def _pypi_key(name: str) -> str:
    """Return *name* lowercased with `_` and `.` as `-`, as PyPI compares names."""
    return name.lower().replace("_", "-").replace(".", "-")


# REST's issue events drop the oldest events on a busy PR (a Renovate PR
# rebased hundreds of times loses its `assigned` event), so ask GraphQL for
# assignments only.
_ASSIGNED_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequest {
      timelineItems(itemTypes: [ASSIGNED_EVENT], last: 100) {
        nodes {
          ... on AssignedEvent {
            createdAt
            assignee { ... on User { login } ... on Bot { login } }
          }
        }
      }
    }
  }
}
"""


def _assigned_at(issue: Any) -> tuple[datetime, datetime, tuple[str, ...]] | None:
    """Return when *issue*'s current assignees were first and last assigned,
    and those assignees in the order they were first assigned (primary first).

    None when no assignment of a current assignee is in the timeline.
    """
    current = {user.login for user in issue.assignees}
    _, data = issue.requester.graphql_query(_ASSIGNED_QUERY, {"id": issue.node_id})
    node = data["data"]["node"] or {}
    events = [
        (datetime.fromisoformat(item["createdAt"]), login)
        for item in node.get("timelineItems", {}).get("nodes", [])
        if (login := (item.get("assignee") or {}).get("login")) in current
    ]
    if not events:
        return None
    times = [at for at, _ in events]
    # The timeline is oldest first. Someone unassigned and assigned again is
    # current because of their latest assignment, so that one sets their place.
    latest = {str(login): n for n, (_, login) in enumerate(events)}
    order: tuple[str, ...] = tuple(sorted(latest, key=latest.__getitem__))
    return min(times), max(times), order


def _alerts_fixed(
    repo: Any, open_fixes: list[Any], alerts: list[Any]
) -> tuple[dict[int, list[Any]], str | None]:
    """Return the alerts each open fix fixes, by PR number, and a read error."""
    error = None
    fixed = {}
    for issue in open_fixes:
        changed: frozenset[str] = frozenset()
        if alerts and is_lockfile_title(issue.title):
            try:
                pr = repo.get_pull(issue.number)
                changed = frozenset(f.filename for f in pr.get_files())
            except Exception as exc:
                # Counted as fixing nothing, so its alerts still get reported.
                log.exception("Security fix owners: no changed files for %s", issue)
                status = getattr(exc, "status", None) or type(exc).__name__
                error = f"#{issue.number}: {status}"
        fixed[issue.number] = [
            a for a in alerts if fixes_alert(issue.title, a, changed)
        ]
    return fixed, error


def _follow_up(
    issue: Any, repo_slug: str, fixed: list[Any], now: datetime, settings: Settings
) -> tuple[FollowUp | None, str | None]:
    """Return *issue*'s follow-up if it is due, and a read error if any.

    *fixed* is the open alerts it fixes.
    """
    error = None
    severity = _highest(_severity(a) for a in fixed)
    reported_at = min(
        (a.created_at for a in fixed if _severity(a) == severity), default=None
    )
    assigned_at = last_assigned = None
    order: tuple[str, ...] = ()
    if issue.assignees:
        try:
            times = _assigned_at(issue)
        except Exception as exc:
            log.exception("Security fix owners: no assignment time for %s", issue)
            error = f"#{issue.number}: {type(exc).__name__}"
        else:
            if times is None:
                error = f"#{issue.number}: no assignment found"
            else:
                assigned_at, last_assigned, order = times
    if assigned_at is None:
        # No owners, or none readable. Its alert counts as having a fix
        # PR, so an urgent one is followed up here on the alert's clock,
        # or it would appear in neither list.
        days = (
            settings.critical_follow_up_days
            if severity == "critical"
            else settings.alert_days
        )
        due = (
            severity in _URGENT
            and reported_at is not None
            and now - reported_at >= timedelta(days=days)
        )
    elif severity == "critical" and reported_at is not None:
        # VM-4 counts a Critical fix's 7 days from the report, so a late
        # assignment doesn't push the follow-up past the deadline.
        start = min(assigned_at, reported_at)
        due = now - start >= timedelta(days=settings.critical_follow_up_days)
    else:
        # A newly added owner gets their own follow_up_days before it's due.
        due = now - (last_assigned or assigned_at) >= timedelta(
            days=settings.follow_up_days
        )
    if not due:
        return None, error
    logins = tuple(user.login for user in issue.assignees)
    if assigned_at is not None:
        # Primary first: the order they were assigned, not GitHub's listing.
        logins = (*order, *(login for login in logins if login not in order))
    pr = FixPR(repo_slug, issue.number, issue.title, issue.html_url, logins)
    return FollowUp(pr, assigned_at, severity, reported_at), error


def _stuck(
    repo: Any,
    repo_slug: str,
    open_fixes: list[Any],
    now: datetime,
    settings: Settings,
) -> tuple[list[FollowUp], str | None, dict[int, str]]:
    """Return the fixes due a follow-up, the last read error if any, and each
    open fix's highest severity by PR number.

    Without alerts every assigned fix still gets its follow-up, on the
    non-Critical schedule; a fix whose assignment history can't be read is
    left out and reported.
    """
    error = None
    try:
        alerts = list(repo.get_dependabot_alerts(state="open"))
    except Exception as exc:
        log.exception("Security fix owners: failed to read alerts for %s", repo_slug)
        error = f"alerts: {getattr(exc, 'status', None) or type(exc).__name__}"
        alerts = []
    fixed, files_error = _alerts_fixed(repo, open_fixes, alerts)
    error = files_error or error
    follow_ups = []
    severities = {
        number: severity
        for number, alerts in fixed.items()
        if (severity := _highest(_severity(a) for a in alerts))
    }
    for issue in open_fixes:
        follow_up, issue_error = _follow_up(
            issue, repo_slug, fixed[issue.number], now, settings
        )
        error = issue_error or error
        if follow_up is not None:
            follow_ups.append(follow_up)
    return follow_ups, error, severities


def owner_comment(assignment: Assignment) -> str:
    """Return the PR comment telling the owners why they were assigned."""
    primary, *backup = assignment.owners
    comment = (
        f"@{primary.login} owns this dependency update ({_TRACKING_ISSUE})"
        + (f", with @{backup[0].login} as backup" if backup else "")
        + f". @{primary.login}: please review and merge it, or comment here if "
        "it can't go in."
        + (
            f" @{backup[0].login}: please step in if @{primary.login} is out."
            if backup
            else ""
        )
    )
    if team := [o for o in assignment.owners if o.from_team]:
        names, _ = _names(team)
        verb = "was" if len(team) == 1 else "were"
        comment += (
            f" {names} {verb} picked at random from the engineering teams, because "
            "this repo has too few developers with recent commits."
        )
    return comment


def _names(owners: Iterable[Owner]) -> tuple[str, str]:
    """Return "@a and @b" and the verb that agrees with it."""
    logins = [f"@{o.login}" for o in owners]
    return " and ".join(logins), "is" if len(logins) == 1 else "are"


def _repo_owners_sync(
    repo_slug: str, now: datetime, settings: Settings, team: list[str]
) -> RepoResult:
    """Pick (and when assigning, set) owners for *repo_slug*'s open fixes.

    A fix with two or more assignees is left alone; one with fewer gets the
    missing owners and a comment naming them. *team* is the fallback teams'
    members, used when the repo has fewer than two committers and to replace
    anyone GitHub drops while assigning.
    """
    since = now - timedelta(days=settings.committer_days)
    repo = _get_client().get_repo(repo_slug)
    # Open fixes are read without a date filter: `since` is "updated since",
    # and a fix nobody has touched for 90 days is the one most in need of an
    # owner. Turns come from the window only.
    open_fixes = _renovate_fixes(repo, state="open")
    issues = {
        issue.number: issue
        for issue in open_fixes
        if len(issue.assignees) < 2  # noqa: PLR2004
    }
    needing = sorted(
        (
            FixPR(
                repo_slug,
                issue.number,
                issue.title,
                issue.html_url,
                tuple(user.login for user in issue.assignees),
            )
            for issue in issues.values()
        ),
        key=lambda pr: pr.number,
    )
    result = RepoResult(repo_slug)
    # Before assigning, so a fix assigned in this pass isn't due a follow-up.
    try:
        result.follow_ups, result.follow_up_error, result.severities = _stuck(
            repo, repo_slug, open_fixes, now, settings
        )
    except Exception as exc:
        # Follow-ups must never cost a fix its owners.
        log.exception("Security fix owners: follow-ups failed for %s", repo_slug)
        result.follow_up_error = type(exc).__name__
    if not needing:
        return result
    turns: Counter[str] = Counter(
        user.login
        for issue in _renovate_fixes(repo, state="all", since=since)
        for user in issue.assignees
    )
    # GitHub silently drops an assignee without access to the repo (e.g. an
    # outside contributor whose fork PR was merged), so a committer outside the
    # fallback teams must pass its assignee check. Team members skip it: under
    # the App's token it says no to anyone whose org membership is private.
    members = set(team)
    if fixed := repo_owner_overrides().get(repo_slug):
        # A fixed list stands in for the committers, never-owners included.
        committers = [Owner(login) for login in fixed]
    else:
        committers = [
            owner
            for owner in recent_committers(
                repo.get_commits(since=since), never_owner_logins()
            )
            if owner.login in members or repo.has_in_assignees(owner.login)
        ]
    fallback: list[Owner] = []
    # With two or more committers every PR is planned without the teams
    # (they can still replace someone GitHub drops, in _assign_all).
    if len(committers) < 2:  # noqa: PLR2004
        slots = sum(
            max(
                0,
                2
                - len(pr.assignees)
                - sum(c.login not in pr.assignees for c in committers),
            )
            for pr in needing
        )
        # Someone assigned to one fix can still fill another, so assignees
        # aren't skipped here (pick_owners skips them per PR); fetch enough
        # extra people to cover them.
        assigned = {a for pr in needing for a in pr.assignees}
        skip = {c.login for c in committers}
        fallback = _fallback_owners(
            team, skip, slots + len(assigned & set(team)), turns
        )
    planned = pick_owners(needing, committers, turns, fallback)
    if not settings.assign:
        result.assignments = planned
        return result
    _assign_all(result, planned, issues, team, committers, turns)
    return result


def _assign_all(  # noqa: PLR0913
    result: RepoResult,
    planned: list[Assignment],
    issues: dict[int, Any],
    team: list[str],
    committers: list[Owner],
    turns: Counter[str],
) -> None:
    """Assign *planned* on GitHub, recording what happened in *result*."""
    # People GitHub dropped in this repo, and every turn taken this run, so a
    # replacement is neither someone already dropped nor the busiest person.
    unassignable: set[str] = set()
    taken = turns + Counter(login for a in planned for login in a.new_logins())
    for planned_assignment in planned:
        if not planned_assignment.new_logins():
            # Nobody new to add, e.g. the one assignee is the only candidate.
            result.assignments.append(planned_assignment)
            continue
        issue = issues[planned_assignment.pr.number]
        try:
            assignment, dropped = _assign(
                issue, planned_assignment, team, committers, unassignable, taken
            )
        except Exception as exc:
            log.exception("Security fix owners: failed to assign %s", issue)
            status = str(getattr(exc, "status", None) or type(exc).__name__)
            result.assign_failures.append((planned_assignment.pr, status))
            continue
        if dropped:
            # A slot nobody could fill; whoever GitHub kept is still an owner.
            result.assign_failures.append(
                (assignment.pr, f"not assigned: {', '.join(dropped)}")
            )
        if not assignment.new_logins():
            continue
        result.assignments.append(assignment)
        try:
            issue.create_comment(owner_comment(assignment))
        except Exception as exc:
            # The assignment stands and GitHub has notified the owners; the
            # comment only explains why, so it is reported and not retried.
            log.exception("Security fix owners: failed to comment on %s", assignment.pr)
            status = str(getattr(exc, "status", None) or type(exc).__name__)
            result.comment_failures.append((assignment.pr, status))


def _replacements(
    count: int,
    busy: set[str],
    committers: list[Owner],
    team: list[str],
    taken: Counter[str],
) -> list[Owner]:
    """Return up to *count* people outside *busy*: committers, then the teams.

    Committers go in the same order as pick_owners (fewest turns, then most
    commits), so a repo with a third committer doesn't fall back to the teams.
    """
    free = sorted(
        (c for c in committers if c.login not in busy),
        key=lambda c: (taken[c.login], -c.commits, c.login.lower()),
    )[:count]
    skip = busy | {c.login for c in committers}
    fresh = free + _fallback_owners(team, skip, count - len(free), taken)
    taken.update(o.login for o in fresh)
    return fresh


def _assign(  # noqa: PLR0913
    issue: Any,
    assignment: Assignment,
    team: list[str],
    committers: list[Owner],
    unassignable: set[str],
    taken: Counter[str],
) -> tuple[Assignment, list[str]]:
    """Assign *assignment*'s new owners, replacing anyone GitHub drops.

    GitHub silently leaves out an assignee without access to the repo (e.g. a
    contractor whose team isn't granted it). Each one dropped is added to
    *unassignable* and replaced, from the remaining committers first and then
    the teams, for up to _ASSIGN_TRIES calls. Returns the assignment as it
    ended (existing assignees plus the owners GitHub kept) and, when that is
    short of the plan, the people not assigned. Raises only when the first call
    fails; a later failure keeps whoever GitHub already has.
    """
    existing = set(assignment.pr.assignees)
    owners = list(assignment.owners)
    kept = set(existing)
    lost: list[str] = []
    for attempt in range(_ASSIGN_TRIES):
        gone = [
            o.login
            for o in owners
            if o.login in unassignable and o.login not in existing
        ]
        if gone:
            busy = unassignable | {o.login for o in owners}
            fresh = _replacements(len(gone), busy, committers, team, taken)
            lost += [login for login in gone if login not in lost]
            owners = [o for o in owners if o.login not in gone] + fresh
        logins = [o.login for o in owners if o.login not in kept]
        if not logins:
            break
        try:
            # The first in its own call, so the PR's history shows the primary
            # assigned first (read back by _assigned_at on later runs).
            issue.add_to_assignees(logins[0])
            if logins[1:]:
                issue.add_to_assignees(*logins[1:])
        except Exception:
            now_kept = {user.login for user in issue.assignees}
            if not attempt and now_kept <= kept:
                raise
            # Someone was already assigned (this try or an earlier one); keep
            # them as owners.
            log.exception("Security fix owners: failed to assign %s", issue)
            kept = now_kept
            break
        # add_to_assignees refreshes the issue from GitHub's reply, which
        # leaves out anyone GitHub dropped instead of rejecting.
        kept = {user.login for user in issue.assignees}
        if dropped := [login for login in logins if login not in kept]:
            log.warning("Security fix owners: GitHub dropped %s on %s", dropped, issue)
            unassignable.update(dropped)
    final = tuple(o for o in owners if o.login in kept)
    short = len(final) < len(assignment.owners)
    lost += [o.login for o in owners if o.login not in kept and o.login not in lost]
    return replace(assignment, owners=final), lost if short else []


def repo_owners(
    repo_slug: str, now: datetime, settings: Settings, team: list[str] | None = None
) -> RepoResult:
    """Like `_repo_owners_sync`, but a failure to read the repo is reported."""
    try:
        return _repo_owners_sync(repo_slug, now, settings, team or [])
    except Exception as exc:
        # A repo the App isn't installed on 404s; report it rather than
        # dropping the repo silently.
        log.exception("Security fix owners: failed for %s", repo_slug)
        status = getattr(exc, "status", None)
        return RepoResult(repo_slug, error=f"{status or type(exc).__name__}")


def run_sync(repos: Iterable[str], settings: Settings) -> list[RepoResult]:
    now = datetime.now(tz=UTC)
    team, team_errors = team_members(fallback_teams(), never_owner_logins())
    return [*team_errors, *(repo_owners(repo, now, settings, team) for repo in repos)]


def summarize(results: list[RepoResult], *, assign: bool) -> list[str]:
    """Return one log line per PR handled or repo failed, for the bot's logs."""
    verb = "assigned" if assign else "would assign (dry run)"
    lines = []
    for result in results:
        if result.error:
            lines.append(f"{result.repo}: couldn't read it ({result.error})")
        if result.follow_up_error:
            error = result.follow_up_error
            lines.append(f"{result.repo}: follow-ups may be incomplete ({error})")
        lines.extend(
            f"{pr.repo}#{pr.number}: couldn't assign owners ({status})"
            for pr, status in result.assign_failures
        )
        lines.extend(
            f"{pr.repo}#{pr.number}: assigned, but couldn't comment ({status})"
            for pr, status in result.comment_failures
        )
        for a in result.assignments:
            pr = f"{a.pr.repo}#{a.pr.number}"
            if not a.owners:
                lines.append(f"{pr}: no owner, no committer or team member to pick")
                continue
            owners = ", ".join(_describe(o, a.pr) for o in a.owners)
            short = "" if len(a.owners) > 1 else "; no second developer to pick"
            lines.append(f"{pr}: {verb} {owners}{short}")
    return lines


def _describe(owner: Owner, pr: FixPR) -> str:
    if owner.login in pr.assignees:
        return f"{owner.login} (already assigned)"
    return f"{owner.login} (team fallback)" if owner.from_team else owner.login


def standup_title(day: date) -> str:
    """Return hq's standup title for *day*, e.g. "Tuesday, December 15th, 2026"."""
    suffix = (
        "th"
        if 11 <= day.day <= 13  # noqa: PLR2004
        else {1: "st", 2: "nd", 3: "rd"}.get(day.day % 10, "th")
    )
    return f"{day:%A, %B} {day.day}{suffix}, {day.year}"


def _md(text: str) -> str:
    """Return repo-controlled *text* inert in GitHub Markdown.

    PR titles come from the repos: an `@scope/pkg` would mention a user or
    team, and brackets or HTML would become links or markup.
    """
    for char in "\\`*_[]<>|&$~":
        text = text.replace(char, f"\\{char}")
    # A word joiner after @ stops a mention, and after # an issue reference
    # (a backslash doesn't: `\\#5` still links). `&` is escaped so `&#64;`
    # can't decode to an @.
    return text.replace("@", "@\u2060").replace("#", "#\u2060")


def _pr_link(pr: FixPR) -> str:
    return f"[{_short(pr.repo)}#{pr.number}]({pr.url})"


# Above this many PRs a section is collapsed, e.g. on the first live day.
_OPEN_LIMIT = 10
_POLICY = "https://engineering.ol.mit.edu/policies/vulnerability-management/"
# Renovate's title wrapping, e.g. "chore(deps): update dependency x [security]".
_TITLE_NOISE = re.compile(r"^\w+\(deps\):\s*|\s*\[security\]\s*$", re.IGNORECASE)


def _intro(settings: Settings) -> str:
    """Return the comment's opening note, for developers new to this job."""
    return (
        "_Each open Renovate security fix gets a primary owner and a backup, "
        "taken in turn from the people who work on the repo. Primary: review and "
        "merge it, or comment "
        "on the PR if it can't go in. Backup: step in if the primary is out. "
        "Severity is the worst alert the PR fixes; the "
        f"[Vulnerability Management Policy]({_POLICY}) (VM-4) gives Critical "
        "fixes 7 days and High 30 days from the report to reach Production. "
        f"Past due means a Critical still open {settings.critical_follow_up_days} "
        f"days after its report, or a High still open {settings.follow_up_days} "
        "days after it was last assigned._"
    )


def discussion_text(
    results: list[RepoResult],
    now: datetime,
    *,
    assigned_for_real: bool = True,
    settings: Settings | None = None,
) -> str | None:
    """Return the standup comment for this pass, or None when there is nothing.

    Two sections: the fixes assigned in this pass, grouped by owner, and the
    fixes past due (Critical shown, High collapsed). A High fix that got owners
    in this pass starts its follow_up_days over, so it is only listed as
    assigned; a Critical one stays past due, since VM-4 counts from the report.
    """
    settings = settings or Settings()
    severities = {
        (r.repo, number): severity
        for r in results
        for number, severity in r.severities.items()
    }
    assigned = [a for r in results for a in r.assignments if a.new_logins()]
    # Dry-run picks weren't made, so past-due fixes keep their real owners.
    new_owners = (
        {(a.pr.repo, a.pr.number): a for a in assigned} if assigned_for_real else {}
    )
    follow_ups = sorted(
        (
            f
            for r in results
            for f in r.follow_ups
            if f.severity == "critical" or (f.pr.repo, f.pr.number) not in new_owners
        ),
        key=lambda f: f.reported_at or f.assigned_at or now,
    )
    if not assigned and not follow_ups:
        return None
    lines = [f"### [Security fixes]({_TRACKING_ISSUE})", "", _intro(settings)]
    if assigned:
        title = "Assigned today" if assigned_for_real else "Would assign (dry run)"
        lines += ["", *_by_owner(assigned, severities, title)]
    if follow_ups:
        lines += ["", *_past_due(follow_ups, new_owners, now)]
    return "\n".join(lines)


def _by_owner(
    assigned: list[Assignment], severities: Mapping[tuple[str, int], str], title: str
) -> list[str]:
    """Return the assigned fixes grouped by primary owner (see _grouped)."""
    rows = [
        (
            tuple(o.login for o in a.owners),
            sev := severities.get((a.pr.repo, a.pr.number)),
            _fix_line(a.pr, sev, tuple(o.login for o in a.owners)),
        )
        for a in assigned
    ]
    items, people = _grouped(rows, [a.pr for a in assigned])
    prs = "1 PR" if len(assigned) == 1 else f"{len(assigned)} PRs"
    heading = f"{title} ({prs}, {people})"
    return _section(heading, items, "####", collapse=len(assigned) > _OPEN_LIMIT)


def _past_due(
    follow_ups: list[FollowUp],
    new_owners: Mapping[tuple[str, int], Assignment],
    now: datetime,
) -> list[str]:
    """Return the past-due fixes grouped by primary owner, like _by_owner.

    Each line ends with when it was assigned and when its alert was reported.
    """
    rows = []
    for f in follow_ups:
        owners, when = _owners_and_when(f, new_owners, now)
        if f.reported_at:
            when.append(f"reported {_ago(now - f.reported_at)}")
        if (
            owners
            and f.assigned_at is None
            and (f.pr.repo, f.pr.number) not in new_owners
        ):
            # No readable history, so GitHub's unordered list can't say who's
            # primary: list everyone rather than guess.
            line = _fix_line(
                f.pr, f.severity, (), [f"assigned to {', '.join(owners)}", *when]
            )
            rows.append(((_PRIMARY_UNKNOWN,), f.severity, line))
        else:
            rows.append((owners, f.severity, _fix_line(f.pr, f.severity, owners, when)))
    items, _ = _grouped(rows, [f.pr for f in follow_ups])
    counts = Counter(f.severity for f in follow_ups)
    split = ", ".join(
        f"{counts[s]} {s.capitalize()}" for s in ("critical", "high") if counts[s]
    )
    heading = f"Past due ({len(follow_ups)}{': ' + split if split else ''})"
    # Never collapsed: it's the part to act on, and a long list is the point.
    return _section(heading, items, "####")


_PRIMARY_UNKNOWN = "Primary unknown"


def _owners_and_when(
    follow_up: FollowUp, new_owners: Mapping[tuple[str, int], Assignment], now: datetime
) -> tuple[tuple[str, ...], list[str]]:
    """Return a past-due fix's owners, primary first, and when they were assigned."""
    pr = follow_up.pr
    earlier = (
        f"assigned {_ago(now - follow_up.assigned_at)}"
        if follow_up.assigned_at
        else "assignment date unknown"
    )
    if assignment := new_owners.get((pr.repo, pr.number)):
        owners = tuple(o.login for o in assignment.owners)
        new = set(assignment.new_logins())
        if new >= set(owners):
            return owners, ["assigned today"]
        added = "backup added today" if owners[0] not in new else "added today"
        return owners, [earlier, added]
    if pr.assignees:
        return pr.assignees, [earlier]
    return (), []


def _grouped(
    rows: list[tuple[tuple[str, ...], str | None, str]], prs: list[FixPR]
) -> tuple[list[str], str]:
    """Return *rows* grouped under their primary owner, and "N people".

    Each row is (owners primary first, severity, line). Fixes with no owner come
    first, then the busiest primary; within a group, most severe first.
    """
    groups: dict[str, list[tuple[int, FixPR, str]]] = {}
    for (owners, severity, line), pr in zip(rows, prs, strict=True):
        key = owners[0] if owners else ""
        groups.setdefault(key, []).append((_rank(severity), pr, line))
    items = []
    for login, mine in sorted(
        groups.items(), key=lambda kv: (kv[0] != "", -len(kv[1]), kv[0].lower())
    ):
        items += ["", f"**{login or 'No owners yet'}** ({len(mine)})"]
        items += [
            line
            for _, _, line in sorted(
                mine, key=lambda m: (-m[0], m[1].repo, m[1].number)
            )
        ]
    named = len([g for g in groups if g])
    people = "1 person" if named == 1 else f"{named} people"
    return items[1:], people


def _rank(severity: str | None) -> int:
    """Return *severity*'s rank, Critical highest; a fix matching no alert is 0."""
    return _SEVERITIES.index(severity) + 1 if severity else 0


def _fix_line(
    pr: FixPR,
    severity: str | None,
    owners: tuple[str, ...],
    when: Iterable[str] = (),
) -> str:
    """Return one fix's line: severity, title, its backup, and *when* notes."""
    tag = f"{severity.capitalize()}: " if severity else ""
    # A lock file refresh's title says nothing about why it's a security fix.
    what = (
        "Lock file refresh, picks up fixed versions"
        if is_lockfile_title(pr.title)
        else _md(_TITLE_NOISE.sub("", pr.title))
    )
    what = what[:1].upper() + what[1:]
    if not owners:
        backup = ""
    elif len(owners) > 1:
        backup = f" (backup: {owners[1]})"
    else:
        backup = " (no backup)"
    tail = "".join(f", {w}" for w in when)
    return f"- {_pr_link(pr)} {tag}{what}{backup}{tail}"


def _section(
    title: str, items: list[str], heading: str | None, *, collapse: bool = False
) -> list[str]:
    # Callers decide by PR count: *items* includes owner headings and blanks.
    if collapse:
        return [
            f"<details><summary><b>{title}</b></summary>",
            "",
            *items,
            "",
            "</details>",
        ]
    return [f"{heading} {title}" if heading else f"**{title}**", "", *items]


_DISCUSSIONS_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    discussions(first: 50, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { id title url category { name } }
    }
  }
}
"""

_COMMENT_MUTATION = """
mutation($id: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $id, body: $body}) {
    comment { url }
  }
}
"""


def post_discussion_comment(text: str, day: date, settings: Settings) -> str:
    """Comment *text* on *day*'s standup discussion and return the comment's URL.

    Raises LookupError when that discussion doesn't exist (e.g. a holiday, or
    the standup workflow didn't run), so the caller logs it rather than posting
    somewhere else.
    """
    owner, name = settings.discussion_repo.split("/", 1)
    requester = _get_client().requester
    _, data = requester.graphql_query(
        _DISCUSSIONS_QUERY, {"owner": owner, "name": name}
    )
    repo = data["data"]["repository"]
    title = standup_title(day)
    discussion = next(
        (
            d
            for d in repo["discussions"]["nodes"]
            if d["title"] == title
            and d["category"]["name"] == settings.discussion_category
        ),
        None,
    )
    if discussion is None:
        msg = (
            f"no {settings.discussion_category} discussion titled {title!r} "
            f"in {settings.discussion_repo}"
        )
        raise LookupError(msg)
    _, data = requester.graphql_query(
        _COMMENT_MUTATION, {"id": discussion["id"], "body": text}
    )
    return data["data"]["addDiscussionComment"]["comment"]["url"]


def _ago(age: timedelta) -> str:
    return "1 day ago" if age.days == 1 else f"{age.days} days ago"


def _short(repo: str) -> str:
    return repo.removeprefix("mitodl/")
