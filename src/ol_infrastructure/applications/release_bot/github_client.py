"""GitHub API client for the release bot, backed by PyGithub.

Authenticates as a GitHub App installation only -- no PAT fallback. The App
fields (GITHUB_APP_ID / GITHUB_APP_INSTALLATION_ID / GITHUB_APP_PRIVATE_KEY)
line up with the same App credentials Concourse's `github-issues` resource
type accepts via `auth_method="app"` (see
`ol_concourse.lib.resources.github_issues`), so both consumers are pointed at
one GitHub App installation instead of each holding a separate long-lived
PAT. PyGithub's `AppInstallationAuth` mints and refreshes installation tokens
on its own, so no manual token-refresh bookkeeping is needed here.
"""

import asyncio
import itertools
import logging
import os
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any

from github import Auth, Github, GithubException, UnknownObjectException

log = logging.getLogger(__name__)

# Month and day are NOT zero-padded: the release resource emits PEP 440
# calver (2026.8.3.1, not 2026.08.03.1) because uv and other modern Python
# tooling reject leading zeros. This pattern required \d{2} for both, so it
# matched no tag any current release has ever produced -- the baseline lookup
# found no calver tag and release notes silently degraded to "the last 50
# commits of all history". The old fixtures hid it by testing with padded tags.
_RELEASE_TAG_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)$")
# The release resource records an abandoned or superseded version as
# ``abandoned/<version>`` so it is never cut again.
_ABANDONED_TAG_PREFIX = "abandoned/"
# The legacy release-script's tags (v0.37.3), which the release resource falls
# back to as a baseline until an app's first calver release. Same pattern as
# the resource's SEMVER_PATTERN.
_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
# Commits the release resource authors for a release, excluded from release
# notes so a finished release does not read as unreleased work.
_RELEASE_MACHINERY_RE = re.compile(
    r"^(Release|Merge releases/)\s*\d{4}\.\d{1,2}\.\d{1,2}\.\d+$"
)
_RELEASE_BRANCH_PREFIX = "releases/"
# The two ways a merged PR names itself on the default branch: a squash merge
# appends " (#123)" to the PR title, and a merge commit's subject is
# "Merge pull request #123 from <owner>/<branch>" with the PR title as the
# first body line. Release notes need the number so they can link the PR --
# the release resource fills commits.json from the PR API instead, one call
# per commit, which is more than a Slack reply should cost.
_SQUASH_PR_RE = re.compile(r"\s*\(#(?P<number>\d+)\)$")
_MERGE_PR_RE = re.compile(r"^Merge pull request #(?P<number>\d+) from \S+$")
_CHECKLIST_LINE_RE = re.compile(r"^- \[( |x)\]", re.IGNORECASE)
# A checklist item is "- [ ] <description> by <author>". The description can
# itself contain " by ", so the greedy .* deliberately binds to the *last*
# occurrence, which is the one the release resource wrote.
_UNCHECKED_ITEM_RE = re.compile(r"^- \[ \]\s+(?P<item>.*)\s+by\s+(?P<author>\S+)\s*$")
# Matches the "## Release <version>" header the release resource's
# _build_checklist() writes at the top of the issue body. The issue *title*
# is always just "Release {app_name}" with no version -- the version only
# ever appears here.
_VERSION_HEADER_RE = re.compile(r"^## Release (?P<version>\S+)", re.MULTILINE)

# Release issue labels. Each records that something happened, and nothing
# removes one, so an issue collects them; `release_state` resolves them by
# precedence. The legacy unprefixed names are read too, so renaming the labels
# in a repository never hides an issue from the bot. Labels other components
# write are best-effort: a missing label never means the thing did not happen.
#
# The QA job's issue put labels every release issue.
RELEASE_LABELS = ("ops:release", "release")
# Applied once a release issue's checklist is fully checked, so subsequent
# polls don't re-notify Slack every cycle. Not a gate signal itself -- purely
# a "have we already posted about this" marker for the bot.
PROMOTE_READY_LABEL = "ops:promote-ready"
PROMOTE_READY_LABELS = (PROMOTE_READY_LABEL, "promote-ready")
# The release gate's get labels an issue a Production build took.
CONSUMED_LABEL = "ops:consumed"
# The Production job labels an issue its assert-gate-names-deploy refused:
# the approval no longer matched what would deploy, so nothing deployed.
REFUSED_LABEL = "ops:refused"
# The abandon job and the QA job's supersede step label an issue they retire.
ABANDONED_LABELS = ("ops:abandoned", "abandoned")
# Waives the checklist: Production's assert-gate-names-deploy refuses an issue
# closed with unchecked boxes unless it carries this label. Kept in step with
# OVERRIDE_LABEL in that script. `/doof promote <app> override <reason>` adds it.
CHECKLIST_OVERRIDE_LABEL = "ops:skip-checklist"

# Highest precedence first.
_STATE_LABELS = (
    ("abandoned", ABANDONED_LABELS),
    ("refused", (REFUSED_LABEL,)),
    ("consumed", (CONSUMED_LABEL,)),
    ("promote-ready", PROMOTE_READY_LABELS),
    ("release", RELEASE_LABELS),
)

# Cap on tags scanned when picking the release baseline. Selection sorts by
# parsed version rather than trusting GitHub's tag ordering, so this must cover
# *all* release tags to be correct -- truncating an unordered listing can hide
# the highest tag and silently restore the stale-baseline bug. Set high enough
# that release repositories never reach it; hitting it is logged, not silent.
_TAG_SCAN_LIMIT = 5000
_COMMIT_LIST_LIMIT = 50

_client: Github | None = None


def _build_auth(prefix: str = "GITHUB_APP") -> Auth.Auth:
    """Return installation auth from the ``<prefix>_*`` env vars.

    *prefix* lets security_fix_owners.py authenticate as its own App, which holds
    none of this App's ruleset bypass (see that module's docstring).
    """
    app_id = os.environ.get(f"{prefix}_ID", "").strip()
    installation_id = os.environ.get(f"{prefix}_INSTALLATION_ID", "").strip()
    private_key = os.environ.get(f"{prefix}_PRIVATE_KEY", "").strip()
    if not (app_id and installation_id and private_key):
        msg = (
            f"{prefix}_ID, {prefix}_INSTALLATION_ID, and "
            f"{prefix}_PRIVATE_KEY must all be set"
        )
        raise RuntimeError(msg)
    try:
        app_id_int = int(app_id)
        installation_id_int = int(installation_id)
    except ValueError as exc:
        msg = (
            f"{prefix}_ID and {prefix}_INSTALLATION_ID must be numeric "
            f"(got {prefix}_ID={app_id!r}, "
            f"{prefix}_INSTALLATION_ID={installation_id!r})"
        )
        raise RuntimeError(msg) from exc
    return Auth.AppAuth(app_id_int, private_key).get_installation_auth(
        installation_id_int
    )


def _get_client() -> Github:
    global _client  # noqa: PLW0603
    if _client is None:
        base_url = os.environ.get("GITHUB_API_BASE_URL", "").strip()
        if base_url:
            _client = Github(auth=_build_auth(), base_url=base_url)
        else:
            _client = Github(auth=_build_auth())
    return _client


def release_tag_sort_key(tag: str) -> tuple[int, int, int, int]:
    """Return a sortable tuple for a YYYY.M.D.N tag, or zeros if unparseable."""
    match = _RELEASE_TAG_RE.match(tag)
    if not match:
        return (0, 0, 0, 0)
    year, month, day, build = (int(part) for part in match.groups())
    return (year, month, day, build)


def _semver_sort_key(tag: str) -> tuple[int, int, int]:
    """Return a sortable tuple for a vX.Y.Z or X.Y.Z tag, or zeros if unparseable."""
    match = _SEMVER_TAG_RE.match(tag)
    if not match:
        return (0, 0, 0)
    major, minor, patch = (int(part) for part in match.groups())
    return (major, minor, patch)


def _release_tags(repo: Any) -> tuple[list[str], list[str], list[str]]:
    """Return *repo*'s YYYY.M.D.N tags, semver tags and abandoned versions.

    All up to `_TAG_SCAN_LIMIT` tags. The abandoned versions come from the
    release resource's ``abandoned/<version>`` tags.

    Ordering from `get_tags()` is not documented to be chronological, so the
    whole listing has to be considered before picking a maximum -- a truncated
    scan can omit the highest tag and reinstate the stale baseline this is
    meant to fix.
    """
    scanned = 0
    tags = []
    semver_tags = []
    abandoned = []
    for tag in itertools.islice(repo.get_tags(), _TAG_SCAN_LIMIT):
        scanned += 1
        if _RELEASE_TAG_RE.match(tag.name):
            tags.append(tag.name)
        elif _SEMVER_TAG_RE.match(tag.name):
            semver_tags.append(tag.name)
        elif tag.name.startswith(_ABANDONED_TAG_PREFIX) and _RELEASE_TAG_RE.match(
            tag.name.removeprefix(_ABANDONED_TAG_PREFIX)
        ):
            abandoned.append(tag.name.removeprefix(_ABANDONED_TAG_PREFIX))
    if scanned == _TAG_SCAN_LIMIT:
        log.warning(
            "Stopped scanning tags at the %s-tag cap; the release baseline may "
            "be wrong because GitHub's tag order is not version-ordered",
            _TAG_SCAN_LIMIT,
        )
    return tags, semver_tags, abandoned


def _release_baseline(repo: Any) -> str | None:
    """Return the tag the next release is cut against, or None if none exists.

    That is the highest YYYY.M.D.N tag, or before an app's first calver release,
    its highest semver tag. The fallback mirrors the release resource's
    ``semver_tag_fallback``, which k8s_apps sets for every release-resource app.
    Without it a repo moving off the legacy pipeline reads as never released,
    and the preview lists its whole history as the next release.
    """
    tags, semver_tags, _ = _release_tags(repo)
    if tags:
        return max(tags, key=release_tag_sort_key)
    if semver_tags:
        return max(semver_tags, key=_semver_sort_key)
    return None


def next_release_version(tags: list[str], today: date) -> str:
    """Return the next YYYY.M.D.N version for *today*.

    Mirrors the release resource's own computation so a preview can report the
    version a release *would* get without triggering anything. Month and day
    are unpadded for PEP 440.
    """
    max_n = 0
    for tag in tags:
        match = _RELEASE_TAG_RE.match(tag)
        if match and tuple(int(p) for p in match.groups()[:3]) == (
            today.year,
            today.month,
            today.day,
        ):
            max_n = max(max_n, int(match.group(4)))
    return f"{today.year}.{today.month}.{today.day}.{max_n + 1}"


def _is_release_machinery(message: str) -> bool:
    """Return True for the commits the release resource itself authors."""
    subject = (message.splitlines() or [""])[0]
    return bool(_RELEASE_MACHINERY_RE.match(subject.strip()))


def pull_request(message: str) -> tuple[int | None, str]:
    """Return the PR number a commit message names, and the PR's title.

    The number is None for a commit that did not come from a PR (or whose
    message does not say so); the title is then the commit subject.
    """
    lines = message.splitlines() or [""]
    subject = lines[0].strip()
    if match := _MERGE_PR_RE.match(subject):
        # The merge subject names only the branch; the PR title, when GitHub
        # wrote one, is the first non-blank body line.
        body = [line.strip() for line in lines[1:] if line.strip()]
        return int(match.group("number")), body[0] if body else subject
    if match := _SQUASH_PR_RE.search(subject):
        return int(match.group("number")), subject[: match.start()]
    return None, subject


def _merged_by_pull_requests(raw_commits: list[Any]) -> set[str]:
    """Return the SHAs a PR merge commit in *raw_commits* brought in.

    A merge commit's PR is listed under the merge commit itself (see
    `pull_request`), but the range also holds the commits it merged, so the
    change would be listed twice: once linked to the PR, once as a bare SHA.
    Those commits are what is reachable from the merge's other parents but
    not from its first, the branch it was merged into. Only commits in the
    list are walked; `parents` comes with each commit, so this costs no API
    calls.

    Only the outermost PR merges count. Whatever a nested PR merge brought in
    that its outer one also hides is hidden already, and the rest is on the
    outer merge's first side: a PR syncing main into a feature branch brings
    in main's own commits, which must stay listed.
    """
    parents = {c.sha: [p.sha for p in c.parents] for c in raw_commits}

    def reachable(starts: list[str]) -> set[str]:
        seen: set[str] = set()
        stack = [sha for sha in starts if sha in parents]
        while stack:
            sha = stack.pop()
            if sha not in seen:
                seen.add(sha)
                stack += [p for p in parents[sha] if p in parents]
        return seen

    brought_in: dict[str, set[str]] = {}
    for commit in raw_commits:
        subject = (commit.commit.message.splitlines() or [""])[0].strip()
        commit_parents = parents[commit.sha]
        # Other merges (a branch merged without a PR) keep their commits: the
        # merge's own subject says nothing about what they contain.
        if len(commit_parents) > 1 and _MERGE_PR_RE.match(subject):
            brought_in[commit.sha] = reachable(commit_parents[1:]) - reachable(
                commit_parents[:1]
            )
    nested = set().union(*brought_in.values())
    return set().union(*(shas for sha, shas in brought_in.items() if sha not in nested))


def _commits_since_last_tag_sync(repo_slug: str) -> dict[str, Any]:
    """Return up to ``_COMMIT_LIST_LIMIT`` unreleased commits, and how many more.

    ``omitted`` counts the commits past the cap that were not listed, so a
    caller can say the list is truncated instead of under-reporting the
    release. It is None when the count is unknown: with no release tag the
    "range" is the whole history, and only the cap's worth is fetched.
    """
    repo = _get_client().get_repo(repo_slug)
    latest_tag = _release_baseline(repo)

    omitted: int | None
    if latest_tag:
        # A "diverged" comparison still lists the branch's commits since the
        # merge base -- which is the case while a hotfix is in flight, since
        # its tag sits on a cherry-pick off main. Treating diverged as empty
        # reported "nothing to release" there with commits waiting on main.
        comparison = repo.compare(latest_tag, repo.default_branch)
        raw_commits = list(itertools.islice(comparison.commits, _COMMIT_LIST_LIMIT))
        # total_commits counts the whole range, so this is exact. Release
        # machinery among the omitted commits is counted too, since filtering
        # it would mean fetching the commits the cap exists to skip.
        omitted = max(comparison.total_commits - len(raw_commits), 0)
    else:
        raw_commits = list(itertools.islice(repo.get_commits(), _COMMIT_LIST_LIMIT))
        omitted = None if len(raw_commits) == _COMMIT_LIST_LIMIT else 0

    merged = _merged_by_pull_requests(raw_commits)
    commits = [
        {
            "sha": c.sha,
            "message": c.commit.message,
            "author": c.commit.author.name,
            "url": c.html_url,
        }
        for c in raw_commits
        # "Release X" / "Merge releases/X" land on the default branch *after*
        # the tag (which sits on the pre-bump HEAD), so without this every
        # finished release reads as two commits waiting to be released.
        if not _is_release_machinery(c.commit.message) and c.sha not in merged
    ]
    return {"commits": commits, "omitted": omitted, "since": latest_tag}


def _in_flight_release_sync(repo_slug: str) -> dict[str, Any] | None:
    """Return the release that was cut but has not yet shipped, or None.

    A release is in flight while its ``releases/YYYY.M.D.N`` branch exists --
    the release resource creates it on ``action: create`` and deletes it on
    ``action: finish``/``abandon``. A branch that outlives its production
    deploy means the finish step never completed.
    """
    repo = _get_client().get_repo(repo_slug)
    versions = []
    for branch in repo.get_branches():
        if not branch.name.startswith(_RELEASE_BRANCH_PREFIX):
            continue
        version = branch.name[len(_RELEASE_BRANCH_PREFIX) :]
        if _RELEASE_TAG_RE.match(version):
            versions.append((version, branch))
    if not versions:
        return None
    version, branch = max(versions, key=lambda pair: release_tag_sort_key(pair[0]))
    return {
        "version": version,
        "branch": branch.name,
        "url": f"https://github.com/{repo_slug}/tree/{branch.name}",
        "cut_at": _branch_commit_date(branch),
    }


def _release_branch_exists_sync(repo_slug: str, version: str) -> bool:
    # Same filter as _in_flight_release_sync: only a version names a release.
    if not _RELEASE_TAG_RE.match(version):
        return False
    name = f"{_RELEASE_BRANCH_PREFIX}{version}"
    repo = _get_client().get_repo(repo_slug)
    return any(branch.name == name for branch in repo.get_branches())


async def release_branch_exists(repo_slug: str, version: str) -> bool:
    """Return whether ``releases/<version>`` exists, i.e. *version* is in flight.

    Unlike :func:`in_flight_release`, which names only the newest release in
    flight, this asks about one version.
    """
    return await asyncio.to_thread(_release_branch_exists_sync, repo_slug, version)


def _branch_commit_date(branch: Any) -> datetime | None:
    """Return the branch tip's authored date, or None if unavailable.

    Reaching through to the commit can cost an extra API call and is only ever
    used to say "cut N days ago", so a failure here must not take down the
    in-flight report it decorates.
    """
    try:
        return branch.commit.commit.author.date
    except Exception:  # noqa: BLE001
        log.debug("Could not read commit date for branch %s", branch.name)
        return None


def _release_preview_sync(repo_slug: str) -> dict[str, Any]:
    """Return what the next release would contain, without creating anything."""
    repo = _get_client().get_repo(repo_slug)
    tags, _, abandoned = _release_tags(repo)
    unreleased = _commits_since_last_tag_sync(repo_slug)
    return {
        # The resource never re-cuts an abandoned version, so neither may this.
        "version": next_release_version(
            [*tags, *abandoned], datetime.now(tz=UTC).date()
        ),
        "since": unreleased["since"],
        "commits": unreleased["commits"],
        "omitted": unreleased["omitted"],
        "in_flight": _in_flight_release_sync(repo_slug),
    }


async def in_flight_release(repo_slug: str) -> dict[str, Any] | None:
    """Return the cut-but-unshipped release for *repo_slug*, or None."""
    return await asyncio.to_thread(_in_flight_release_sync, repo_slug)


async def release_preview(repo_slug: str) -> dict[str, Any]:
    """Return the next version, its commits, and any in-flight release."""
    return await asyncio.to_thread(_release_preview_sync, repo_slug)


async def commits_since_last_tag(repo_slug: str) -> dict[str, Any]:
    """Return commits on the default branch since the release baseline.

    The result is ``{"commits": [...], "omitted": int | None, "since": str |
    None}``; see :func:`_commits_since_last_tag_sync` for what ``omitted``
    means and :func:`_release_baseline` for how ``since`` is chosen.

    Uses the compare API (base=tag, head=branch) so only commits *after* the
    tag are returned -- get_commits(sha=...) walks history *starting from*
    that SHA (i.e. ancestors), which is the opposite of what we want.
    """
    return await asyncio.to_thread(_commits_since_last_tag_sync, repo_slug)


def release_state(labels: Iterable[str]) -> str | None:
    """Return what *labels* say happened to a release issue, or None.

    One of ``abandoned``, ``refused``, ``consumed``, ``promote-ready`` and
    ``release``: the highest-precedence one present, since an issue carries
    every label written to it. ``refused`` with ``consumed`` means Production
    took the issue and refused it.
    """
    present = set(labels)
    for state, names in _STATE_LABELS:
        if present.intersection(names):
            return state
    return None


def _release_issues(repo, limit: int, **filters: Any) -> list[Any]:
    """Return up to *limit* issues labelled with any release label, newest first.

    The issues API ANDs the labels it is given, so each name is its own query.
    Each is capped at *limit*, so the merge is the newest *limit* of either.
    """
    found = {}
    for label in RELEASE_LABELS:
        listed = repo.get_issues(
            labels=[label], sort="created", direction="desc", **filters
        )
        for issue in itertools.islice(listed, limit):
            found[issue.number] = issue
    return sorted(found.values(), key=lambda issue: issue.number, reverse=True)[:limit]


def _open_release_issues_sync(repo_slug: str) -> list[dict[str, Any]]:
    repo = _get_client().get_repo(repo_slug)
    return [
        {
            "number": i.number,
            "title": i.title,
            "url": i.html_url,
            "body": i.body or "",
            "labels": [lbl.name for lbl in i.labels],
        }
        for i in _release_issues(repo, 10, state="open")
    ]


async def open_release_issues(repo_slug: str) -> list[dict[str, Any]]:
    """Return open GitHub Issues labelled with any of `RELEASE_LABELS`."""
    return await asyncio.to_thread(_open_release_issues_sync, repo_slug)


def checklist_status(body: str) -> tuple[int, int]:
    """Return (checked_count, total_count) of checklist lines in an issue body."""
    total = 0
    checked = 0
    for line in body.splitlines():
        match = _CHECKLIST_LINE_RE.match(line)
        if match:
            total += 1
            if match.group(1).lower() == "x":
                checked += 1
    return checked, total


def is_fully_checked(body: str) -> bool:
    """Return True if the body has at least one checklist line and all are checked."""
    checked, total = checklist_status(body)
    return total > 0 and checked == total


def unchecked_items(body: str) -> list[str]:
    """Return the unchecked checklist lines in an issue body, as written."""
    return [
        line.rstrip()
        for line in body.splitlines()
        if (match := _CHECKLIST_LINE_RE.match(line)) and match.group(1) == " "
    ]


def unchecked_authors(body: str) -> set[str]:
    """Return the authors who still have unchecked items in a checklist body.

    The release resource writes each item as "- [ ] <description> by
    <author>", where <author> is the commit author's email. This is what makes
    "still waiting on ..." possible instead of a bare unchecked count.
    """
    authors = set()
    for line in body.splitlines():
        match = _UNCHECKED_ITEM_RE.match(line.rstrip())
        if match:
            authors.add(match.group("author"))
    return authors


def extract_version(body: str) -> str | None:
    """Return the release version from a checklist body's "## Release X" header."""
    match = _VERSION_HEADER_RE.search(body)
    return match.group("version") if match else None


def _add_issue_label_sync(repo_slug: str, issue_number: int, label: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    repo.get_issue(issue_number).add_to_labels(label)


async def add_issue_label(repo_slug: str, issue_number: int, label: str) -> None:
    """Add a label to the given issue. Idempotent -- GitHub dedupes existing labels."""
    await asyncio.to_thread(_add_issue_label_sync, repo_slug, issue_number, label)


def _close_release_issue_sync(repo_slug: str, issue_number: int, comment: str) -> None:
    issue = _get_client().get_repo(repo_slug).get_issue(issue_number)
    issue.create_comment(comment)
    issue.edit(state="closed")


async def close_release_issue(repo_slug: str, issue_number: int, comment: str) -> None:
    """Add a comment and close the given issue (approves the Production deploy).

    Closing the release issue is the entire production promotion mechanism --
    Concourse's github-issues resource polls for closed issues.
    """
    await asyncio.to_thread(_close_release_issue_sync, repo_slug, issue_number, comment)


def _ensure_label(repo: Any, name: str) -> None:
    """Create label *name* in *repo* unless it exists.

    What GitHub does when an issue is given a label the repository lacks is
    undocumented, so the label is created first, as label_gate_issue.py does.
    """
    try:
        repo.get_label(name)
    except UnknownObjectException:
        try:
            repo.create_label(
                name,
                "d93f0b",
                "Production deploys this release issue with unchecked boxes.",
            )
        except GithubException as error:
            if error.status != 422:  # noqa: PLR2004
                raise  # 422: created meanwhile by another writer


def _override_and_close_sync(repo_slug: str, issue_number: int, comment: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    issue = repo.get_issue(issue_number)
    _ensure_label(repo, CHECKLIST_OVERRIDE_LABEL)
    # Someone may have waived it by hand already; a failure here leaves that be.
    had_label = any(label.name == CHECKLIST_OVERRIDE_LABEL for label in issue.labels)
    posted = None
    labelling = False
    closing = False
    try:
        # The record goes first, so a waiver is never on the issue without
        # it: rolled back or not, a label always has its comment.
        posted = issue.create_comment(comment)
        labelling = True
        issue.add_to_labels(CHECKLIST_OVERRIDE_LABEL)
        labels = {label.name for label in repo.get_issue(issue_number).labels}
        if CHECKLIST_OVERRIDE_LABEL not in labels:
            msg = (
                f"{CHECKLIST_OVERRIDE_LABEL} did not stick on "
                f"{repo_slug}#{issue_number}"
            )
            raise RuntimeError(msg)  # noqa: TRY301
        closing = True
        issue.edit(state="closed")
    except Exception:
        # A failed close may still have landed, and undoing one that did
        # would leave a Production deploy with no waiver and no record.
        state = _issue_state(repo, repo_slug, issue_number) if closing else "open"
        if state == "closed":
            log.warning(
                "Closing %s#%s raised, but it closed; keeping the override",
                repo_slug,
                issue_number,
            )
            return
        if state != "open":
            log.exception(
                "Cannot tell whether %s#%s closed; leaving its override in place",
                repo_slug,
                issue_number,
            )
            raise
        # A waiver left on an open issue would let a later hand close skip
        # the checklist, and a comment left behind would claim a promotion
        # that never happened.
        _undo_override(
            issue, repo_slug, remove_label=labelling and not had_label, comment=posted
        )
        raise


def _issue_state(repo: Any, repo_slug: str, issue_number: int) -> str | None:
    """Re-read the issue's state, or None if GitHub cannot say."""
    try:
        return repo.get_issue(issue_number).state
    except Exception:
        log.exception("Failed to re-read %s#%s", repo_slug, issue_number)
        return None


def _undo_override(
    issue: Any, repo_slug: str, *, remove_label: bool, comment: Any
) -> None:
    """Best-effort rollback of a failed override; each step is logged, not raised.

    The comment goes only once the bot's label is off: a waiver with no
    comment would let a later hand close skip the checklist with no record
    of who waived it or why.
    """

    def attempt(what: str, step: Any) -> bool:
        try:
            step()
        except Exception:
            log.exception(
                "Failed to %s on %s#%s after a failed override",
                what,
                repo_slug,
                issue.number,
            )
            return False
        return True

    if remove_label and not attempt(
        "remove the label", lambda: issue.remove_from_labels(CHECKLIST_OVERRIDE_LABEL)
    ):
        return
    if comment is not None:
        attempt("delete the comment", comment.delete)


async def override_and_close(repo_slug: str, issue_number: int, comment: str) -> None:
    """Close a release issue with its checklist waived (approves Production).

    The audit comment goes on first, then the label, which is read back
    before the close: the gate reads labels when the close fires it, so a
    close without the label would be refused after the bot had announced
    the release. Commenting first means a failure part way, even one whose
    rollback also fails, never leaves the waiver without its record. The
    label is added rather than set with the close in one update, because
    setting labels replaces them all, and would drop one added meanwhile,
    such as the abandon job's.

    A close that raises but landed anyway counts as done. When the issue's
    state cannot be re-read, the label and comment are left in place and
    the error is raised.
    """
    await asyncio.to_thread(_override_and_close_sync, repo_slug, issue_number, comment)


def _refused_release_issues_sync(
    repo_slug: str, since: datetime
) -> list[dict[str, Any]]:
    repo = _get_client().get_repo(repo_slug)
    # Every issue in the window, not a capped page: the listing is in creation
    # order, so a cap could drop an older issue that has just been refused,
    # poll after poll. The label and *since* already keep the query small.
    issues = repo.get_issues(state="closed", labels=[REFUSED_LABEL], since=since)
    return [
        {
            "number": i.number,
            "title": i.title,
            "url": i.html_url,
            "body": i.body or "",
            "labels": [lbl.name for lbl in i.labels],
            "updated_at": i.updated_at,
        }
        for i in issues
        if i.pull_request is None
    ]


async def refused_release_issues(
    repo_slug: str, since: datetime
) -> list[dict[str, Any]]:
    """Return closed issues labelled `REFUSED_LABEL` and updated since *since*."""
    return await asyncio.to_thread(_refused_release_issues_sync, repo_slug, since)


def _closed_release_issues_sync(
    repo_slug: str, since: datetime
) -> list[dict[str, Any]]:
    repo = _get_client().get_repo(repo_slug)
    # Uncapped for the same reason as _refused_release_issues_sync. The issues
    # API ANDs the labels it is given, so each name is its own query.
    found = {}
    for label in RELEASE_LABELS:
        for issue in repo.get_issues(state="closed", labels=[label], since=since):
            if issue.pull_request is None:
                found[issue.number] = issue
    return [
        {
            "number": i.number,
            "title": i.title,
            "url": i.html_url,
            "labels": [lbl.name for lbl in i.labels],
            "closed_at": i.closed_at,
        }
        for i in sorted(found.values(), key=lambda i: i.number, reverse=True)
    ]


async def closed_release_issues(
    repo_slug: str, since: datetime
) -> list[dict[str, Any]]:
    """Return closed issues with any of `RELEASE_LABELS`, updated since *since*."""
    return await asyncio.to_thread(_closed_release_issues_sync, repo_slug, since)


def _deployment_created_since_sync(
    repo_slug: str, environment: str, version: str, since: datetime
) -> bool:
    repo = _get_client().get_repo(repo_slug)
    # The API lists a ref's deployments newest first, so the first one created
    # before *since* ends the search.
    for deployment in repo.get_deployments(ref=version, environment=environment):
        return deployment.created_at >= since
    return False


async def deployment_created_since(
    repo_slug: str, environment: str, version: str, since: datetime
) -> bool:
    """Return whether a *version* Deployment to *environment* began at or after *since*.

    Any status counts, and the time is when the Deployment was created, which
    the pipeline does as the deploy starts: a deploy that began before *since*
    and finished after it does not count.
    """
    return await asyncio.to_thread(
        _deployment_created_since_sync, repo_slug, environment, version, since
    )


# Environments the release pipeline creates GitHub Deployments for (see
# _define_release_resources in
# src/ol_concourse/pipelines/infrastructure/k8s_apps/pipeline.py). Each
# deployment's `ref` is the calver version, because the pipeline starts it
# with `ref: ((.:image_tag))` loaded from the release resource's version file.
RC_ENVIRONMENT = "RC"
PRODUCTION_ENVIRONMENT = "Production"

# How far back to look for a successful deployment. A deployment whose Pulumi
# job failed leaves a non-success status behind and the next release's
# deployment is created above it, so the newest *successful* one can sit a few
# entries down rather than always being first.
_DEPLOYMENT_SCAN_LIMIT = 10
# Release issues are created one per release, newest first, so the issue for a
# just-deployed version is always near the top of the listing.
_RELEASE_ISSUE_SCAN_LIMIT = 30


def _deployment_report_sync(repo_slug: str, environment: str) -> dict[str, Any]:
    repo = _get_client().get_repo(repo_slug)
    deployments = itertools.islice(
        repo.get_deployments(environment=environment), _DEPLOYMENT_SCAN_LIMIT
    )
    success = None
    newer = None
    for index, deployment in enumerate(deployments):
        # get_statuses() is newest-first, and only the newest counts: a
        # deployment that failed and was re-run to success carries both.
        latest_status = next(iter(itertools.islice(deployment.get_statuses(), 1)), None)
        if latest_status is not None and latest_status.state == "success":
            success = {
                "id": deployment.id,
                "version": deployment.ref,
                "sha": deployment.sha,
                "environment": deployment.environment,
                "deployed_at": latest_status.created_at,
                # The github-deployments resource points this at the Concourse
                # build that finished the deployment, when it supplies one.
                "url": latest_status.target_url or "",
            }
            break
        if index == 0:
            # The newest attempt, when it is not itself the newest success:
            # still running, or a job that failed after (or before) its
            # Pulumi deploy changed anything.
            newer = {
                "version": deployment.ref,
                "sha": deployment.sha,
                "created_at": deployment.created_at,
                "state": latest_status.state if latest_status else "no status",
            }
    return {"success": success, "newer": newer}


def _latest_successful_deployment_sync(
    repo_slug: str, environment: str
) -> dict[str, Any] | None:
    return _deployment_report_sync(repo_slug, environment)["success"]


async def deployment_report(repo_slug: str, environment: str) -> dict[str, Any]:
    """Return the newest successful Deployment and any newer unsuccessful one.

    ``{"success": <as latest_successful_deployment> | None, "newer": {version,
    sha, created_at, state} | None}``. ``newer`` is set when the newest
    Deployment in *environment* is not the successful one; the success is
    searched for across the same ``_DEPLOYMENT_SCAN_LIMIT`` entries.
    """
    return await asyncio.to_thread(_deployment_report_sync, repo_slug, environment)


async def latest_successful_deployment(
    repo_slug: str, environment: str
) -> dict[str, Any] | None:
    """Return the newest GitHub Deployment in *environment* that reached success."""
    return await asyncio.to_thread(
        _latest_successful_deployment_sync, repo_slug, environment
    )


def _release_issue_for_version_sync(
    repo_slug: str, version: str
) -> dict[str, Any] | None:
    repo = _get_client().get_repo(repo_slug)
    # state="all": the production milestone fires *after* the release issue was
    # closed to open the promotion gate, so an open-only search would find
    # nothing for exactly the announcement that most needs the link.
    for issue in _release_issues(repo, _RELEASE_ISSUE_SCAN_LIMIT, state="all"):
        if extract_version(issue.body or "") == version:
            return {
                "number": issue.number,
                "url": issue.html_url,
                "title": issue.title,
                "body": issue.body or "",
                "labels": [lbl.name for lbl in issue.labels],
                "state": issue.state,
            }
    return None


async def release_issue_for_version(
    repo_slug: str, version: str
) -> dict[str, Any] | None:
    """Return the release issue whose checklist header names *version*, or None."""
    return await asyncio.to_thread(_release_issue_for_version_sync, repo_slug, version)


# A hotfix is requested with a `hotfix/<full sha>` tag. The release resource's
# check offers it as the next version, and its create deletes the tag by that
# exact name, so anything else under this prefix would never be consumed.
HOTFIX_TAG_PREFIX = "hotfix/"


def _resolve_commit_sync(repo_slug: str, ref: str) -> str:
    return _get_client().get_repo(repo_slug).get_commit(ref).sha


async def resolve_commit(repo_slug: str, ref: str) -> str:
    """Return the full SHA of *ref*, a short or full commit SHA, in *repo_slug*."""
    return await asyncio.to_thread(_resolve_commit_sync, repo_slug, ref)


# Only a tag named for a full SHA is a request. The release resource offers no
# other and deletes a request by that exact name, so anything else under the
# prefix would block releases here while never being cut or consumed there.
_HOTFIX_REQUEST_RE = re.compile(r"^refs/tags/hotfix/[0-9a-f]{40}$")


def _hotfix_refs(repo: Any) -> list[Any]:
    return [
        ref
        for ref in repo.get_git_matching_refs(f"tags/{HOTFIX_TAG_PREFIX}")
        if _HOTFIX_REQUEST_RE.match(ref.ref)
    ]


def _hotfix_sha(ref: Any) -> str:
    return ref.ref.removeprefix(f"refs/tags/{HOTFIX_TAG_PREFIX}")


def _pending_hotfix_requests_sync(repo_slug: str) -> list[str]:
    repo = _get_client().get_repo(repo_slug)
    return [_hotfix_sha(ref) for ref in _hotfix_refs(repo)]


async def pending_hotfix_requests(repo_slug: str) -> list[str]:
    """Return the commit SHAs of hotfixes requested but not yet cut."""
    return await asyncio.to_thread(_pending_hotfix_requests_sync, repo_slug)


def _request_hotfix_sync(repo_slug: str, sha: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    repo.create_git_ref(f"refs/tags/{HOTFIX_TAG_PREFIX}{sha}", sha)


async def request_hotfix(repo_slug: str, sha: str) -> None:
    """Request a hotfix of the full commit *sha* for the release resource to cut."""
    await asyncio.to_thread(_request_hotfix_sync, repo_slug, sha)


def _cancel_hotfix_requests_sync(
    repo_slug: str, only: list[str] | None = None
) -> list[str]:
    repo = _get_client().get_repo(repo_slug)
    cancelled = []
    for ref in _hotfix_refs(repo):
        if only is not None and _hotfix_sha(ref) not in only:
            continue
        ref.delete()
        cancelled.append(_hotfix_sha(ref))
    return cancelled


async def cancel_hotfix_requests(
    repo_slug: str, only: list[str] | None = None
) -> list[str]:
    """Delete pending hotfix requests and return the SHAs cancelled.

    Every pending request, or just those for the full SHAs in *only*, which is
    how a request that failed part way is taken back without touching others.
    """
    return await asyncio.to_thread(_cancel_hotfix_requests_sync, repo_slug, only)


# An abandon is requested with an `abandon-request/<version>` tag. The abandon
# job reads the release in flight when it runs, and the release resource's
# `require_request` refuses that version unless a request names it, so a
# release cut after `/doof abandon` looked is never the one cancelled. The
# resource deletes the request once the version is abandoned.
ABANDON_REQUEST_TAG_PREFIX = "abandon-request/"


def _request_abandon_sync(repo_slug: str, version: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    wanted = f"refs/tags/{ABANDON_REQUEST_TAG_PREFIX}{version}"
    present = False
    for ref in repo.get_git_matching_refs(f"tags/{ABANDON_REQUEST_TAG_PREFIX}"):
        if ref.ref == wanted:
            # Left by an abandon of this release that failed or was never
            # triggered; it already says what this one would.
            present = True
        else:
            # For a release no longer in flight, or an older one, which the
            # job never abandons. Nothing else would ever delete it, but one
            # left behind is harmless, so failing to delete it (e.g. a 422 on
            # a ref already gone) must not block the request made here.
            try:
                ref.delete()
            except Exception:
                log.exception("Failed to delete stale abandon request %s", ref.ref)
    if present:
        return
    # At the head of the release branch, so a release that stopped being in
    # flight since the caller looked fails here rather than being requested.
    sha = repo.get_branch(f"{_RELEASE_BRANCH_PREFIX}{version}").commit.sha
    repo.create_git_ref(wanted, sha)


async def request_abandon(repo_slug: str, version: str) -> None:
    """Ask the abandon job to cancel *version*, and only *version*.

    Pushes ``abandon-request/<version>`` at the head of ``releases/<version>``
    and deletes requests for any other version. Raises if *version* has no
    release branch.
    """
    await asyncio.to_thread(_request_abandon_sync, repo_slug, version)


def _withdraw_abandon_request_sync(repo_slug: str, version: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    wanted = f"refs/tags/{ABANDON_REQUEST_TAG_PREFIX}{version}"
    for ref in repo.get_git_matching_refs(f"tags/{ABANDON_REQUEST_TAG_PREFIX}"):
        if ref.ref == wanted:
            ref.delete()


async def withdraw_abandon_request(repo_slug: str, version: str) -> None:
    """Delete the ``abandon-request/<version>`` tag, if there is one.

    For a request whose abandon was never triggered: left in place, it would
    let a later manual trigger of the abandon job cancel *version*.
    """
    await asyncio.to_thread(_withdraw_abandon_request_sync, repo_slug, version)


# A manual release block is an annotated tag `release-block/<app>` whose message
# is the block's JSON. A tag, like the hotfix and abandon requests, survives a
# restart of the bot, which keeps no state of its own.
RELEASE_BLOCK_TAG_PREFIX = "release-block/"


def _release_block_ref(repo: Any, app: str) -> Any | None:
    wanted = f"refs/tags/{RELEASE_BLOCK_TAG_PREFIX}{app}"
    for ref in repo.get_git_matching_refs(f"tags/{RELEASE_BLOCK_TAG_PREFIX}{app}"):
        if ref.ref == wanted:
            return ref
    return None


def _get_release_block_sync(repo_slug: str, app: str) -> str | None:
    repo = _get_client().get_repo(repo_slug)
    ref = _release_block_ref(repo, app)
    if ref is None:
        return None
    if ref.object.type != "tag":
        return ""
    return repo.get_git_tag(ref.object.sha).message


async def get_release_block(repo_slug: str, app: str) -> str | None:
    """Return the stored message of *app*'s manual block, or None if unblocked."""
    return await asyncio.to_thread(_get_release_block_sync, repo_slug, app)


def _clear_release_block_sync(repo_slug: str, app: str) -> bool:
    repo = _get_client().get_repo(repo_slug)
    ref = _release_block_ref(repo, app)
    if ref is None:
        return False
    ref.delete()
    return True


async def clear_release_block(repo_slug: str, app: str) -> bool:
    """Delete *app*'s manual block; return whether there was one."""
    return await asyncio.to_thread(_clear_release_block_sync, repo_slug, app)


def _set_release_block_sync(repo_slug: str, app: str, message: str) -> None:
    repo = _get_client().get_repo(repo_slug)
    sha = repo.get_commits()[0].sha
    name = f"{RELEASE_BLOCK_TAG_PREFIX}{app}"
    tag = repo.create_git_tag(name, message, sha, "commit")
    existing = _release_block_ref(repo, app)
    if existing is not None:
        # Moved in place, so a failure leaves the old block rather than none.
        existing.edit(tag.sha, force=True)
    else:
        repo.create_git_ref(f"refs/tags/{name}", tag.sha)


async def set_release_block(repo_slug: str, app: str, message: str) -> None:
    """Block *app*, replacing any block it has; *message* is the block's JSON."""
    await asyncio.to_thread(_set_release_block_sync, repo_slug, app, message)


def _comment_on_issue_sync(repo_slug: str, issue_number: int, comment: str) -> None:
    _get_client().get_repo(repo_slug).get_issue(issue_number).create_comment(comment)


async def comment_on_issue(repo_slug: str, issue_number: int, comment: str) -> None:
    """Add *comment* to an issue."""
    await asyncio.to_thread(_comment_on_issue_sync, repo_slug, issue_number, comment)
