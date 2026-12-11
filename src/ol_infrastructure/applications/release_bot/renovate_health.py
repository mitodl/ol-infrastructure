"""Weekly check that Renovate is still updating each pilot repo (hq#14441).

Renovate fails quietly: mit-learn made no updates for ten days after one
out-of-memory job, and mitxonline turned off its npm updates "for the time
being" and left 170 JavaScript alerts with no fix coming. Once a week, in the
security fix owners pass, this flags a pilot repo when:

- Renovate hasn't opened or updated a PR or its dashboard for `stale_days`
- its Dependency Dashboard lists repository problems or rate-limited updates,
  or there is no dashboard (including when the repo has issues turned off)
- Renovate has opened a config-error issue
- its Renovate config turns off a whole manager or feature
  (`"npm": {"enabled": false}`) or limits `enabledManagers`
- a lock file with open Dependabot alerts isn't among the files the dashboard
  says Renovate manages, so no fix for those alerts will ever be opened

It runs with the security fix owners job's App, settings and channel, and
posts only when something is flagged.
"""

import json
import logging
import posixpath
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import security_fix_owners as owners

log = logging.getLogger(__name__)

_TRACKING_ISSUE = "https://github.com/mitodl/hq/issues/14441"
_RENOVATE = "renovate[bot]"
# shortcut: only JSON configs are read; a renovate.json5 (ol-infrastructure)
# is skipped by the config check, and the dashboard check still covers it.
_CONFIG_FILES = (
    "renovate.json",
    ".github/renovate.json",
    ".renovaterc",
    ".renovaterc.json",
)
_SUMMARY = re.compile(r"<summary>(.+?)(?: \(\d+\))?</summary>")
_DETECTED = re.compile(r"^##\s+detected dependencies\s*$", re.IGNORECASE | re.MULTILINE)
# A packageRules entry with only these keys turns off a whole manager.
_MANAGER_RULE_KEYS = {"matchManagers", "enabled", "description"}
# Dashboard warnings every repo shows by design, so not worth a post: the
# org preset's minimumReleaseAgeBehaviour=timestamp-optional, and a rebase
# that turned out to have nothing to push.
_EXPECTED_WARNINGS = ("releaseTimestamp", "Detected empty commit")
# The files that hold a lock file's dependencies, per Dependabot ecosystem.
_MANIFESTS = {
    "npm": ("package.json",),
    "pip": ("pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "requirements"),
    "go": ("go.mod",),
    "rubygems": ("Gemfile",),
    "cargo": ("Cargo.toml",),
    "composer": ("composer.json",),
}


def _text(raw: object) -> str:
    """Escape repo-sourced text for Slack, as bot._slack_escape does.

    Dashboard bodies and config files are editable by anyone with write access
    to a repo, so a `<!channel>` or a fake link in them must reach Slack inert.
    """
    return str(raw).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _code(raw: object) -> str:
    """Return *raw* as a Slack code span that a backtick in it can't close."""
    return f"`{_text(raw).replace('`', "'")}`"


@dataclass
class HealthResult:
    repo: str
    problems: list[str] = field(default_factory=list)
    # Reading the repo failed, so its problems are unknown.
    error: str | None = None


def _renovate_issues(repo: Any, **filters: Any) -> list[Any]:
    return list(repo.get_issues(creator=_RENOVATE, **filters))


def last_activity(repo: Any) -> datetime | None:
    """Return when Renovate last opened or updated a PR or issue in *repo*."""
    if repo.has_issues:
        for issue in repo.get_issues(
            creator=_RENOVATE, state="all", sort="updated", direction="desc"
        ):
            return issue.updated_at
        return None
    # With issues off the issues API refuses, so look at PRs instead.
    pulls = repo.get_pulls(state="all", sort="updated", direction="desc")
    for pr in pulls[:100]:
        if pr.user is not None and pr.user.login == _RENOVATE:
            return pr.updated_at
    return None


def dashboard_problems(body: str) -> list[str]:
    """Return the dashboard's unexpected problems and rate-limited security fixes.

    Rate-limited routine updates are Renovate's normal cap on open PRs; only a
    security fix waiting behind that cap is worth flagging.
    """
    found = []
    section = None
    held = 0
    for line in body.splitlines():
        text = line.strip()
        if line.startswith("## "):
            section = line[3:].strip().lower()
        elif section == "repository problems" and text.startswith("- "):
            if not any(expected in text for expected in _EXPECTED_WARNINGS):
                found.append(_text(text[2:].strip()))
        elif section == "rate-limited" and "[security]" in text.lower():
            held += 1
    if held:
        found.append(f"{held} security update(s) waiting behind Renovate's PR limit")
    return found


def managed_files(body: str) -> set[str]:
    """Return the package files the dashboard lists under Detected Dependencies."""
    parts = _DETECTED.split(body, maxsplit=1)
    detected = parts[1] if len(parts) == 2 else ""  # noqa: PLR2004
    return {match.group(1) for match in _SUMMARY.finditer(detected)}


def is_managed(lock_file: str, ecosystem: str, managed: set[str]) -> bool | None:
    """Return whether Renovate manages *lock_file*, or None if we can't tell.

    It does when the dashboard lists the file itself, or one of its
    ecosystem's manifests in the same folder (package.json next to yarn.lock).
    """
    if lock_file in managed:
        return True
    names = _MANIFESTS.get(ecosystem)
    if names is None:
        return None
    folder = posixpath.dirname(lock_file)
    return any(
        posixpath.dirname(path) == folder and posixpath.basename(path).startswith(names)
        for path in managed
    )


def disabled_in_config(config: dict[str, Any]) -> list[str]:
    """Return the top-level settings a Renovate config turns off entirely."""
    off = ["Renovate itself"] if config.get("enabled") is False else []
    off += [
        _code(key)
        for key, value in config.items()
        if isinstance(value, dict) and value.get("enabled") is False
    ]
    for rule in config.get("packageRules") or []:
        if (
            isinstance(rule, dict)
            and rule.get("enabled") is False
            and set(rule) <= _MANAGER_RULE_KEYS
            and isinstance(rule.get("matchManagers"), list)
        ):
            off += [f"{_code(m)} (in packageRules)" for m in rule["matchManagers"]]
    if "enabledManagers" in config:
        managers = config["enabledManagers"]
        kept = (
            ", ".join(_code(m) for m in managers)
            if isinstance(managers, list)
            else "an unreadable list"
        )
        off.append(f"every manager but {kept}")
    return off


def _config_problems(repo: Any) -> list[str]:
    """Return what the repo's Renovate config turns off entirely."""
    for path in _CONFIG_FILES:
        try:
            raw = repo.get_contents(path).decoded_content
        except Exception as exc:
            if getattr(exc, "status", None) == 404:  # noqa: PLR2004
                continue
            raise
        try:
            config = json.loads(raw)
        except ValueError:
            # Renovate also reads comments and trailing commas; skip rather
            # than guess. The dashboard check still covers this repo.
            log.warning("Renovate health: %s in %s isn't plain JSON", path, repo)
            return []
        if not isinstance(config, dict):
            return []
        return [f"`{path}` turns off {off}" for off in disabled_in_config(config)]
    return []


def _activity_problems(repo: Any, now: datetime, stale_days: int) -> list[str]:
    last = last_activity(repo)
    if last is None:
        return ["Renovate has never opened a PR here"]
    if now - last >= timedelta(days=stale_days):
        return [f"no Renovate activity for {(now - last).days} days"]
    return []


def _unmanaged_alerts(repo: Any, managed: set[str]) -> list[str]:
    by_file: dict[tuple[str, str], Counter[str]] = {}
    for alert in repo.get_dependabot_alerts(state="open"):
        key = (alert.dependency.manifest_path, alert.dependency.package.ecosystem)
        by_file.setdefault(key, Counter())[alert.security_advisory.severity] += 1
    problems = []
    for (lock_file, ecosystem), severities in sorted(by_file.items()):
        if is_managed(lock_file, ecosystem, managed) is False:
            counts = ", ".join(
                f"{severities[s]} {s}"
                for s in ("critical", "high", "medium", "low")
                if severities[s]
            )
            total = sum(severities.values())
            problems.append(
                f"Renovate doesn't manage {_code(lock_file)}, which has {total} open "
                f"{'alert' if total == 1 else 'alerts'} ({counts}); "
                "is its manager turned off?"
            )
    return problems


def _check_sync(repo_slug: str, now: datetime, stale_days: int) -> HealthResult:
    """Run every check on *repo_slug*; one failing check doesn't hide the rest."""
    repo = owners._get_client().get_repo(repo_slug)  # noqa: SLF001
    result = HealthResult(repo_slug)
    errors = []

    def run(name: str, check: Any) -> None:
        try:
            result.problems.extend(check())
        except Exception as exc:
            log.exception("Renovate health: %s check failed for %s", name, repo_slug)
            errors.append(
                f"{name}: {getattr(exc, 'status', None) or type(exc).__name__}"
            )

    run("activity", lambda: _activity_problems(repo, now, stale_days))
    if not repo.has_issues:
        result.problems.append(
            "issues are turned off, so Renovate has no dashboard or config-error issue"
        )
    else:
        dashboard: list[Any] = []

        def issue_problems() -> list[str]:
            issues = _renovate_issues(repo, state="open")
            dashboard.extend(
                i for i in issues if "dependency dashboard" in i.title.lower()
            )
            found = [] if dashboard else ["no Dependency Dashboard"]
            found += [
                f"config error: <{i.html_url}|#{i.number}>"
                for i in issues
                if "renovate configuration" in i.title.lower()
            ]
            if dashboard:
                found += [
                    f"dashboard: {problem}"
                    for problem in dashboard_problems(dashboard[0].body or "")
                ]
            return found

        run("issues", issue_problems)
        if dashboard:
            managed = managed_files(dashboard[0].body or "")
            run("alerts", lambda: _unmanaged_alerts(repo, managed))
    run("config", lambda: _config_problems(repo))
    result.error = "; ".join(errors) or None
    return result


def check_repo(repo_slug: str, now: datetime, stale_days: int) -> HealthResult:
    """Like `_check_sync`, but a failure to read the repo is reported."""
    try:
        return _check_sync(repo_slug, now, stale_days)
    except Exception as exc:
        log.exception("Renovate health: failed for %s", repo_slug)
        status = getattr(exc, "status", None)
        return HealthResult(repo_slug, error=f"{status or type(exc).__name__}")


def run_sync(repos: Iterable[str], stale_days: int) -> list[HealthResult]:
    """Check every repo in *repos*."""
    now = datetime.now(tz=UTC)
    return [check_repo(repo, now, stale_days) for repo in repos]


def health_text(results: list[HealthResult]) -> str | None:
    """Return the Slack post for flagged repos, or None when all look healthy."""
    lines = [
        f"• {r.repo.removeprefix('mitodl/')}: {problem}"
        for r in results
        for problem in r.problems
    ]
    lines += [
        f"• {r.repo.removeprefix('mitodl/')}: couldn't check it ({r.error})"
        for r in results
        if r.error
    ]
    if not lines:
        return None
    return "\n".join([f"*Renovate health* (<{_TRACKING_ISSUE}|hq#14441>)", *lines])
