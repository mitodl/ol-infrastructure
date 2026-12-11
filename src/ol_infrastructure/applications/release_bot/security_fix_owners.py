"""Assign two owners to every open security fix (hq#14414).

Renovate opens `[SECURITY]` and lock file maintenance PRs in the Secure SDLC
pilot repos, and nobody owns them, so they sit for weeks
(mitodl/mitxonline#4058). Once a weekday this makes sure each one has two
owners: people with commits on the repo's default branch in the last 90 days,
bots and non-developers excluded, taken in turn. When a repo has fewer than
two, random members of the fallback teams (FALLBACK_OWNER_TEAMS) fill the
gap. It assigns them on GitHub,
which notifies them, and comments on the PR saying why. The two are equal
owners; there is no primary. It posts nothing to Slack; Slack is for fixes
still open well after they were assigned, when Platform Engineering follows
up with both.

"In turn" needs no stored state. Every assignee on a Renovate fix PR from the
same window counts as one turn, and the person with the fewest turns goes
next. A restart or a missed day therefore picks up where it left off.

DRY RUN UNLESS `SECURITY_FIX_OWNERS_ASSIGN=true`. A dry run only logs what it
would assign, so the picks can be checked before anyone is assigned.

Every setting is an env var with a default, set from the release bot's Pulumi
config (`release_bot:security_fix_owners_*` in Pulumi.default.yaml); see
`load_settings`. The repos, the non-developers and the fallback teams are
lists in bridge.settings.security_fix_owners.

ITS OWN GITHUB APP, NOT ol-release-bot. ol-release-bot is an `always` bypass
actor on `baseline-default-branch`: it can push straight to a default branch
on every repo it is installed on. This job needs every pilot repo, including
libraries the release flow never touches, so reusing that App would extend
the push path to all of them. Its key is also shared with every Concourse
pipeline (`shared/github_app`). This App holds no bypass and only read access
plus Issues write and organization Members read (for the fallback teams),
which GitHub's App permissions docs list for adding
assignees (confirm on the live App before turning assigning on). Its
credentials are the
`SECURITY_FIXES_GITHUB_APP_*` env vars; without them the job does not start.
"""

import json
import logging
import os
import random
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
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
    )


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


@dataclass(frozen=True)
class Owner:
    login: str
    # The newest commit email, which slack_users.mention can resolve to a
    # Slack account for the follow-up posts.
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


@dataclass
class RepoResult:
    repo: str
    assignments: list[Assignment] = field(default_factory=list)
    # Reading the repo failed, so it has no assignments.
    error: str | None = None
    # Assigning failed for these PRs (with the HTTP status); left out of
    # `assignments`, which then lists only what actually happened.
    assign_failures: list[tuple[FixPR, str]] = field(default_factory=list)
    # Assigned, but the explanatory comment failed (e.g. the App can't comment).
    comment_failures: list[tuple[FixPR, str]] = field(default_factory=list)


def is_fix_title(title: str) -> bool:
    """Return whether a Renovate PR title is a security fix or a lock refresh.

    Titles vary with the repo's semantic-commit setting, which lowercases the
    whole title: "Update x [SECURITY]" becomes "chore(deps): update x
    [security]", and "Lock file maintenance" becomes "chore(deps): lock file
    maintenance". So match without case.
    """
    title = title.lower()
    return "[security]" in title or "lock file maintenance" in title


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
    repo: Any, members: list[str], skip: set[str], slots: int, turns: Counter[str]
) -> list[Owner]:
    """Return up to *slots* *members* who can be assigned in *repo*.

    Fewest *turns* in this repo first, random among equals. Members are
    checked one at a time, so a repo needing two people costs a couple of
    calls rather than one per team member.
    """
    found: list[Owner] = []
    # Picking people, not a secret, so the default generator is fine.
    shuffled = random.sample(members, len(members))
    # A stable sort keeps the random order among people with equal turns.
    for login in sorted(shuffled, key=lambda login: turns.get(login, 0)):
        if len(found) == slots:
            break
        if login not in skip and repo.has_in_assignees(login):
            found.append(Owner(login, from_team=True))
    return found


def _renovate_fixes(repo: Any, **filters: Any) -> list[Any]:
    """Return *repo*'s Renovate security and lock file PRs matching *filters*."""
    return [
        issue
        for issue in repo.get_issues(creator=_RENOVATE, **filters)
        if issue.pull_request is not None and is_fix_title(issue.title)
    ]


def owner_comment(assignment: Assignment) -> str:
    """Return the PR comment telling the owners why they were assigned."""
    names, verb = _names(assignment.owners)
    comment = (
        f"{names} {verb} assigned to this dependency update ({_TRACKING_ISSUE}). "
        "Please review and merge it, or comment here if it can't go in."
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
    members, used only when the repo has fewer than two committers.
    """
    since = now - timedelta(days=settings.committer_days)
    repo = _get_client().get_repo(repo_slug)
    # Open fixes are read without a date filter: `since` is "updated since",
    # and a fix nobody has touched for 90 days is the one most in need of an
    # owner. Turns come from the window only.
    issues = {
        issue.number: issue
        for issue in _renovate_fixes(repo, state="open")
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
    if not needing:
        return result
    turns: Counter[str] = Counter(
        user.login
        for issue in _renovate_fixes(repo, state="all", since=since)
        for user in issue.assignees
    )
    # GitHub silently drops an assignee without access to the repo (e.g. an
    # outside contributor whose fork PR was merged), so only offer people who
    # can be assigned.
    committers = [
        owner
        for owner in recent_committers(
            repo.get_commits(since=since), never_owner_logins()
        )
        if repo.has_in_assignees(owner.login)
    ]
    fallback: list[Owner] = []
    # With two or more committers every PR can be filled without the teams.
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
            repo, team, skip, slots + len(assigned & set(team)), turns
        )
    planned = pick_owners(needing, committers, turns, fallback)
    if not settings.assign:
        result.assignments = planned
        return result
    for assignment in planned:
        logins = assignment.new_logins()
        if not logins:
            # Nobody new to add, e.g. the one assignee is the only candidate.
            result.assignments.append(assignment)
            continue
        issue = issues[assignment.pr.number]
        try:
            issue.add_to_assignees(*logins)
        except Exception as exc:
            log.exception("Security fix owners: failed to assign %s", assignment.pr)
            status = str(getattr(exc, "status", None) or type(exc).__name__)
            result.assign_failures.append((assignment.pr, status))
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
    return result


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
                lines.append(f"{pr}: no owner, no assignable committer or team member")
                continue
            owners = ", ".join(_describe(o, a.pr) for o in a.owners)
            short = "" if len(a.owners) > 1 else "; no second developer to pick"
            lines.append(f"{pr}: {verb} {owners}{short}")
    return lines


def _describe(owner: Owner, pr: FixPR) -> str:
    if owner.login in pr.assignees:
        return f"{owner.login} (already assigned)"
    return f"{owner.login} (team fallback)" if owner.from_team else owner.login
