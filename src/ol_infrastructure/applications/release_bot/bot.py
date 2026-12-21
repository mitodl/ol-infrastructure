"""Slack Bolt async app — all command and action handlers for the release bot."""

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

import blocks
import bot_config as config
import concourse_client as concourse
import github_client as github
import renovate_health
import security_fix_owners
import slack_channels
import slack_text
import slack_users
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

log = logging.getLogger(__name__)

# Set by create_app(). Background tasks started from a slash command need to
# post to a configured channel rather than reply to the command, because a
# checklist watch outlives the 30-minute window a `respond` URL stays valid.
# A module global is safe here: Socket Mode connections are not multiplexed,
# so this process runs exactly one AsyncApp (see __main__.py's replicas=1).
_slack_app: AsyncApp | None = None

# Slack's ack and respond callables as the handlers receive them; respond may
# be the _in_channel wrapper rather than slack_bolt's own AsyncRespond.
_SlackCallable = Callable[..., Awaitable[Any]]


# app name -> Slack user id of whoever last ran `/doof release` for it, so the
# ready-to-promote notification can ping the person who owns the release
# rather than posting into the channel addressed to no one (Doof pinged "the
# Merginator" there). Process-local and deliberately not persisted: a bot
# restart costs one mention, and the message is still posted either way.
_release_requesters: dict[str, str] = {}


# Publishable libraries, and the libraries Doof could publish that have no
# Concourse pipeline. Set by create_app() from the environment. Module globals
# for the same reason as _slack_app: one process, one AsyncApp. They are not
# threaded through the handler signature because `publish` is the only
# subcommand that has anything to do with libraries -- every other one is
# about apps and takes `repos`.
_libraries: dict[str, "config.LibraryConfig"] = {}
_unpublishable_libraries: dict[str, str] = {}


# app name -> lock held across a command's check-then-act sequence. Slack
# handlers run concurrently on one event loop, so without it two commands can
# each read "nothing pending" before either writes: two hotfix requests for
# one app, or a release triggered while a hotfix is being requested.
# Process-local is enough because the bot runs one replica (see _slack_app).
_app_locks: dict[str, asyncio.Lock] = {}


def _app_lock(app_name: str) -> asyncio.Lock:
    return _app_locks.setdefault(app_name, asyncio.Lock())


# When this process started, for `/doof uptime`. Module import is process
# start for all practical purposes: bot.py is the container's entrypoint.
_started_at = datetime.now(tz=UTC)

# poller name -> (when its last iteration finished, whether every step in it
# succeeded). Written by the background loops and read by `/doof uptime`.
# A loop wedged inside an await stops updating its entry, which is exactly
# the silent failure this exists to make visible.
_poll_heartbeats: dict[str, tuple[datetime, bool]] = {}
_READY_TO_PROMOTE_POLLER = "ready-to-promote"
_RELEASE_PROGRESS_POLLER = "release-progress"


# subcommand -> (its arguments, what it does). Both `/doof help` and the
# per-command usage errors are rendered from this, so they cannot drift.
_SYNTAX: dict[str, tuple[str, str]] = {
    "release": (
        "<app>",
        "cut a release (to replace one already in flight, add `supersede <version>`)",
    ),
    "hotfix": (
        "<app> <sha> [<sha> ...]",
        "cut what production runs plus the commits (up to 10)",
    ),
    "preview": (
        "<app>",
        "show what the next release would contain (changes nothing)",
    ),
    "release-notes": ("<app>", "show unreleased commits"),
    "release-status": ("[app]", "check release issue status"),
    "wait-for-checkboxes": (
        "<app>",
        "watch a release checklist and report progress",
    ),
    "promote": (
        "<app> [override <reason>]",
        "promote to production (override skips unchecked boxes, for urgent "
        "releases; end with `override-block I'm sure` to promote past a block)",
    ),
    "publish": (
        "<library> [package]",
        "publish a library to PyPI or npm (no argument lists them)",
    ),
    "abandon": ("<app>", "abandon an in-progress release"),
    "block": (
        "[app [until <YYYY-MM-DD>] [reason]]",
        "stop <app> being promoted to production (releases still start); "
        "no argument lists blocks",
    ),
    "unblock": ("<app>", "lift a block set with `block`"),
    "version": ("[app]", "show what RC and Production are running"),
    "uptime": ("", "check the bot is alive and its pollers are running"),
    "help": ("", "show this message"),
}


def _syntax(subcommand: str) -> str:
    """Return a subcommand's invocation, e.g. `/doof release <app>`."""
    arguments = _SYNTAX[subcommand][0]
    return f"/doof {subcommand} {arguments}".rstrip()


_USAGE = "Usage:\n" + "".join(
    f"• `{_syntax(subcommand)}` — {what}\n" for subcommand, (_, what) in _SYNTAX.items()
)

# Stands in for <sha> in usage examples. Any 7+ hex digits read as a SHA.
_EXAMPLE_SHA = "1a2b3c4"


def _describe_in_flight(in_flight: dict[str, Any]) -> str:
    """Render an in-flight release as a one-line Slack summary."""
    cut_at = in_flight.get("cut_at")
    when = ""
    if cut_at is not None:
        days = (datetime.now(tz=UTC) - cut_at).days
        when = " (cut today)" if days == 0 else f" (cut {days}d ago)"
    return f"<{in_flight['url']}|{in_flight['version']}>{when}"


def _commit_line(repo_slug: str, commit: dict[str, Any]) -> str:
    """Render one unreleased commit as a Slack bullet.

    Shared by `/doof preview` and `/doof release-notes` so the two cannot
    disagree about the same release. A commit from a PR links the PR by its
    full URL (the RFC asked for links that resolve, not bare `#123`) under the
    PR's title; any other commit links itself by short SHA.
    """
    number, title = github.pull_request(commit["message"])
    if number is not None:
        ref = f"<https://github.com/{repo_slug}/pull/{number}|#{number}>"
    elif commit.get("url"):
        ref = f"<{commit['url']}|{commit['sha'][:8]}>"
    else:
        ref = f"`{commit['sha'][:8]}`"
    return f"• {ref} {slack_text.escape(title)} — {slack_text.escape(commit['author'])}"


def _omitted_note(omitted: int | None) -> str | None:
    """Say that a commit list was cut short, or return None if it was not."""
    if omitted is None:
        return (
            "_Only the most recent commits are shown — there is no earlier "
            "release to count from._"
        )
    if omitted:
        # The compare API lists oldest first, so the cap drops the newest.
        return f"_…and {omitted} newer commit(s) not shown._"
    return None


def _app_lists(repos: dict[str, config.AppConfig]) -> str:
    """Name the apps the bot drives, and separately the ones Doof still does."""
    migrated = list(config.release_workflow_apps(repos))
    legacy = [name for name, cfg in repos.items() if not cfg.release_workflow]
    text = f"Apps: {', '.join(migrated) or 'none yet'}"
    if legacy:
        text += f"\nStill on the legacy pipeline, released by Doof: {', '.join(legacy)}"
    return text


def _usage_hint(repos: dict[str, config.AppConfig], subcommand: str) -> str:
    """Return a subcommand's usage line plus an example naming a real app."""
    hint = f"Usage: `{_syntax(subcommand)}`"
    # An app the bot can drive, so copying the example does something.
    example_app = next(iter(config.release_workflow_apps(repos)), None)
    if example_app is not None:
        example = (
            _syntax(subcommand)
            # An example is one command that works as typed, so no optional
            # repeats in it.
            .replace(" [<sha> ...]", "")
            .replace("<app>", example_app)
            .replace("[app]", example_app)
            .replace("<sha>", _EXAMPLE_SHA)
        )
        hint += f", e.g. `{example}`"
    return hint


async def _refuse(respond: _SlackCallable, message: str) -> None:
    """Reply to a command that did nothing, visibly only to whoever ran it.

    _in_channel makes release state visible to the whole channel. A mistyped
    or refused command is not release state, so it does not need an audience.
    """
    await respond(message, response_type="ephemeral")


def _resolve_app(repos, app_name, subcommand=None):
    """Return (cfg, None) for an app this bot can drive, else (None, error).

    `subcommand` names the command being run, so a missing or mistyped app
    gets that command's usage line. The promote button passes none: its app
    comes from the bot's own message, not from anything a person typed.

    Refusing a legacy-pipeline app here is the whole point. Every registered
    app is offered in the command surface, but the jobs and artifacts these
    handlers reach for -- the release build job, `<app>-release-gate`,
    the `releases/<version>` branch, the release issue, the calver tags
    `release_preview` numbers the next version from -- exist only in the
    modernized pipeline shape. Against a legacy app the mutating commands 404
    in Concourse with no hint as to why, and the read-only ones are worse:
    they return confidently wrong answers, e.g. `/doof preview` names a calver
    version the legacy pipeline will never cut.
    """
    if app_name not in repos:
        if app_name or subcommand is None:
            problem = f"Unknown app `{slack_text.escape(app_name)}`."
        else:
            problem = f"`/doof {subcommand}` needs an app."
        hint = f"\n{_usage_hint(repos, subcommand)}" if subcommand else ""
        return None, f"{problem}{hint}\n{_app_lists(repos)}"
    cfg = repos[app_name]
    if not cfg.release_workflow:
        return None, (
            f"`{app_name}` is still on the legacy release-candidate/release "
            "pipeline, which this bot does not drive. Doof still owns its "
            "releases until the pipeline is migrated."
        )
    return cfg, None


# The word that confirms discarding an in-flight release: `/doof release <app>
# supersede <version>`. A plain word, not a `--flag`, because Slack clients may
# rewrite a leading `--` to a dash. The version is the release the person was
# warned about, so a confirmation cannot be applied to a different release cut
# in the meantime.
_SUPERSEDE = "supersede"


async def _cmd_release(repos, ack, respond, command, context):
    await ack()
    parts = command["text"].split()
    app_name, options = (parts[0], parts[1:]) if parts else ("", [])
    cfg, error = _resolve_app(repos, app_name, "release")
    if cfg is None:
        await _refuse(respond, error)
        return
    confirmed_version = None
    if options:
        if len(options) != 2 or options[0].lower() != _SUPERSEDE:  # noqa: PLR2004
            await _refuse(
                respond,
                f"Unrecognised option `{slack_text.escape(' '.join(options))}`. "
                f"{_usage_hint(repos, 'release')}\n"
                f"To replace a release that is already in flight, add "
                f"`{_SUPERSEDE} <version>` naming it.",
            )
            return
        confirmed_version = options[1]
    async with _app_lock(app_name):
        await _release(respond, app_name, cfg, context, supersede=confirmed_version)


async def _guard_release_start(
    respond, app_name, cfg, supersede: str | None
) -> tuple[bool, dict[str, Any] | None]:
    """Decide whether `/doof release` may go ahead.

    Returns (proceed, in_flight). When not proceeding, the person has already
    been told why.
    """
    # A release that was cut but never finished. Cutting a new one supersedes
    # it on action=create, deleting its branch (and possibly its tag). Doof
    # refused outright and people type `/doof release` twice by reflex, so
    # that is only done when asked for.
    try:
        in_flight = await github.in_flight_release(cfg.repo)
    except Exception:
        log.exception("Failed to check in-flight release for %s", app_name)
        await _refuse(
            respond,
            f"❌ Could not check whether `{app_name}` has a release in flight. "
            "Refusing to trigger — a new release would supersede it, deleting "
            "its branch, without asking.",
        )
        return False, None
    if in_flight and supersede != in_flight["version"]:
        version = in_flight["version"]
        changed = (
            f"You confirmed `{slack_text.escape(supersede)}`, but that is not what is "
            "in flight now. "
            if supersede is not None
            else ""
        )
        await _refuse(
            respond,
            f"🚧 {changed}`{app_name}` already has release "
            f"{_describe_in_flight(in_flight)} in flight. A new release supersedes "
            "it: its release branch is deleted, and its tag too if it never "
            "reached production.\n"
            f"• `/doof release {app_name} {_SUPERSEDE} {version}` discards it and "
            "cuts a new release\n"
            f"• `/doof release-status {app_name}` shows where it stands\n"
            f"• `/doof abandon {app_name}` drops it without a new release",
        )
        return False, None
    # The release branch only appears when the build reaches `action: create`,
    # so GitHub cannot see a release that has been triggered but not cut. A
    # second `/doof release` typed right after the first finds nothing in
    # flight, and a second `supersede <version>` still finds the release the
    # first one is replacing; either way its create supersedes the first
    # build's cut without asking, so this is checked after a confirmation too.
    # `_app_lock` serializes the commands, and the first one's build exists
    # (pending) before the lock is released, so the second one sees it.
    job = config.job_name(app_name, cfg, "release_job")
    try:
        running = await concourse.active_build_url(cfg.pipeline, job)
    except Exception:
        log.exception("Failed to check for a running release build: %s", app_name)
        await _refuse(
            respond,
            f"❌ Could not check whether a release build for `{app_name}` is "
            "already running. Refusing to trigger — a second one would "
            "supersede whatever the first one cuts.",
        )
        return False, None
    if running:
        await _refuse(
            respond,
            f"🚧 A release build for `{app_name}` is already running: "
            f"{running}. A release started now would supersede whatever it cuts, "
            "without asking. Try again once it finishes (see "
            f"`/doof release-status {app_name}`), or abort the build in "
            "Concourse if it is stuck.",
        )
        return False, None
    return True, in_flight


async def _release(respond, app_name, cfg, context, *, supersede: str | None = None):
    """Trigger a release.

    `supersede` is the version of the in-flight release the caller confirmed
    discarding; it only counts if that is still the release in flight.
    """
    # While a hotfix request is pending the release resource offers that
    # hotfix, not the tracked branch, so this build would cut it instead.
    try:
        pending = await github.pending_hotfix_requests(cfg.repo)
    except Exception:
        log.exception("Failed to check pending hotfixes for %s", app_name)
        await respond(
            f"❌ Could not check `{app_name}` for a pending hotfix. Refusing to "
            "trigger — a pending one would be cut instead of this release."
        )
        return
    if pending:
        await respond(
            f"A hotfix of {_short_shas(pending)} is pending for `{app_name}`, so a "
            f"release now would cut that hotfix instead. "
            f"`{_hotfix_command(app_name, pending)}` continues it; "
            f"`/doof abandon {app_name}` cancels it."
        )
        return

    proceed, in_flight = await _guard_release_start(respond, app_name, cfg, supersede)
    if not proceed:
        return

    try:
        # The release resource is configured `check_every: never` with no
        # webhook, so Concourse only checks it when explicitly asked.
        # Triggering the build job without this makes the job bind whatever
        # version Concourse last recorded -- the *previous* release -- so the
        # new release reuses its version number and its commit list.
        await concourse.check_resource(cfg.pipeline, f"{app_name}-release")
    except Exception:
        log.exception("Failed to force release resource check for %s", app_name)
        await respond(
            f"❌ Could not refresh the release version for `{app_name}`. "
            "Refusing to trigger — the build would have reused the previous "
            "release's version and commits."
        )
        return

    try:
        build_url = await concourse.trigger_job(
            cfg.pipeline, config.job_name(app_name, cfg, "release_job")
        )
    except Exception:
        log.exception("Failed to trigger release for %s", app_name)
        await respond(f"❌ Failed to trigger release for `{app_name}`. Check logs.")
        return

    requester = (context or {}).get("user_id")
    if requester:
        _release_requesters[app_name] = requester

    message = f"🚀 Release triggered for `{app_name}`. Build: {build_url}"
    if in_flight:
        # The tag is only deleted when that release never reached production;
        # one whose deploy succeeded and whose `finish` failed keeps its tag,
        # since it is the only marker of what production is running.
        message += (
            f"\n⚠️ Superseding in-flight release {_describe_in_flight(in_flight)} — "
            "its release branch will be deleted, and its tag too if it never "
            "reached production."
        )
    # A block only stops promotion, so say so now rather than at the end.
    block, _ = await _current_block(app_name, cfg)
    if block:
        message += (
            f"\n⛔ `{app_name}` is blocked from promotion: {block.describe()}. "
            "The release will be ready to validate, but promoting it needs the "
            "block lifted (`/doof unblock`) or overridden."
        )
    # Before the reply: `respond` raises when Slack is unreachable, and the
    # build runs either way.
    _start_release_build_watch(app_name, cfg, build_url, requester=requester)
    await respond(message)


async def _cmd_preview(repos, ack, respond, command, _context):
    """Show what the next release would contain, without triggering anything."""
    await ack()
    app_name = command["text"].strip()
    cfg, error = _resolve_app(repos, app_name, "preview")
    if cfg is None:
        await _refuse(respond, error)
        return
    # While a hotfix request is pending the release resource offers that
    # hotfix, not the tracked branch's calver-next version -- same check
    # `_release` uses, so the preview doesn't contradict what `/doof release`
    # would actually cut.
    try:
        pending = await github.pending_hotfix_requests(cfg.repo)
    except Exception:
        log.exception("Failed to check pending hotfixes for %s", app_name)
        await respond(f"❌ Could not check `{app_name}` for a pending hotfix.")
        return
    if pending:
        await respond(
            f"*Release preview for `{app_name}`* — a hotfix of "
            f"{_short_shas(pending)} is pending, so the next cut would be that "
            f"hotfix (what production runs plus {_those(pending)}), not a normal "
            "release.\n"
            f"`{_hotfix_command(app_name, pending)}` continues it; "
            f"`/doof abandon {app_name}` cancels it."
        )
        return
    try:
        preview = await github.release_preview(cfg.repo)
    except Exception:
        log.exception("Failed to build release preview for %s", app_name)
        await respond(f"❌ Failed to preview a release for `{app_name}`.")
        return

    commits = preview["commits"]
    omitted = preview["omitted"]
    since = preview["since"] or "the start of history"
    # A truncated list under-reports, so say "at least" rather than a count
    # that reads as the whole release.
    count = f"At least {len(commits)}" if omitted != 0 else str(len(commits))
    lines = [
        f"*Release preview for `{app_name}`* — next version would be "
        f"`{preview['version']}`",
        f"_{count} commit(s) since {since}_",
    ]
    if preview["in_flight"]:
        lines.append(
            f"⚠️ In flight: {_describe_in_flight(preview['in_flight'])} — cut but "
            "not finished. Cutting a new release supersedes it, and "
            f"`/doof release {app_name} {_SUPERSEDE} "
            f"{preview['in_flight']['version']}` is how you ask for that."
        )
    if commits:
        lines += [_commit_line(cfg.repo, c) for c in commits]
    else:
        lines.append("_Nothing to release._")
    if note := _omitted_note(omitted):
        lines.append(note)
    lines.append("_Preview only — nothing was triggered._")
    await respond("\n".join(lines))


async def _cmd_release_notes(repos, ack, respond, command, _context):
    await ack()
    app_name = command["text"].strip()
    cfg, error = _resolve_app(repos, app_name, "release-notes")
    if cfg is None:
        await _refuse(respond, error)
        return
    try:
        unreleased = await github.commits_since_last_tag(cfg.repo)
    except Exception:
        log.exception("Failed to fetch release notes for %s", app_name)
        await respond(f"❌ Failed to fetch release notes for `{app_name}`.")
        return
    commits = unreleased["commits"]
    if not commits:
        await respond(
            f"*Release notes for `{app_name}`*\n_(no commits since last release)_"
        )
        return
    lines = [_commit_line(cfg.repo, c) for c in commits]
    if note := _omitted_note(unreleased["omitted"]):
        lines.append(note)
    await respond(f"*Release notes for `{app_name}`*\n" + "\n".join(lines))


async def _release_status_line(name, cfg, issues: list[dict[str, Any]]) -> str:
    """Render one app's release-status line from its open gate issues."""
    # A release branch outliving its production deploy means the finish
    # step never completed. That used to be invisible -- and it froze the
    # release version until someone noticed -- so report it here.
    in_flight_failed = False
    try:
        in_flight = await github.in_flight_release(cfg.repo)
    except Exception:
        log.exception("Failed to fetch in-flight release for %s", name)
        in_flight = None
        in_flight_failed = True
    issue = issues[0] if issues else None
    issue_text = ""
    if issue is None:
        status = "✅ no open release"
    else:
        issue_text = f"<{issue['url']}|{slack_text.escape(issue['title'])}>"
        checked, total = github.checklist_status(issue["body"])
        # A gate with no checklist items (an infrastructure-only gate whose
        # changes list no pull requests) would read "0/0 checked": noise.
        if total:
            issue_text += f" ({checked}/{total} checked)"
        issue_text += _release_state_suffix(issue)
        status = f"🟡 {issue_text}"
    if in_flight_failed:
        # Not "nothing in flight": a stuck release would be hidden.
        return f"{status} · ⚠️ could not check for an in-flight release"
    if not in_flight:
        return status
    in_flight_text = f"🚧 in flight: {_describe_in_flight(in_flight)}"
    version = in_flight["version"]
    # Match on the checklist header, not the title. Versioned and legacy bare
    # `Release <app>` issues both carry `## Release <version>`. An
    # infrastructure-only gate has no version header, but its title can name the
    # in-flight version: a release stuck after Production, re-gated by an
    # infra merge. That gate is not the release's own issue.
    if issue is not None and github.extract_version(issue["body"]) == version:
        return f"{status} · {in_flight_text}"
    return await _unmatched_in_flight_status(
        name, cfg, version, status, in_flight_text, issue_text
    )


async def _unmatched_in_flight_status(  # noqa: PLR0913
    name, cfg, version: str, status: str, in_flight_text: str, issue_text: str
) -> str:
    """Render a release-status line whose open issue is not the in-flight one.

    *issue_text* is the open issue's rendering, or "" if none is open.
    """
    # Usually either promotion closed the in-flight release's issue (a
    # release stuck after production), or the release was cut and QA has not
    # opened its issue yet. QA opens it only after deploying the release, and
    # then supersedes every older open gate issue, so until then the old one
    # (often an infrastructure-only gate for the live version) is still the
    # open issue. Shown side by side without saying so, the two read as a
    # mismatch.
    try:
        release_issue = await github.release_issue_for_version(cfg.repo, version)
    except Exception:
        log.exception("Failed to find the release issue for %s %s", name, version)
        return f"{status} · {in_flight_text}"
    if release_issue and not issue_text:
        return (
            f"{status} · {in_flight_text} <{release_issue['url']}|Release issue>"
            f"{_release_state_suffix(release_issue)}"
        )
    if release_issue:
        # Tie the link to the in-flight release and bracket its state, so
        # neither reads as describing the open issue at the start of the line.
        state = _release_state_suffix(release_issue).removeprefix(" · ")
        return (
            f"{status} · {in_flight_text}, "
            f"<{release_issue['url']}|its release issue>"
            + (f" ({state})" if state else "")
        )
    # A miss is not proof that QA has yet to open it: the lookup scans only
    # the newest issues, so a long-stuck release's issue can fall outside it.
    # Say what was found, and the usual reason, without asserting it.
    pending = (
        f"{in_flight_text} · no release issue found for it"
        " (QA opens one after deploying a release)"
    )
    if not issue_text:
        return pending
    return f"{pending} · open: {issue_text}"


# How release-status describes each label-derived state of a release issue.
# `release` says nothing the line does not already say, so it is not shown.
_RELEASE_STATE_TEXT = {
    "abandoned": "abandoned",
    "refused": "⛔ refused by Production",
    "consumed": "taken by Production",
    "promote-ready": "ready to promote",
}


def _release_state_suffix(issue: dict[str, Any]) -> str:
    """Render what the issue's labels say happened to it, or ""."""
    state = github.release_state(issue.get("labels", []))
    text = _RELEASE_STATE_TEXT.get(state or "")
    return f" · {text}" if text else ""


async def _cmd_release_status(repos, ack, respond, command, _context):
    await ack()
    app_filter = command["text"].strip() or None
    if app_filter:
        cfg, error = _resolve_app(repos, app_filter, "release-status")
        if cfg is None:
            await _refuse(respond, error)
            return
        targets = {app_filter: cfg}
    else:
        targets = config.release_workflow_apps(repos)
    legacy = [name for name, cfg in repos.items() if not cfg.release_workflow]
    if not targets:
        await respond(
            "No apps are on the release-resource workflow yet, so there is no "
            f"release status to report. Still on the legacy pipeline: "
            f"{', '.join(legacy)}."
        )
        return
    lines = []
    for name, cfg in targets.items():
        try:
            issues = await github.open_release_issues(cfg.repo)
        except Exception:
            log.exception("Failed to fetch release status for %s", name)
            lines.append(f"• *{name}*: ⚠️ error fetching status")
            continue
        lines.append(f"• *{name}*: {await _release_status_line(name, cfg, issues)}")
    if legacy and not app_filter:
        # Naming them keeps a silently short list from reading as "everything
        # is quiet" during the rollout, when most apps are still on Doof.
        lines.append(
            f"_Not shown -- still on the legacy pipeline: {', '.join(legacy)}._"
        )
    await respond("\n".join(lines))


async def _cmd_promote(repos, ack, respond, command, context):
    await ack()
    text = command["text"]
    block_override = False
    # `override-block <phrase>` goes last, so it cannot be swallowed by an
    # `override <reason>` before it.
    head, sep, phrase = text.rpartition(" override-block ")
    if not sep and text.endswith(" override-block"):
        head, sep, phrase = text.removesuffix(" override-block"), " ", ""
    if sep:
        if not blocks.is_override(phrase):
            await _refuse(
                respond,
                f"To promote past a block, end the command with "
                f"`override-block {blocks.OVERRIDE_PHRASE}`.",
            )
            return
        block_override = True
        text = head
    app_name, *rest = text.split(None, 2) or [""]
    override = bool(rest)
    if override and (rest[0] != "override" or len(rest) < 2):  # noqa: PLR2004
        await _refuse(respond, f"Usage: `{_syntax('promote')}`")
        return
    reason = rest[1].strip() if override else ""
    cfg, error = _resolve_app(repos, app_name, "promote")
    if cfg is None:
        await _refuse(respond, error)
        return
    await _promote(
        respond,
        app_name,
        cfg,
        command,
        context,
        reason=reason,
        block_override=block_override,
    )


async def _current_block(app_name, cfg) -> tuple[blocks.Block | None, str | None]:
    """Return (block in force for *app_name* today, why it could not be read)."""
    try:
        message = await github.get_release_block(cfg.repo, app_name)
    except Exception:
        log.exception("Failed to read the release block for %s", app_name)
        return None, (
            f"❌ Not promoting `{app_name}`: could not check whether it is "
            "blocked. Nothing promoted; try again shortly."
        )
    manual = None
    if message is not None:
        # A record that exists but cannot be read refuses every promotion,
        # override included: failing open would let a garbled tag lift a block
        # with no warning, and an override would waive one nobody can read.
        manual = blocks.decode(app_name, message)
        if manual is None:
            return None, (
                f"❌ Not promoting `{app_name}`: its block record could not be "
                f"read. Nothing promoted; `/doof unblock {app_name}` clears it "
                f"or `/doof block {app_name}` replaces it."
            )
    return blocks.active_block(app_name, manual, blocks.today()), None


def _block_refusal(app_name: str, block: blocks.Block) -> str:
    return (
        f"⛔ `{app_name}` is blocked from promotion: {block.describe()}. "
        f"Nothing promoted. To promote anyway: "
        f"`/doof promote {app_name} override-block {blocks.OVERRIDE_PHRASE}`."
    )


async def _cmd_block(repos, ack, respond, command, context):
    await ack()
    text = command["text"].strip()
    if not text:
        await _list_blocks(repos, respond)
        return
    parsed = blocks.parse_block_args(text)
    if isinstance(parsed, str):
        await _refuse(respond, f"{parsed}. Usage: `{_syntax('block')}`")
        return
    app_name, until, reason = parsed
    cfg, error = _resolve_app(repos, app_name, "block")
    if cfg is None:
        await _refuse(respond, error)
        return
    if until is not None and until < blocks.today():
        await _refuse(respond, f"`{until.isoformat()}` is already past.")
        return
    block = blocks.Block(app_name, reason, until, "", "manual", blocks.new_token())
    async with _app_lock(app_name):
        try:
            await github.set_release_block(cfg.repo, app_name, blocks.encode(block))
        except Exception:
            log.exception("Failed to block %s", app_name)
            await respond(f"❌ Failed to block `{app_name}`.")
            return
    user = (context or {}).get("user_id")
    message = (
        f"⛔ `{app_name}` is blocked from promotion: {block.describe()}"
        + (f" (set by <@{user}>)" if user else "")
        + f". Releases can still start. `/doof unblock {app_name}` lifts it."
    )
    # Posted as a message of its own so it has a permalink: the stored block
    # and the release issue point here for the details, and Slack's own access
    # control decides who can read them.
    link = await _post_with_permalink(command.get("channel_id"), message)
    if link is None:
        await respond(message)
        return
    block = replace(block, link=link)
    if await _save_block_link(app_name, cfg, block):
        await _comment_block_on_release_issues(app_name, cfg, block)


async def _save_block_link(app_name, cfg, block) -> bool:
    """Store *block* with its Slack link; False if it was lifted or replaced.

    The Slack post took time: an `/doof unblock` or a newer `/doof block` may
    have landed since, and the link must not resurrect or overwrite it.
    """
    async with _app_lock(app_name):
        try:
            stored = await github.get_release_block(cfg.repo, app_name)
            current = blocks.decode(app_name, stored) if stored else None
            if current is None or current.token != block.token:
                log.info("Block of %s changed before its link was saved", app_name)
                return False
            await github.set_release_block(cfg.repo, app_name, blocks.encode(block))
        except Exception:
            log.exception("Failed to record the Slack link of %s's block", app_name)
            return False
    return True


async def _post_with_permalink(channel: str | None, text: str) -> str | None:
    """Post *text* to *channel* and return its permalink, or None if it can't."""
    if not (channel and _slack_app):
        return None
    try:
        client = _slack_app.client
        posted = await client.chat_postMessage(channel=channel, text=text)
        permalink = await client.chat_getPermalink(
            channel=channel, message_ts=posted["ts"]
        )
        return str(permalink["permalink"])
    except Exception:
        log.exception("Failed to post a message with a permalink to %s", channel)
        return None


def _block_issue_comment(block: blocks.Block) -> str:
    until = f" until {block.until.isoformat()}" if block.until else ""
    details = f" See {block.link} for details." if block.link else ""
    return (
        f"Release blocked{until}.{details} Doof will not promote this release "
        "to Production while the block stands, unless someone overrides it."
    )


async def _note_block_on_issue(app_name, cfg, issue) -> None:
    """Comment on a release issue that became ready while *app_name* is blocked."""
    block, _ = await _current_block(app_name, cfg)
    if not (block and block.source == "manual"):
        return
    try:
        await github.comment_on_issue(
            cfg.repo, issue["number"], _block_issue_comment(block)
        )
    except Exception:
        log.exception("Failed to note the block on %s's release issue", app_name)


async def _comment_block_on_release_issues(app_name, cfg, block) -> None:
    """Tell the open release issue(s) of *app_name* that it is blocked, best-effort.

    The comment holds only the date and the Slack link; the reason stays in
    Slack. Nothing here stops the issue being closed by hand, which is outside
    what Doof governs.
    """
    try:
        issues = await github.open_release_issues(cfg.repo)
    except Exception:
        log.exception("Failed to list %s's release issues for its block", app_name)
        return
    for issue in issues:
        try:
            await github.comment_on_issue(
                cfg.repo, issue["number"], _block_issue_comment(block)
            )
        except Exception:
            log.exception(
                "Failed to note %s's block on release issue #%s",
                app_name,
                issue["number"],
            )


async def _cmd_unblock(repos, ack, respond, command, _context):
    await ack()
    app_name = command["text"].strip()
    cfg, error = _resolve_app(repos, app_name, "unblock")
    if cfg is None:
        await _refuse(respond, error)
        return
    async with _app_lock(app_name):
        try:
            cleared = await github.clear_release_block(cfg.repo, app_name)
        except Exception:
            log.exception("Failed to unblock %s", app_name)
            await respond(f"❌ Failed to unblock `{app_name}`.")
            return
    if not cleared:
        await respond(f"`{app_name}` has no block to lift.")
    else:
        await respond(f"✅ `{app_name}` is no longer blocked.")
    if blocks.weekday_block(app_name, blocks.today()):
        await respond(
            "ℹ️ The automatic weekday block still "  # noqa: RUF001
            "applies today."
        )


async def _list_blocks(repos, respond) -> None:
    apps = sorted(config.release_workflow_apps(repos).items())
    # One at a time: every call shares the one PyGithub client, which is not
    # promised to be safe under concurrent use.
    results = [await _current_block(name, cfg) for name, cfg in apps]
    lines = []
    for (app_name, _), (block, error) in zip(apps, results, strict=True):
        if error:
            lines.append(f"• `{app_name}`: could not read its block")
        elif block and block.source == "manual":
            lines.append(f"• `{app_name}`: {block.describe()}")
    if blocks.weekday_block("", blocks.today()):
        lines.append(
            "• *All apps:* today is blocked from promotion (automatic weekday block)."
        )
    await respond("\n".join(lines) if lines else "No release blocks are in force.")


async def _abandon_blocks_promotion(app_name, cfg) -> str | None:
    """Return why a promotion must wait for the abandon job, or None if idle.

    `/doof abandon` releases the app lock once its build is queued, not once
    that build has retired the release issue. Closing the issue meanwhile
    would open the Production gate for the release being cancelled, so a
    promotion refuses while an abandon build is pending or running, and when
    that cannot be checked.
    """
    job = config.job_name(app_name, cfg, "abandon_job")
    try:
        running = await concourse.active_build_url(cfg.pipeline, job)
    except Exception:
        log.exception(
            "Failed to check for an abandon build before promoting %s", app_name
        )
        return (
            f"❌ Not promoting `{app_name}`: could not check whether an abandon "
            "build is running. Nothing promoted; try again shortly."
        )
    if running:
        return (
            f"🚧 Not promoting `{app_name}`: an abandon build is running: "
            f"{running}. Nothing promoted. Check `/doof release-status "
            f"{app_name}` once it finishes."
        )
    return None


async def _promote(  # noqa: PLR0913
    respond,
    app_name,
    cfg,
    command,
    context,
    *,
    reason: str,
    block_override: bool = False,
):
    """Close *app_name*'s release issue, waiving its checklist if *reason*.

    Only the close is serialized with the other release-state commands; the
    gate nudge and the replies come after the lock is released, so they don't
    hold up the next command for the nudge's timeout.
    """
    override = bool(reason)
    async with _app_lock(app_name):
        closed = await _close_for_promote(
            respond,
            app_name,
            cfg,
            context,
            reason=reason,
            block_override=block_override,
        )
    if closed is None:
        return
    issue, unchecked = closed
    user = context["user_id"]
    deploy = await _nudge_release_gate(app_name, cfg)
    _release_requesters.pop(app_name, None)
    if override:
        text = (
            f"⚠️ <@{user}> promoted `{app_name}` {issue['title']} with "
            f"{len(unchecked)} unchecked box(es), skipping the checklist: "
            f"{slack_text.escape(reason)}. <{issue['url']}|Release issue>. {deploy}"
        )
        await respond(text)
        await _post_to_app_channel(cfg, text, skip=command.get("channel_id"))
        return
    await respond(f"✅ `{app_name}` {issue['title']} approved. {deploy}")


async def _close_for_promote(  # noqa: PLR0913, PLR0911, C901
    respond, app_name, cfg, context, *, reason: str, block_override: bool = False
) -> tuple[dict[str, Any], list[str]] | None:
    """Close the release issue for `/doof promote`, under the app lock.

    Returns the closed issue and its unchecked boxes, or None once it has
    replied with why nothing was closed.
    """
    override = bool(reason)
    blocked = await _abandon_blocks_promotion(app_name, cfg)
    if blocked:
        await _refuse(respond, blocked)
        return None
    block, block_error = await _current_block(app_name, cfg)
    if block_error:
        await _refuse(respond, block_error)
        return None
    if block and not block_override:
        await _refuse(respond, _block_refusal(app_name, block))
        return None
    try:
        issues = await github.open_release_issues(cfg.repo)
    except Exception:
        log.exception("Failed to fetch release issues for %s", app_name)
        await respond(f"❌ Failed to fetch release issues for `{app_name}`.")
        return None
    if not issues:
        await respond(f"No open release issue found for `{app_name}`.")
        return None
    issue = issues[0]
    unchecked = github.unchecked_items(issue["body"])
    client = _slack_app.client if _slack_app else None
    if unchecked and not override:
        await _refuse(
            respond, await _unchecked_refusal(client, app_name, issue, unchecked)
        )
        return None
    name = await slack_users.display_name(client, context["user_id"])
    comment = f"Promoted to Production by {name} via `/doof promote`."
    if override:
        comment = _override_comment(name, reason, unchecked)
    if block and block_override:
        comment += (
            f"\n\nPromoted past a release block ({block.describe_plain()}) by {name}."
        )
    try:
        if override:
            await github.override_and_close(cfg.repo, issue["number"], comment)
        else:
            await github.close_release_issue(cfg.repo, issue["number"], comment=comment)
    except Exception:
        log.exception("Failed to promote %s", app_name)
        await respond(f"❌ Failed to promote `{app_name}`.")
        return None
    return issue, unchecked


async def _unchecked_refusal(client, app_name: str, issue, unchecked: list[str]) -> str:
    """Say why a promotion was refused, naming who still has boxes to check."""
    waiting = await _outstanding_mentions(client, issue) if client else ""
    return (
        f"❌ Not promoting `{app_name}`: {len(unchecked)} box(es) on the "
        f"<{issue['url']}|release issue> are unchecked"
        + (f", waiting on {waiting}" if waiting else "")
        + ". Production refuses a release issue closed with unchecked boxes. "
        f"For an urgent release, `/doof promote {app_name} override <reason>`."
    )


def _override_comment(name: str, reason: str, unchecked: list[str]) -> str:
    """Record on the issue who skipped its checklist, why, and what was skipped."""
    # An indented code block: an @mention typed in Slack must not notify
    # anyone on GitHub, and no line of it can end the block early.
    quoted = "\n".join(f"    {line}" for line in reason.splitlines())
    skipped = "\n".join(unchecked) or "(none)"
    return (
        f"Promoted to Production by {name} via `/doof promote ... override`, "
        f"skipping the checklist (`{github.CHECKLIST_OVERRIDE_LABEL}`).\n\n"
        f"Reason:\n\n{quoted}\n\nUnchecked when promoted:\n{skipped}"
    )


async def _post_to_app_channel(cfg, text: str, skip: str | None = None) -> None:
    """Post *text* to the app's own channel, best-effort.

    *skip* is the channel the command ran in, which the reply already reached.
    """
    if not cfg.channel or _slack_app is None:
        return
    try:
        channel = await slack_channels.resolve(_slack_app.client, cfg.channel)
        if channel != skip:
            await _slack_app.client.chat_postMessage(channel=channel, text=text)
    except Exception:
        log.exception("Failed to post to %s's channel", cfg.repo)


# How long the promote reply waits for the release-gate check it asks for. The
# check is a nudge: the gate also checks itself every five minutes, so the
# reply does not depend on it.
_GATE_NUDGE_TIMEOUT_SECONDS = 30


def _production_job_url(app_name: str, cfg) -> str:
    return concourse.job_url(
        cfg.pipeline, config.job_name(app_name, cfg, "production_job")
    )


async def _nudge_release_gate(app_name: str, cfg) -> str:
    """Ask Concourse to check the release gate now; say what happens next.

    Closing the issue is the approval. The deploy starts when a check of the
    gate records the close, and the gate checks every five minutes on its
    own. Asking for a check now usually saves that wait, but a check that
    succeeds can still miss a close made a second earlier (mitxonline #4204 on
    2026-10-29), so the reply never says a deploy started.

    The success reply's "within 5 minutes" is the normal case, not a
    guarantee. Production shares a serial group with QA, so it waits behind a
    running QA job, and Production refuses the release if an
    ol-infrastructure merge reaches QA before a check records the close.
    Whether a deploy started is on the release issue
    (`ops:consumed`, or `ops:refused` if Production refused it) and in the
    channel when the deploy lands.
    """
    url = _production_job_url(app_name, cfg)
    try:
        await asyncio.wait_for(
            concourse.check_resource(cfg.pipeline, f"{app_name}-release-gate"),
            _GATE_NUDGE_TIMEOUT_SECONDS,
        )
    except Exception:
        log.exception("Release-gate check failed for %s", app_name)
        return (
            "Production starts at the release gate's next scheduled check "
            "(within 5m); the bot could not confirm that Concourse checked it "
            f"sooner: {url}"
        )
    return (
        "Promotion to production will start automatically within 5 minutes. "
        f"Production job: {url}"
    )


def _known_libraries() -> str:
    return ", ".join(f"`{name}`" for name in sorted(_libraries)) or "(none configured)"


async def _monorepo_package_job(respond, library: str, cfg, package: str | None):
    """Resolve a monorepo package to its publish job, or explain and return None.

    The packages come from the pipeline's live job list rather than from the
    registry: the publish pipelines discover them by walking the source
    checkout at generation time, so anything written down separately goes
    stale as soon as a package is added to the monorepo.
    """
    try:
        jobs = await concourse.list_jobs(cfg.pipeline, cfg.team)
    except Exception:
        log.exception("Failed to list jobs for %s", cfg.pipeline)
        await respond(
            f"❌ Could not read `{cfg.pipeline}`'s packages from Concourse. Check logs."
        )
        return None

    packages = sorted(
        job.removeprefix(cfg.package_job_prefix)
        for job in jobs
        if job.startswith(cfg.package_job_prefix)
    )
    if not package:
        await respond(
            f"`{library}` is a monorepo — name the package to publish: "
            f"`/doof publish {library} <package>`.\n"
            f"Packages: {', '.join(f'`{p}`' for p in packages)}"
        )
        return None
    if package not in packages:
        await respond(
            f"Unknown package `{package}` in `{library}`.\n"
            f"Packages: {', '.join(f'`{p}`' for p in packages)}"
        )
        return None
    return f"{cfg.package_job_prefix}{package}"


async def _resolve_library(repos, respond, library: str):
    """Return the LibraryConfig for *library*, or explain why there isn't one."""
    if library in _libraries:
        return _libraries[library]

    if library in _unpublishable_libraries:
        # Doof could publish these; Concourse cannot. Saying why beats
        # "unknown", which reads as a typo.
        await respond(
            f"`{library}` is not published from Concourse: "
            f"{_unpublishable_libraries[library]}"
        )
        return None

    # Apps and libraries are separate registries and separate verbs; an app
    # name here is a wrong-verb mistake, not an unknown name.
    hint = (
        f"`{library}` is an app, not a library — use `/doof release {library}`."
        if library in repos
        else f"Unknown library `{library}`."
    )
    await respond(f"{hint} Known libraries: {_known_libraries()}")
    return None


async def _cmd_publish(repos, ack, respond, command, _context):
    await ack()
    library, _, package = command["text"].strip().partition(" ")
    package = package.strip() or None

    if not library:
        await respond(
            f"Usage: `{_syntax('publish')}`.\nKnown libraries: {_known_libraries()}"
        )
        return

    cfg = await _resolve_library(repos, respond, library)
    if cfg is None:
        return

    if cfg.package_job_prefix:
        job = await _monorepo_package_job(respond, library, cfg, package)
        if job is None:
            return
    else:
        if package:
            await respond(
                f"`{library}` publishes a single artifact — drop the "
                f"`{package}` argument."
            )
            return
        job = cfg.publish_job

    # A build triggered into a paused pipeline is created and then never
    # scheduled, so reporting its URL would look like success and sit at
    # "pending" forever. Say so instead of triggering.
    try:
        if await concourse.pipeline_is_paused(cfg.pipeline, cfg.team):
            await respond(
                f"⏸️ `{cfg.pipeline}` is paused, so a build would never run. "
                f"Unpause it (`fly -t pr-main unpause-pipeline -p "
                f"{cfg.pipeline}`) and try again."
            )
            return
    except Exception:
        # Not worth blocking a publish on: worst case the user sees a build
        # that never starts, which is where they were before this check.
        log.exception("Failed to read paused state of %s", cfg.pipeline)

    what = f"{library} {package}" if package else library
    try:
        build_url = await concourse.trigger_job(cfg.pipeline, job, cfg.team)
    except Exception:
        log.exception("Failed to trigger publish for %s", what)
        await respond(f"❌ Failed to trigger publish for `{what}`. Check logs.")
        return
    await respond(
        f"📦 Publish to {cfg.registry} triggered for `{what}`. Build: {build_url}"
    )


async def _cmd_abandon(repos, ack, respond, command, context):
    await ack()
    app_name = command["text"].strip()
    cfg, error = _resolve_app(repos, app_name, "abandon")
    if cfg is None:
        await _refuse(respond, error)
        return
    async with _app_lock(app_name):
        await _abandon(respond, app_name, cfg, (context or {}).get("user_id"))


async def _abandon_build_running(respond, app_name, cfg, job: str) -> bool:
    """Refuse, and return True, unless the abandon job is idle.

    A build already pending or running needs the request its command made.
    A second command would reuse that request and, if its own trigger
    failed, withdraw it, so the first build would refuse. A queued build also
    reads what is in flight only when it starts, so a request for a release
    cut since would let it cancel that release instead. `_app_lock`
    serializes the commands, and the first one's build exists (pending)
    before the lock is released, so the second one sees it.
    """
    try:
        running = await concourse.active_build_url(cfg.pipeline, job)
    except Exception:
        log.exception("Failed to check for a running abandon build: %s", app_name)
        await _refuse(
            respond,
            f"❌ Could not check whether an abandon build for `{app_name}` is "
            "already running. Nothing abandoned or cancelled.",
        )
        return True
    if running:
        await _refuse(
            respond,
            f"🚧 An abandon build for `{app_name}` is already running: "
            f"{running}. Nothing abandoned or cancelled. Check "
            f"`/doof release-status {app_name}` once it finishes.",
        )
        return True
    return False


async def _idle_abandon_job_newest_build(
    respond, app_name, cfg, job: str
) -> int | None:
    """Return the idle abandon job's newest build id, or refuse and return None.

    Read before anything changes, so a trigger that fails can still tell
    whether it created a build: any build newer than this one is that build,
    including one that already finished by the time the error came back.
    """
    if await _abandon_build_running(respond, app_name, cfg, job):
        return None
    try:
        return await concourse.newest_build_id(cfg.pipeline, job)
    except Exception:
        log.exception("Failed to read the newest abandon build: %s", app_name)
        await _refuse(
            respond,
            f"❌ Could not read `{app_name}`'s abandon builds. Nothing "
            "abandoned or cancelled.",
        )
        return None


async def _withdraw_abandon_request(app_name, cfg, version: str) -> list[str]:
    """Withdraw the abandon request for *version*, for an abandon not triggered.

    Left behind, the request would let a later manual run of the abandon job
    cancel *version* with nobody in Slack asking for it. Returns the line to
    add to the reply when the withdrawal fails.
    """
    try:
        await github.withdraw_abandon_request(cfg.repo, version)
    except Exception:
        log.exception("Failed to withdraw abandon request for %s", app_name)
        return [
            f"The abandon request for {version} may still be pending, so a "
            "manual run of the abandon job would cancel it."
        ]
    return []


async def _reconcile_failed_abandon_trigger(
    app_name, cfg, job: str, version: str, before: int
) -> tuple[str | None, list[str]]:
    """Return the build a failed trigger created anyway, or why there is none.

    The trigger can fail after Concourse created the build, for example when
    the response times out. Withdrawing the request would make that build
    refuse, so the request is withdrawn only once no build newer than
    *before* exists. That build can have finished already, e.g. deleted the
    release and then failed to retire its issue, so its status does not
    matter: the watch reports a build that did not succeed.
    """
    failed = f"❌ Failed to trigger release abandon for `{app_name}`."
    try:
        newest = await concourse.newest_build_id(cfg.pipeline, job)
    except Exception:
        log.exception("Failed to check for an abandon build: %s", app_name)
        return None, [
            failed,
            "Could not check whether the build started anyway, so the abandon "
            f"request for {version} is still pending: a build that did start "
            "needs it. Check "
            f"{concourse.job_url(cfg.pipeline, job)}. With no build there, a "
            f"manual run of the job would cancel {version}.",
        ]
    if newest > before:
        created = concourse.build_url(newest)
        log.warning("Abandon trigger for %s failed but created %s", app_name, created)
        return created, []
    return None, [failed, *await _withdraw_abandon_request(app_name, cfg, version)]


async def _abandon(respond, app_name, cfg, requester: str | None = None):
    # Read before mutating: a lookup that failed after the cancel would report
    # "nothing abandoned" with the requests already deleted.
    try:
        in_flight = await github.in_flight_release(cfg.repo)
    except Exception:
        log.exception("Failed to check release state for %s", app_name)
        await respond(
            f"❌ Could not check `{app_name}`'s release state. Nothing abandoned "
            "or cancelled."
        )
        return
    job = config.job_name(app_name, cfg, "abandon_job")
    before = 0
    if in_flight:
        newest = await _idle_abandon_job_newest_build(respond, app_name, cfg, job)
        if newest is None:
            return
        before = newest
    try:
        cancelled = await github.cancel_hotfix_requests(cfg.repo)
    except Exception:
        log.exception("Failed to cancel hotfix requests for %s", app_name)
        await respond(
            f"❌ Failed while cancelling `{app_name}`'s pending hotfix requests; "
            "some may already be gone. Nothing abandoned."
        )
        return
    lines = [f"Cancelled the pending hotfix of `{sha[:7]}`." for sha in cancelled]
    if not in_flight:
        # The abandon job would only fail: it refuses an empty in_flight.
        # Answering here says so without a red build in the channel.
        lines.append(f"No release is in flight for `{app_name}`; nothing to abandon.")
        await respond("\n".join(lines))
        return
    # The job takes no parameters and reads what is in flight when it runs.
    # The request names the release seen here, and the release resource
    # refuses any other, such as one a supersede cut in the meantime.
    version = in_flight["version"]
    try:
        await github.request_abandon(cfg.repo, version)
    except Exception:
        log.exception("Failed to request abandon of %s", app_name)
        lines.append(
            f"❌ Could not request the abandon of `{app_name}` {version}; "
            f"nothing abandoned. Check `/doof release-status {app_name}` "
            "before trying again."
        )
        # GitHub can create the tag and then fail the response. Nothing was
        # triggered and no abandon build is running, so withdrawing it is safe.
        lines.extend(await _withdraw_abandon_request(app_name, cfg, version))
        await respond("\n".join(lines))
        return
    try:
        build_url = await concourse.trigger_job(cfg.pipeline, job)
    except Exception:
        log.exception("Failed to trigger abandon for %s", app_name)
        created, failure = await _reconcile_failed_abandon_trigger(
            app_name, cfg, job, version, before
        )
        if created is None:
            # Any cancelled-hotfix lines already collected are a real state
            # change that happened before this failure; dropping them would
            # tell the user nothing was abandoned when their hotfix requests
            # are already gone.
            lines.extend(failure)
            await respond("\n".join(lines))
            return
        build_url = created
    _release_requesters.pop(app_name, None)
    # Report the trigger rather than a deletion: the build can still refuse,
    # e.g. when a release cut since is what its own check finds in flight. A
    # build that does not succeed left the release in flight, which the watch
    # reports in the channel.
    _start_release_build_watch(
        app_name,
        cfg,
        build_url,
        requester=requester,
        abandon_version=in_flight["version"],
    )
    lines.insert(
        0,
        f"🗑️ Release abandon triggered for `{app_name}` (last seen in flight: "
        f"{_describe_in_flight(in_flight)}). Build: {build_url}",
    )
    await respond("\n".join(lines))


# "{app}:{version}" for every promotion a click is currently driving, so a
# second click -- a double-tap, or two people racing on the same message --
# is refused rather than both closing the same issue. Nothing awaits between
# the check and the add, so it is atomic on the event loop (same reasoning as
# _checkbox_watchers). Process-local on purpose: a crash must not leave a
# promotion claimed forever.
_promoting: set[str] = set()


async def _update_promote_message(client, body, status: str) -> None:
    """Swap the clicked message's button for *status*, in place.

    Called only on a terminal outcome (promoted, or no open release issue
    remains for this version), never mid-flight: the message ts is stored
    nowhere, so nothing can repair this
    message later, and a message stranded without its button by a crash would
    be a release nobody can promote from Slack. Best-effort -- a failed edit
    is cosmetic and must never abort a promotion that is otherwise fine.
    """
    channel = (body.get("channel") or {}).get("id")
    message = body.get("message") or {}
    if not (channel and message.get("ts")):
        return
    try:
        blocks = [
            block
            for block in message.get("blocks") or []
            if block.get("type") != "actions"
        ]
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": status}]}
        )
        await client.chat_update(
            channel=channel, ts=message["ts"], text=status, blocks=blocks
        )
    except Exception:
        log.exception("Failed to update the promote message in %s", channel)


async def _handle_promote_button(repos, ack, body, say, client):
    await ack()
    # The button's value is "{app}:{version}", so it doubles as the claim key.
    value = body["actions"][0]["value"]
    app_name, version = value.split(":", 1)
    if value in _promoting:
        await say(f"⏳ `{app_name}` `{version}` is already being promoted.")
        return
    _promoting.add(value)
    try:
        await _promote_from_button(repos, body, say, client)
    finally:
        _promoting.discard(value)


async def _promote_from_button(  # noqa: PLR0913
    repos, body, say, client, *, block_override=False, shown_block=None
):
    """Close the release issue behind the button, which approves the deploy.

    The clicked message is edited only on a terminal outcome (promoted, or no
    open release issue remains for this version). On a retryable failure it is
    left untouched -- button intact -- and the error is posted to the channel
    instead.
    """
    app_name, version = body["actions"][0]["value"].split(":", 1)
    cfg, error = _resolve_app(repos, app_name)
    if cfg is None:
        await say(f"⚠️ {error}")
        return
    user_id = body["user"]["id"]
    # Only the close is serialized with the other release-state commands, as
    # for /doof promote; the nudge and the messages come after.
    async with _app_lock(app_name):
        closed = await _close_from_button(
            app_name,
            version,
            cfg,
            body,
            say,
            client,
            user_id,
            block_override=block_override,
            shown_block=shown_block,
        )
    if not closed:
        return
    deploy = await _nudge_release_gate(app_name, cfg)
    _release_requesters.pop(app_name, None)
    await _update_promote_message(
        client,
        body,
        f"🚀 <@{user_id}> approved this for Production. {deploy}",
    )
    # The edit above fires no notification; this channel post is what does.
    await say(
        f"🚀 <@{user_id}> approved `{app_name}` `{version}` for Production. {deploy}"
    )


async def _close_from_button(  # noqa: PLR0913, PLR0911
    app_name,
    version: str,
    cfg,
    body,
    say,
    client,
    user_id: str,
    *,
    block_override: bool = False,
    shown_block: str | None = None,
) -> bool:
    """Close the button's release issue, under the app lock; True if closed."""
    # First, before any slower GitHub call: Slack's trigger_id for the dialog
    # expires about three seconds after the click.
    block, block_error = await _current_block(app_name, cfg)
    if block_error:
        await say(block_error)
        return False
    if block and not block_override:
        # Not terminal: the button stays, and the dialog lets the user promote
        # anyway by typing the override phrase.
        await _open_block_modal(app_name, version, block, body, say, client)
        return False
    if block and shown_block != blocks.fingerprint(block):
        # The block was replaced while the dialog was open, so the approver
        # never saw this one.
        await say(
            f"⛔ `{app_name}`'s block changed while you were confirming: "
            f"{block.describe()}. Nothing promoted; click Promote again."
        )
        return False
    blocked = await _abandon_blocks_promotion(app_name, cfg)
    if blocked:
        # Not terminal: the button stays for once the abandon build is done.
        await say(blocked)
        return False
    try:
        issues = await github.open_release_issues(cfg.repo)
    except Exception:
        log.exception("Failed to fetch issues for promote button: %s", app_name)
        await say(f"⚠️ Failed to fetch release issues for `{app_name}`.")
        return False
    # The issue title is always just "Release {app_name}" -- the version only
    # ever appears in the body's "## Release <version>" header.
    matching = [i for i in issues if github.extract_version(i["body"]) == version]
    if not matching:
        # The issue is already closed: promoted some other way, abandoned
        # (the abandon job closes the gate issue labelled `ops:abandoned`),
        # closed by hand, or closed by an earlier click the bot died before
        # narrating. Settle the stale button rather than leave it reporting a
        # lookup failure, and keep the channel post neutral -- ✅ would read
        # as success for a release that never shipped.
        await _update_promote_message(
            client,
            body,
            # The info emoji is deliberate, not a confusable latin i.
            "ℹ️ No open release issue remains for this version — nothing to promote.",  # noqa: RUF001
        )
        await say(
            f"ℹ️ `{app_name}` `{version}` has no open release issue: "  # noqa: RUF001
            "already promoted or closed."
        )
        return False
    # The button was posted once every box was checked, but a box can be
    # unchecked since, and Production refuses an issue closed that way.
    unchecked = github.unchecked_items(matching[0]["body"])
    if unchecked:
        await say(await _unchecked_refusal(client, app_name, matching[0], unchecked))
        return False
    name = await slack_users.display_name(client, user_id)
    comment = f"Promoted to Production by {name} via Slack button."
    if block:
        comment += f"\n\nPromoted past a release block ({block.describe_plain()})."
    try:
        await github.close_release_issue(
            cfg.repo,
            matching[0]["number"],
            comment=comment,
        )
    except Exception:
        log.exception("Failed to close issue for %s %s", app_name, version)
        await say(f"⚠️ Failed to promote `{app_name}` `{version}`.")
        return False
    return True


_BLOCK_MODAL_ID = "promote_block_override"
_BLOCK_INPUT_BLOCK = "override_phrase"
_BLOCK_INPUT_ACTION = "phrase"


async def _open_block_modal(  # noqa: PLR0913
    app_name: str, version: str, block: blocks.Block, body, say, client
) -> None:
    """Warn that *app_name* is blocked and ask for the phrase to promote anyway."""
    message = body.get("message") or {}
    metadata = json.dumps(
        {
            "value": f"{app_name}:{version}",
            # What the user was shown; a block set since is not overridden.
            "block": blocks.fingerprint(block),
            "channel": (body.get("channel") or {}).get("id"),
            "ts": message.get("ts"),
            # The message text that stays when the button goes; Slack caps
            # private_metadata at 3000 characters, so not the whole message.
            "text": next(
                (
                    b["text"]["text"][:1500]
                    for b in message.get("blocks") or []
                    if b.get("type") == "section"
                ),
                "",
            ),
        }
    )
    view = {
        "type": "modal",
        "callback_id": _BLOCK_MODAL_ID,
        "private_metadata": metadata,
        "title": {"type": "plain_text", "text": "Release is blocked"},
        "submit": {"type": "plain_text", "text": "Promote anyway"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"⛔ `{app_name}` `{version}` is blocked from promotion: "
                        f"{block.describe()}."
                    ),
                },
            },
            {
                "type": "input",
                "block_id": _BLOCK_INPUT_BLOCK,
                "label": {
                    "type": "plain_text",
                    "text": f"To promote anyway, type: {blocks.OVERRIDE_PHRASE}",
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": _BLOCK_INPUT_ACTION,
                },
            },
        ],
    }
    try:
        await client.views_open(trigger_id=body["trigger_id"], view=view)
    except Exception:
        log.exception("Failed to open the block modal for %s", app_name)
        await say(
            f"{_block_refusal(app_name, block)} (The override dialog would not "
            "open, so use the command.)"
        )


async def _handle_block_override(repos, ack, body, client, view):
    """Promote past a block once the modal holds the override phrase."""
    phrase = (
        view["state"]["values"][_BLOCK_INPUT_BLOCK][_BLOCK_INPUT_ACTION].get("value")
        or ""
    )
    if not blocks.is_override(phrase):
        await ack(
            response_action="errors",
            errors={
                _BLOCK_INPUT_BLOCK: f"Type exactly: {blocks.OVERRIDE_PHRASE}",
            },
        )
        return
    await ack()
    meta = json.loads(view["private_metadata"])
    value = meta["value"]
    channel = meta.get("channel")

    async def say(text, **kwargs):
        if channel:
            await client.chat_postMessage(channel=channel, text=text, **kwargs)

    # Rebuilt in the shape the button handler gets, so one path serves both.
    synthetic = {
        "actions": [{"value": value}],
        "user": body["user"],
        "channel": {"id": channel},
        "message": {
            "ts": meta.get("ts"),
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": meta["text"]}}
            ]
            if meta.get("text")
            else [],
        },
    }
    if value in _promoting:
        await say(f"⏳ `{value}` is already being promoted.")
        return
    _promoting.add(value)
    try:
        await _promote_from_button(
            repos,
            synthetic,
            say,
            client,
            block_override=True,
            shown_block=meta.get("block"),
        )
    finally:
        _promoting.discard(value)


_CHECKBOX_POLL_SECONDS = 60

# Apps with a checkbox watcher already running, so a second
# `/doof wait-for-checkboxes` for the same app doesn't start a duplicate loop
# posting every progress message twice.
_checkbox_watchers: set[str] = set()


async def _watch_checkboxes(app, app_name, cfg, channel) -> None:
    """Poll a release checklist, reporting each author as they finish.

    Ported from the release-script bot's `wait for checkboxes`: the useful
    part is naming *who* is still outstanding, so the release manager can
    chase them, rather than reporting a bare unchecked count.

    Stops once everything is checked. The final "ready to promote" message and
    its button are left to `_notify_ready_to_promote`, which already covers
    every open release and dedupes on a label -- posting them here as well
    would double up.
    """
    try:
        while True:
            try:
                issues = await github.open_release_issues(cfg.repo)
            except Exception:
                log.exception("Checkbox watch: failed to poll issues for %s", app_name)
                await asyncio.sleep(_CHECKBOX_POLL_SECONDS)
                continue
            if not issues:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=(
                        f"`{app_name}`: no open release issue any more — "
                        "no longer watching checkboxes."
                    ),
                )
                return

            issue = issues[0]
            outstanding = github.unchecked_authors(issue["body"])
            if not outstanding:
                # Stop silently. `_notify_ready_to_promote` polls every open
                # release issue and posts the ready message *with the promote
                # button*, deduped by label -- announcing it here as well would
                # put two ready notifications in the channel, one of them
                # without the button.
                log.info(
                    "Checkbox watch: %s is fully checked; leaving the "
                    "ready-to-promote notification to the poller",
                    app_name,
                )
                return

            await asyncio.sleep(_CHECKBOX_POLL_SECONDS)

            try:
                refreshed = await github.open_release_issues(cfg.repo)
            except Exception:
                log.exception("Checkbox watch: failed to refresh %s", app_name)
                await asyncio.sleep(_CHECKBOX_POLL_SECONDS)
                continue
            if not refreshed:
                await asyncio.sleep(_CHECKBOX_POLL_SECONDS)
                continue
            still_outstanding = github.unchecked_authors(refreshed[0]["body"])
            newly_done = outstanding - still_outstanding
            if newly_done:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=(
                        f"Thanks for checking off your boxes, "
                        f"{await slack_users.format_authors(app.client, newly_done)}!"
                    ),
                )
    finally:
        _checkbox_watchers.discard(app_name)


def _checkbox_watch_preflight(repos, app_name):
    """Return (app, channel, None) if a watcher can start, else (None, None, error).

    The app is handed back rather than re-read from the module global by the
    caller, so the `_slack_app is None` check below is what narrows the type
    for everything downstream.
    """
    cfg, error = _resolve_app(repos, app_name, "wait-for-checkboxes")
    if cfg is None:
        return None, None, error
    channel = cfg.channel or os.environ.get("RELEASE_ANNOUNCE_CHANNEL")
    if not channel:
        return (
            None,
            None,
            f"No Slack channel configured for `{app_name}`, so there is nowhere "
            "to post checklist progress.",
        )
    if _slack_app is None:
        return None, None, "Bot is still starting up; try again in a moment."
    if app_name in _checkbox_watchers:
        return None, None, f"Already watching `{app_name}`'s release checklist."
    # Reserve the slot here rather than after the GitHub lookup below. Nothing
    # awaits between this check and the add, so it is atomic on the event loop;
    # claiming it later would let two concurrent invocations both pass this
    # check, interleave at open_release_issues, and start duplicate watchers
    # that post every progress message twice.
    _checkbox_watchers.add(app_name)
    return _slack_app, channel, None


async def _cmd_wait_for_checkboxes(repos, ack, respond, command, _context):
    """Watch a release checklist and report who is still outstanding."""
    await ack()
    app_name = command["text"].strip()
    app, channel, error = _checkbox_watch_preflight(repos, app_name)
    if error or app is None:
        await _refuse(respond, error)
        return
    cfg = repos[app_name]

    try:
        issues = await github.open_release_issues(cfg.repo)
    except Exception:
        log.exception("Failed to fetch release issues for %s", app_name)
        _checkbox_watchers.discard(app_name)
        await respond(f"❌ Failed to fetch release issues for `{app_name}`.")
        return
    if not issues:
        _checkbox_watchers.discard(app_name)
        await respond(f"No open release issue found for `{app_name}`.")
        return

    issue = issues[0]
    outstanding = github.unchecked_authors(issue["body"])
    checked, total = github.checklist_status(issue["body"])
    if not outstanding:
        _checkbox_watchers.discard(app_name)
        await respond(
            f"✅ `{app_name}`: all {total} checkboxes are already checked off. "
            f"<{issue['url']}|Release issue> is ready to promote."
        )
        return

    asyncio.create_task(  # noqa: RUF006
        _watch_checkboxes(app, app_name, cfg, channel)
    )
    await respond(
        f"👀 Watching `{app_name}`'s <{issue['url']}|release checklist> "
        f"({checked}/{total} checked).\n"
        f"Still waiting on: "
        f"{await slack_users.format_authors(app.client, outstanding)}"
    )


_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

# The most commits one hotfix may carry. The release resource refuses more
# (MAX_HOTFIX_COMMITS in ol-concourse resources/release), but only once the
# build is running and every request is spent, so it is refused here first.
_MAX_HOTFIX_COMMITS = 10


def _abbreviate(shas: list[str]) -> list[str]:
    """Return *shas* cut to seven digits, or in full if that makes two the same.

    Two commits can share their first seven digits, and a retry command that
    named both by the same seven would ask for one of them.
    """
    short = [sha[:7] for sha in shas]
    return short if len(set(short)) == len(set(shas)) else list(shas)


def _short_shas(shas: list[str]) -> str:
    """Render *shas* as Slack code spans, abbreviated where that is unambiguous."""
    return ", ".join(f"`{sha}`" for sha in _abbreviate(shas))


def _hotfix_command(app_name: str, shas: list[str]) -> str:
    """Return the `/doof hotfix` that requests *shas* again."""
    return f"/doof hotfix {app_name} {' '.join(_abbreviate(shas))}"


def _those(shas: list[str]) -> str:
    return "that commit" if len(shas) == 1 else "those commits"


async def _withdraw_hotfix_requests(repo: str, shas: list[str]) -> bool:
    """Delete the requests just made for *shas*; return whether they all went."""
    try:
        await github.cancel_hotfix_requests(repo, shas)
    except Exception:
        log.exception("Failed to withdraw hotfix requests %s in %s", shas, repo)
        return False
    return True


async def _resolve_hotfix_refs(cfg, refs) -> tuple[list[str], list[str]]:
    """Return (full shas, refs that cannot be found) for *refs*, in order.

    A commit named twice, or by two abbreviations, counts once.
    """
    shas: list[str] = []
    missing: list[str] = []
    for ref in refs:
        try:
            sha = await github.resolve_commit(cfg.repo, ref)
        except Exception:
            log.exception("Failed to resolve %s in %s", ref, cfg.repo)
            missing.append(ref)
            continue
        if sha not in shas:
            shas.append(sha)
    return shas, missing


async def _make_hotfix_requests(cfg, app_name, shas, pending) -> str | None:
    """Request every commit of *shas* not already *pending*; return an error or None.

    A request that fails part way is withdrawn, so the commits before it are
    not left for the next release build to cut as a hotfix nobody asked for.
    The commit whose request failed is withdrawn too: GitHub can create a tag
    and still fail the response, e.g. on a timeout.  It was not pending, so the
    tag, if there is one, is this command's own.
    """
    requested: list[str] = []
    for sha in shas:
        if sha in pending:
            continue
        try:
            await github.request_hotfix(cfg.repo, sha)
        except Exception:
            log.exception("Failed to request hotfix of %s for %s", sha, app_name)
            error = f"❌ Failed to request a hotfix of `{sha[:7]}`."
            if not await _withdraw_hotfix_requests(cfg.repo, [*requested, sha]):
                if requested:
                    return (
                        f"{error} The {len(requested)} already requested could not "
                        f"be withdrawn; `/doof abandon {app_name}` cancels them."
                    )
                return (
                    f"{error} If it was created anyway, `/doof abandon {app_name}` "
                    "cancels it."
                )
            return error + (" Nothing was requested." if requested else "")
        requested.append(sha)
    return None


async def _hotfix_blocker(cfg, app_name, shas):
    """Return (pending requests, None), or (None, why *shas* cannot be requested).

    The release resource refuses an in-flight release too, but only once the
    build is running, so it is checked here first. A request already pending
    for the same commit is reused, which is what makes `/doof hotfix` safe to
    re-run after a failed trigger. Anything pending that is not part of this
    request is refused: every pending request would be cut as one hotfix.
    """
    try:
        in_flight = await github.in_flight_release(cfg.repo)
        pending = await github.pending_hotfix_requests(cfg.repo)
    except Exception:
        log.exception("Failed to check release state for %s", app_name)
        return None, (
            f"❌ Could not check `{app_name}`'s release state. Not requesting a hotfix."
        )
    if in_flight:
        return None, (
            f"Release {_describe_in_flight(in_flight)} is in flight for "
            f"`{app_name}`. Promote it or `/doof abandon {app_name}` before "
            "cutting a hotfix."
        )
    others = [p for p in pending if p not in shas]
    if others:
        return None, (
            f"A hotfix of {_short_shas(others)} is already pending for "
            f"`{app_name}`. `/doof abandon {app_name}` cancels it."
        )
    # A hotfix build that has been triggered but not cut has no release branch
    # yet, so GitHub shows nothing in flight. `_app_lock` serializes commands,
    # not builds: requests made now would change the pending set under it, and
    # its cut deletes every tag, these included.
    try:
        running = await concourse.active_build_url(
            cfg.pipeline, config.job_name(app_name, cfg, "release_job")
        )
    except Exception:
        log.exception("Failed to check for a running release build: %s", app_name)
        return None, (
            f"❌ Could not check whether a release build for `{app_name}` is "
            "already running. Not requesting a hotfix."
        )
    if running:
        return None, (
            f"A release build for `{app_name}` is already running: {running}. "
            "Wait for it to finish before requesting a hotfix."
        )
    return pending, None


async def _request_hotfix(cfg, app_name, refs):
    """Request a hotfix of *refs*; return (full shas, None) or (None, error).

    Every ref is resolved before the first request is made, so a typo in the
    third hash never leaves two requests on the remote: any request left there
    is cut by the next release build, as a hotfix, until someone abandons it.
    """
    shas, missing = await _resolve_hotfix_refs(cfg, refs)
    if missing:
        names = ", ".join(f"`{ref}`" for ref in missing)
        found = f"❌ Could not find commit {names} in `{cfg.repo}`."
        return None, found + (" Nothing was requested." if len(refs) > 1 else "")
    pending, error = await _hotfix_blocker(cfg, app_name, shas)
    if pending is None:
        return None, error
    if error := await _make_hotfix_requests(cfg, app_name, shas, pending):
        return None, error
    return shas, None


async def _cmd_hotfix(repos, ack, respond, command, context):
    """Cut a hotfix: what production runs plus one or more commits.

    The SHAs reach the release job through `hotfix/<sha>` tags, one per commit,
    because triggering a Concourse job carries no parameters. The release
    resource's check sees the tags and hands the job one hotfix version;
    cutting it deletes every tag, whether or not the cut succeeds, so a failed
    cut is retried by naming all the commits again.
    """
    await ack()
    app_name, _, rest = command["text"].strip().partition(" ")
    # A commit typed twice is one commit. Commas are separators too, for a
    # list pasted from somewhere else.
    refs = list(dict.fromkeys(rest.lower().replace(",", " ").split()))
    cfg, error = _resolve_app(repos, app_name, "hotfix")
    if cfg is None:
        await _refuse(respond, error)
        return
    bad = [ref for ref in refs if not _COMMIT_SHA_RE.match(ref)]
    if not refs or bad:
        if not refs:
            problem = "`/doof hotfix` needs the commit to hotfix."
        else:
            names = ", ".join(f"`{slack_text.escape(ref)}`" for ref in bad)
            verb = "is not a commit SHA" if len(bad) == 1 else "are not commit SHAs"
            problem = f"{names} {verb}."
        await _refuse(respond, f"{problem}\n{_usage_hint(repos, 'hotfix')}")
        return
    if len(refs) > _MAX_HOTFIX_COMMITS:
        await _refuse(
            respond,
            f"A hotfix carries at most {_MAX_HOTFIX_COMMITS} commits and "
            f"{len(refs)} were given. A hotfix is production plus a fix; "
            f"`/doof release {app_name}` ships more.\n{_usage_hint(repos, 'hotfix')}",
        )
        return
    async with _app_lock(app_name):
        await _hotfix(respond, app_name, cfg, refs, context)


async def _hotfix(respond, app_name, cfg, refs, context):
    shas, error = await _request_hotfix(cfg, app_name, refs)
    if shas is None:
        await respond(error)
        return

    retry = (
        f"The hotfix is requested but not started: "
        f"`{_hotfix_command(app_name, shas)}` retries, "
        f"`/doof abandon {app_name}` cancels."
    )
    try:
        # Same reason as /doof release: without a check, the job binds the
        # version Concourse last recorded, which knows nothing of the request.
        await concourse.check_resource(cfg.pipeline, f"{app_name}-release")
        build_url = await concourse.trigger_job(
            cfg.pipeline, config.job_name(app_name, cfg, "release_job")
        )
    except Exception:
        log.exception("Failed to trigger hotfix for %s", app_name)
        await respond(f"❌ Failed to trigger the hotfix build. {retry}")
        return

    requester = (context or {}).get("user_id")
    if requester:
        _release_requesters[app_name] = requester
    # Before the reply, for the same reason as in `_release`.
    _start_release_build_watch(
        app_name, cfg, build_url, requester=requester, hotfix_shas=shas
    )
    await respond(
        f"🚑 Hotfix of {_short_shas(shas)} triggered for `{app_name}`: what "
        f"production runs plus {_those(shas)}. Build: {build_url}"
    )


# Release builds run for minutes. The limit stops a watch on a build that
# never finishes (stuck `pending` on a paused pipeline or with no workers, or
# a hung step) from polling forever.
_RELEASE_BUILD_POLL_SECONDS = 30
_RELEASE_BUILD_WATCH_LIMIT = timedelta(hours=6)

_BUILD_STATUS_PHRASES = {
    "failed": "failed",
    "errored": "errored",
    "aborted": "was aborted",
}


def _start_release_build_watch(  # noqa: PLR0913
    app_name,
    cfg,
    build_url,
    *,
    requester: str | None,
    hotfix_shas: list[str] | None = None,
    abandon_version: str | None = None,
) -> None:
    """Report in the app's channel if the build at *build_url* does not succeed.

    *abandon_version* marks the build as the abandon job's rather than a
    release cut, and names the release it was asked to cancel.
    """
    channel = _announce_channel(cfg)
    if _slack_app is None or not channel:
        log.warning(
            "Not watching %s for %s: no Slack channel to report a failure in",
            build_url,
            app_name,
        )
        return
    asyncio.create_task(  # noqa: RUF006
        _watch_release_build(
            _slack_app,
            app_name,
            cfg,
            build_url,
            channel,
            requester=requester,
            hotfix_shas=hotfix_shas,
            abandon_version=abandon_version,
        )
    )


async def _watch_release_build(  # noqa: PLR0913
    app,
    app_name,
    cfg,
    build_url,
    channel,
    *,
    requester: str | None,
    hotfix_shas: list[str] | None = None,
    abandon_version: str | None = None,
) -> None:
    """Poll a release build and post the way forward if it does not succeed.

    The watch lives in this process only, so a bot restart drops it. The
    stuck-release nag still covers a cut that never finished.
    """
    build = concourse.build_id(build_url)
    polls = int(
        _RELEASE_BUILD_WATCH_LIMIT.total_seconds() // _RELEASE_BUILD_POLL_SECONDS
    )
    for _ in range(polls):
        await asyncio.sleep(_RELEASE_BUILD_POLL_SECONDS)
        try:
            status = await concourse.build_status(build)
        except Exception:
            log.exception("Failed to poll release build %s for %s", build_url, app_name)
            continue
        if status not in concourse.TERMINAL_BUILD_STATUSES:
            continue
        if status == "succeeded":
            return
        if abandon_version:
            text = await _abandon_failure_text(
                app_name, cfg, build_url, status, requester, abandon_version
            )
        else:
            text = await _build_failure_text(
                app_name, cfg, build_url, status, requester, hotfix_shas
            )
        try:
            await app.client.chat_postMessage(
                channel=await slack_channels.resolve(app.client, channel), text=text
            )
        except Exception:
            # Retried on the next poll: a build that failed before its cut
            # leaves nothing in flight for the stuck-release reminder to find.
            log.exception(
                "Failed to report release build %s for %s", build_url, app_name
            )
            continue
        return
    log.warning("Stopped watching %s for %s: still not finished", build_url, app_name)


async def _abandon_failure_text(  # noqa: PLR0913
    app_name, cfg, build_url, status: str, requester: str | None, version: str
) -> str:
    """Say an abandon build did not succeed, and what is left to clean up.

    The job refuses rather than guesses (nothing in flight, a version that
    was never cut, a tag that could not be deleted), and a refused abandon
    leaves the release in flight. It can also fail *after* deleting the
    release, when retiring the issue fails or the build is aborted between
    the two puts. The release is then gone but its issue is open and
    unlabelled, and closing it starts a Production deploy of a release that
    no longer exists, so that case names the issue and the fix. Without this,
    the only trace in Slack was "abandon triggered".

    Everything is judged against *version*, the release the build was asked
    to cancel, not whatever is newest in flight by the time the build ends:
    a release cut in between is a different release, and `/doof abandon`
    would cancel that one, so it is never suggested for it.

    *version* is what `/doof abandon` saw before triggering, and the job
    re-reads what is in flight when it runs. The abandon request
    `/doof abandon` pushes names *version*, and with `require_request` set on
    the job the release resource refuses any other, so a release cut in the
    seconds between is refused, not cancelled, and this text names the
    release the build was bound to.
    """
    mention = f"<@{requester}> " if requester else ""
    lines = [
        f"❌ {mention}`{app_name}` abandon build of {version} "
        f"{_BUILD_STATUS_PHRASES[status]}: {build_url}"
    ]
    retire = (
        f"label it `{github.ABANDONED_LABELS[0]}` and close it. Closed without "
        "that label, it starts a Production deploy of a release that no longer "
        "exists."
    )
    try:
        target_in_flight = await github.release_branch_exists(cfg.repo, version)
        in_flight = await github.in_flight_release(cfg.repo)
    except Exception:
        log.exception("Failed to check in-flight release for %s", app_name)
        # `/doof abandon` cancels the newest release in flight, and with the
        # lookup down nothing says that is still *version*, so no retry here.
        lines.append(
            f"Could not verify that {version} is the newest release in "
            f"flight. Check `/doof release-status {app_name}`, and do not "
            f"retry unless {version} is the newest. If {version} is gone and "
            f"its release issue is still open, {retire}"
        )
        return "\n".join(lines)
    other = in_flight if in_flight and in_flight["version"] != version else None
    if target_in_flight:
        lines.append(
            f"{version} is still in flight, so nothing was abandoned. Its "
            "release issue, if it has one, is untouched, and closing it would "
            "ship the release."
        )
        if other:
            # `/doof abandon` cancels the newest release in flight.
            lines.append(
                f"Release {_describe_in_flight(other)} is in flight too, so "
                f"`/doof abandon {app_name}` would cancel that one, not "
                f"{version}. Ask platform engineering to abandon {version}."
            )
        else:
            lines.append(f"To try again: `/doof abandon {app_name}`")
        return "\n".join(lines)
    if other:
        lines.append(
            f"Release {_describe_in_flight(other)} was cut since; it is a "
            "different release and this build did not touch it."
        )
    try:
        issue = await github.release_issue_for_version(cfg.repo, version)
    except Exception:
        log.exception("Failed to find the release issue for %s %s", app_name, version)
        lines.append(
            f"{version} is no longer in flight, but its release issue could "
            f"not be checked. If it is still open, {retire}"
        )
        return "\n".join(lines)
    abandoned = bool(issue) and (
        github.release_state(issue.get("labels") or []) == "abandoned"
    )
    is_open = bool(issue) and issue.get("state") == "open"
    if issue and is_open and not abandoned:
        lines.append(
            f"{version} is no longer in flight, but its release issue "
            f"<{issue['url']}|#{issue['number']}> is still open: {retire}"
        )
    elif issue and is_open:
        # Labelled, so Production skips it, but nobody will close it.
        lines.append(
            f"{version} was abandoned and its release issue "
            f"<{issue['url']}|#{issue['number']}> is labelled "
            f"`{github.ABANDONED_LABELS[0]}` but still open: close it."
        )
    elif abandoned:
        lines.append(
            f"{version} was abandoned and its release issue retired, so there "
            "is nothing left to do."
        )
    else:
        lines.append(
            f"{version} is no longer in flight, so it was finished or "
            "abandoned another way. The build log says what happened."
        )
    return "\n".join(lines)


async def _build_failure_text(  # noqa: PLR0913
    app_name,
    cfg,
    build_url,
    status: str,
    requester: str | None,
    hotfix_shas: list[str] | None,
) -> str:
    """Say a release build did not succeed, and which command to run next.

    The advice is always a `/doof` command, never "re-run the build in
    Concourse". A re-run keeps the version it was scheduled with but cuts the
    tracked branch as it is now, so once the build has pushed its tag and the
    branch has moved on, the re-run refuses to overwrite the tag; a re-run of
    a version abandoned or superseded since is refused outright. The commands
    below work from every state this job can stop in, because they start from
    a fresh check of what is in flight.
    """
    what = (
        f"hotfix build of {_short_shas(hotfix_shas)}"
        if hotfix_shas
        else "release build"
    )
    mention = f"<@{requester}> " if requester else ""
    lines = [
        f"❌ {mention}`{app_name}` {what} {_BUILD_STATUS_PHRASES[status]}: {build_url}"
    ]
    try:
        in_flight = await github.in_flight_release(cfg.repo)
    except Exception:
        log.exception("Failed to check in-flight release for %s", app_name)
        # Both commands refuse, naming `supersede` or `/doof abandon`, when a
        # release is in the way, so either is safe to suggest blind.
        if hotfix_shas:
            lines.append(
                "Could not check what is in flight. To try again: "
                f"`{_hotfix_command(app_name, hotfix_shas)}`, which says if a "
                "release must be abandoned first."
            )
        else:
            lines.append(
                "Could not check what is in flight. To try again: "
                f"`/doof release {app_name}`, which says if it needs "
                f"`{_SUPERSEDE}` first."
            )
        return "\n".join(lines)
    if hotfix_shas:
        # A hotfix refuses to start while a release is in flight, and
        # superseding would cut the tracked branch rather than the hotfix.
        # `/doof abandon` only triggers the abandon job, so a hotfix typed
        # straight after it still finds the release in flight.
        retry = f"`{_hotfix_command(app_name, hotfix_shas)}`"
        if in_flight:
            lines.append(
                f"Release {_describe_in_flight(in_flight)} is in flight. To try "
                f"again: `/doof abandon {app_name}`, and once that build "
                f"finishes, {retry}"
            )
        else:
            lines.append(f"To try again: {retry}")
        if len(hotfix_shas) > 1:
            # The release resource spends every request when a cut fails.
            lines.append(
                "A failed cut spends every request, so retrying names every commit."
            )
    elif in_flight:
        lines += [
            f"Release {_describe_in_flight(in_flight)} is in flight.",
            f"• To try again: `/doof release {app_name} {_SUPERSEDE} "
            f"{in_flight['version']}`",
            f"• To drop it: `/doof abandon {app_name}`",
        ]
    else:
        lines.append(f"To try again: `/doof release {app_name}`")
    return "\n".join(lines)


async def _cmd_help(
    repos: dict[str, config.AppConfig],
    ack: _SlackCallable,
    respond: _SlackCallable,
    _command: dict[str, Any],
    _context: dict[str, Any],
) -> None:
    await ack()
    # Name the apps too: the usage alone leaves <app> to guesswork, and a
    # guess at a legacy app is refused.
    await respond(f"{_USAGE}\n{_app_lists(repos)}")


def _format_elapsed(elapsed: timedelta) -> str:
    """Render a duration as its two largest units, e.g. `3d 4h` or `5m 2s`."""
    seconds = max(int(elapsed.total_seconds()), 0)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = [
        f"{value}{unit}"
        for value, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s"))
        if value
    ]
    return " ".join(parts[:2]) or "0s"


# A poller is reported as overdue once its last iteration is this many poll
# intervals old: one late cycle is a slow GitHub, three is a wedged loop.
_POLL_OVERDUE_INTERVALS = 3


async def _cmd_uptime(
    _repos: dict[str, config.AppConfig],
    ack: _SlackCallable,
    respond: _SlackCallable,
    _command: dict[str, Any],
    _context: dict[str, Any],
) -> None:
    """Report that the bot is up, since when, and whether its pollers run.

    Doof's `uptime` mattered because Doof fell over; this bot's failure is
    quieter. A dropped Socket Mode connection makes slash commands time out
    with no error anywhere -- an answer here at least proves the connection
    is up -- and a wedged background loop stops announcements without a
    trace, which the per-poller heartbeat surfaces.
    """
    await ack()
    now = datetime.now(tz=UTC)
    pod = os.environ.get("HOSTNAME", "unknown pod")
    lines = [
        f"🟢 Up {_format_elapsed(now - _started_at)} "
        f"(since {_started_at:%Y-%m-%d %H:%M} UTC) on `{pod}`."
    ]
    for name, interval in _POLLERS.items():
        heartbeat = _poll_heartbeats.get(name)
        every = timedelta(seconds=interval)
        if heartbeat is None:
            # A first pass wedged inside an await never beats at all, so
            # measure from process start rather than reading as a fresh boot.
            status = f"• {name} poller: has not finished a pass yet"
            if now - _started_at > every * _POLL_OVERDUE_INTERVALS:
                status += f" ⚠️ overdue (runs every {_format_elapsed(every)})"
            lines.append(status)
            continue
        finished_at, ok = heartbeat
        age = now - finished_at
        status = f"• {name} poller: last pass {_format_elapsed(age)} ago"
        if age > every * _POLL_OVERDUE_INTERVALS:
            status += f" ⚠️ overdue (runs every {_format_elapsed(every)})"
        if not ok:
            status += " — some of its calls failed; see the bot's logs"
        lines.append(status)
    await respond("\n".join(lines))


async def _deployment_line(cfg: config.AppConfig, environment: str) -> str:
    """Describe what *cfg*'s app runs in *environment*, and any newer attempt.

    A Deployment is marked successful only when its whole QA or Production
    job finishes, after the Pulumi deploy. A job that deployed and then failed
    a later step leaves the environment running something newer than the last
    success, so the newest attempt is named whenever it is not that success.
    """
    try:
        report = await github.deployment_report(cfg.repo, environment)
    except Exception:
        log.exception("Failed to read %s deployments for %s", environment, cfg.repo)
        return f"• {environment}: ⚠️ could not read its deployments"
    deployment, newer = report["success"], report["newer"]
    line = f"• {environment}: " + (
        _describe_deployment(cfg, deployment)
        if deployment
        else "no successful deployment recorded"
    )
    if newer:
        age = _format_elapsed(datetime.now(tz=UTC) - newer["created_at"])
        sha = newer["sha"]
        commit = f"<https://github.com/{cfg.repo}/commit/{sha}|{sha[:7]}>"
        line += (
            f"\n    ↳ newer: {newer['version']} · {commit} started {age} ago, "
            f"not successful ({newer['state']}), so it may be partly deployed"
        )
    return line


def _describe_deployment(cfg: config.AppConfig, deployment: dict[str, Any]) -> str:
    version = deployment["version"]
    if deployment["url"]:
        # The github-deployments resource points this at the Concourse build.
        version = f"<{deployment['url']}|{version}>"
    sha = deployment["sha"]
    commit = f"<https://github.com/{cfg.repo}/commit/{sha}|{sha[:7]}>"
    age = _format_elapsed(datetime.now(tz=UTC) - deployment["deployed_at"])
    return f"{version} · {commit} · deployed {age} ago"


async def _cmd_version(
    repos: dict[str, config.AppConfig],
    ack: _SlackCallable,
    respond: _SlackCallable,
    command: dict[str, Any],
    _context: dict[str, Any],
) -> None:
    """Report the release version and commit RC and Production are running.

    Replaces Doof's `version` (what production runs) and `hash <rc|prod>`
    (the commit a server runs) with one answer read from the GitHub
    Deployments the pipeline records. Doof's `hash ci` has no equivalent: CI
    records no Deployment, and it redeploys every commit on the default
    branch, so the answer is the branch head.
    """
    await ack()
    app_filter = command["text"].strip()
    if app_filter:
        cfg, error = _resolve_app(repos, app_filter, "version")
        if cfg is None:
            await _refuse(respond, error)
            return
        targets = {app_filter: cfg}
    else:
        targets = config.release_workflow_apps(repos)
    if not targets:
        await respond(
            "No apps are on the release-resource workflow yet, so none has "
            "recorded deployments to report."
        )
        return
    environments = (github.PRODUCTION_ENVIRONMENT, github.RC_ENVIRONMENT)
    found = await asyncio.gather(
        *(
            _deployment_line(cfg, environment)
            for cfg in targets.values()
            for environment in environments
        )
    )
    lines = []
    for index, name in enumerate(targets):
        lines.append(f"*{name}*")
        lines += found[index * len(environments) : (index + 1) * len(environments)]
    legacy = [name for name, cfg in repos.items() if not cfg.release_workflow]
    if legacy and not app_filter:
        # Same reason as release-status: a silently short list reads as
        # "these are all the apps".
        lines.append(
            f"_Not shown -- the legacy pipeline records no deployments: "
            f"{', '.join(legacy)}._"
        )
    await respond("\n".join(lines))


_SUBCOMMANDS = {
    "release": _cmd_release,
    "hotfix": _cmd_hotfix,
    "preview": _cmd_preview,
    "release-notes": _cmd_release_notes,
    "release-status": _cmd_release_status,
    "wait-for-checkboxes": _cmd_wait_for_checkboxes,
    "promote": _cmd_promote,
    "publish": _cmd_publish,
    "abandon": _cmd_abandon,
    "block": _cmd_block,
    "unblock": _cmd_unblock,
    "version": _cmd_version,
    "uptime": _cmd_uptime,
    "help": _cmd_help,
}
_PRIVATE_SUBCOMMANDS = frozenset({"help", "uptime"})


def _in_channel(respond):
    """Wrap `respond` so its message posts visibly to the channel.

    Slash command responses are ephemeral (visible only to the invoker) by
    default; release state needs to be visible to the whole team.
    """

    async def wrapped(*args, **kwargs):
        kwargs.setdefault("response_type", "in_channel")
        await respond(*args, **kwargs)

    return wrapped


# How much of a command the announcement echoes. It is posted before a
# handler can decide to refuse, so anything anyone types reaches the channel;
# an attribution is one line, not a transcript.
_ECHO_LIMIT = 120


def _attribution(command: dict[str, Any], context: dict[str, Any] | None) -> str | None:
    """Name whoever ran a command, echoing what they typed, or None if unknown.

    The channel sees release state but not who asked for it, which is why
    `/doof promote` already records its requester by hand. Rendering it here,
    off the dispatcher, covers every subcommand including ones added later.
    """
    user = (context or {}).get("user_id") or command.get("user_id")
    if not user:
        return None
    invocation = f"{command.get('command', '/doof')} {command['text']}".strip()
    if len(invocation) > _ECHO_LIMIT:
        invocation = invocation[:_ECHO_LIMIT].rstrip() + "…"
    # Escape after cutting, or the cut lands mid-entity. The echo is whatever
    # someone typed and it goes inside a code span, so a backtick in it would
    # close the span and let the rest render as mrkdwn.
    invocation = slack_text.escape(invocation).replace("`", "'")
    return f"<@{user}> requested `{invocation}`"


def _announcing(
    ack: _SlackCallable, respond: _SlackCallable, attribution: str
) -> _SlackCallable:
    """Wrap `ack` so acknowledging a command announces who ran it, once.

    Hooking `ack` rather than announcing from the dispatcher keeps the extra
    round-trip off the path to Slack's 3s acknowledgement deadline, while
    still putting the announcement ahead of the GitHub and Concourse work a
    handler does before it says anything itself.
    """
    announced = False

    async def wrapped(*args, **kwargs):
        nonlocal announced
        await ack(*args, **kwargs)
        if not announced:
            announced = True
            try:
                await respond(attribution, response_type="in_channel")
            except Exception:
                # Hooking `ack` puts this ahead of everything the handler
                # does, so a failure to say who ran a command must not take
                # the command itself down with it.
                log.exception("Failed to announce who ran a command")

    return wrapped


async def _cmd_doof(repos, ack, respond, command, context):
    parts = command["text"].split(None, 1)
    if not parts or parts[0] not in _SUBCOMMANDS:
        await _cmd_help(repos, ack, respond, command, context)
        return
    subcommand, *rest = parts
    sub_command = dict(command, text=rest[0] if rest else "")
    # Release state is for the whole channel; asking how to use the bot, or
    # whether it is alive, is not.
    if subcommand not in _PRIVATE_SUBCOMMANDS:
        respond = _in_channel(respond)
        # Built from `command`, not `sub_command`: the echo is what was typed.
        attribution = _attribution(command, context)
        if attribution:
            ack = _announcing(ack, respond, attribution)
    await _SUBCOMMANDS[subcommand](repos, ack, respond, sub_command, context)


def create_app():
    global _slack_app  # noqa: PLW0603
    repos = config.load_repos_config()
    _libraries.update(config.load_libraries_config())
    _unpublishable_libraries.update(config.load_unpublishable_libraries())
    # Before any handler can run: an author resolved once is cached for a day,
    # so installing the overrides late would leave the first poll's fallbacks
    # in place well past boot.
    slack_users.configure_overrides(config.load_slack_user_overrides())
    app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])
    app.command("/doof")(partial(_cmd_doof, repos))
    app.action("promote_production")(partial(_handle_promote_button, repos))
    app.view(_BLOCK_MODAL_ID)(partial(_handle_block_override, repos))
    _slack_app = app
    return app, repos


_READY_TO_PROMOTE_POLL_SECONDS = 120


def _announce_channel(cfg) -> str | None:
    """Return the Slack channel for proactive posts about *cfg*'s app, if any."""
    return cfg.channel or os.environ.get("RELEASE_ANNOUNCE_CHANNEL")


def _ready_to_promote_blocks(
    app_name: str, version: str, issue_url: str, requester: str | None = None
) -> list[dict[str, object]]:
    cc = f" cc <@{requester}>" if requester else ""
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"✅ *`{app_name}` {version}* — all checklist items are "
                    f"checked off. <{issue_url}|Release issue> ready for "
                    f"promotion.{cc}"
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "🚀 Promote to Production"},
                    "style": "primary",
                    "action_id": "promote_production",
                    "value": f"{app_name}:{version}",
                    # One stray click otherwise ships to Production. Doof's
                    # "Finish the release" button asked first, too.
                    "confirm": {
                        "title": {
                            "type": "plain_text",
                            "text": "Promote to Production?",
                        },
                        "text": {
                            "type": "plain_text",
                            "text": (
                                "This closes the release issue and deploys "
                                f"{app_name} {version} to Production."
                            ),
                        },
                        "confirm": {"type": "plain_text", "text": "Promote"},
                        "deny": {"type": "plain_text", "text": "Cancel"},
                    },
                }
            ],
        },
    ]


async def _notify_ready_to_promote(app, repos) -> bool:  # noqa: C901
    """Notify Slack for any open release issue whose checklist is now fully checked.

    Marks each notified issue with `github.PROMOTE_READY_LABEL` so repeated
    polls don't re-send the same notification every cycle.

    Returns whether every call in the pass succeeded, for the `/doof uptime`
    heartbeat. Each failure is caught per app so one broken app cannot starve
    the rest -- which also means a pass in which *every* call fails (a revoked
    GitHub App key, GitHub down) raises nothing, and only this says so. The
    two release-progress steps return the same.
    """
    ok = True
    for app_name, cfg in repos.items():
        channel = _announce_channel(cfg)
        if not channel:
            continue
        try:
            issues = await github.open_release_issues(cfg.repo)
        except Exception:
            ok = False
            log.exception("Failed to poll release issues for %s", app_name)
            continue
        for issue in issues:
            if set(issue["labels"]).intersection(github.PROMOTE_READY_LABELS):
                continue
            # An infrastructure-only issue's checklist is its ol-infrastructure
            # pull requests. It names no version for the promote button, and
            # it is promoted by closing it.
            if not github.is_fully_checked(issue["body"]) or _is_infrastructure_gate(
                app_name, issue["title"]
            ):
                continue
            version = github.extract_version(issue["body"])
            if not version:
                # The promote button's value is "{app_name}:{version}", and
                # _handle_promote_button matches it back to an issue via
                # extract_version(issue["body"]). Falling back to the title
                # here (which never contains a version -- it's always just
                # "Release {app_name}") would produce a button that can never
                # find its issue. Skip rather than send a broken button.
                log.warning(
                    "Release issue #%s for %s has no version header; skipping"
                    " ready-to-promote notification",
                    issue["number"],
                    app_name,
                )
                continue
            try:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=f"✅ `{app_name}` {version} is ready to promote.",
                    blocks=_ready_to_promote_blocks(
                        app_name,
                        version,
                        issue["url"],
                        _release_requesters.get(app_name),
                    ),
                )
            except Exception:
                ok = False
                log.exception(
                    "Failed to send ready-to-promote notification for %s", app_name
                )
                continue
            # The mention has been delivered. Dropping it here keeps a failed
            # add_issue_label below -- which leaves the issue eligible on
            # every 120s poll -- from re-pinging the same person on each
            # repeat; the duplicate message is a nuisance, a repeating
            # notification is not.
            _release_requesters.pop(app_name, None)
            try:
                await github.add_issue_label(
                    cfg.repo, issue["number"], github.PROMOTE_READY_LABEL
                )
            except Exception:
                ok = False
                # The notification already went out -- only the "don't repeat
                # this" bookkeeping failed. Log distinctly from a notify
                # failure so the two aren't conflated; worst case this issue
                # gets re-notified next poll cycle, which is a minor nuisance
                # next to silently never notifying at all.
                log.exception(
                    "Sent ready-to-promote notification for %s but failed to"
                    " apply %s label; issue #%s may be re-notified next poll",
                    app_name,
                    github.PROMOTE_READY_LABEL,
                    issue["number"],
                )
            else:
                # After the label sticks, so a label that keeps failing cannot
                # add a block comment to the issue on every poll.
                await _note_block_on_issue(app_name, cfg, issue)
    return ok


async def _poll_ready_to_promote_loop(app, repos) -> None:
    # Check-then-sleep, not sleep-then-check: a release can already be fully
    # checked and waiting at the moment the bot starts (e.g. after a
    # deploy/restart), and sleeping first would delay that notification by up
    # to _READY_TO_PROMOTE_POLL_SECONDS for no reason.
    while True:
        ok = False
        try:
            ok = await _notify_ready_to_promote(app, repos)
        except Exception:
            # Without this, any unexpected exception here kills the
            # background task permanently and silently -- the feature stops
            # working with no log until someone notices and restarts the pod.
            log.exception("ready-to-promote poll iteration failed")
        _poll_heartbeats[_READY_TO_PROMOTE_POLLER] = (datetime.now(tz=UTC), ok)
        await asyncio.sleep(_READY_TO_PROMOTE_POLL_SECONDS)


_RELEASE_PROGRESS_POLL_SECONDS = 120
# Doof nagged when a deploy had not landed within a timeout and then repeated
# every 24h; that nag was the only thing in Slack that made a stalled release
# visible. ol-analytics-api's releases/2026.8.3.1 sat cut-but-unfinished from
# 2026-08-03 with no red build and no message anywhere.
# 16h rather than 24h because reminders only go out in the 10:00 ET window
# below: a release cut by 18:00 ET is reminded about the next morning instead
# of the morning after.
_DEFAULT_STUCK_AFTER_HOURS = 16.0

# The reminder goes out in one fixed daily window, not 24h after the last one.
# "The last one" lived only in process memory, so every bot rollout or pod
# reschedule reset it and the next poll re-posted: xpro 2026.10.27.1 was
# reminded at 13:35, 15:38 and 23:07 ET on 2026-10-28, each a new pod. A fixed
# window needs no stored state. A restart repeats a reminder only if it lands
# inside the window, and the reminder arrives in working hours rather than
# whenever the release happened to be cut. The window spans many polls, so a
# failed post is retried.
_STUCK_NAG_TIMEZONE = ZoneInfo("America/New_York")
_STUCK_NAG_AT = time(10, 0)
_STUCK_NAG_WINDOW = timedelta(minutes=30)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _stuck_nag_window_start(now: datetime) -> datetime | None:
    """Return when today's reminder window opened if *now* is inside it, else None."""
    local = now.astimezone(_STUCK_NAG_TIMEZONE)
    start = datetime.combine(local.date(), _STUCK_NAG_AT, tzinfo=_STUCK_NAG_TIMEZONE)
    if start <= local < start + _STUCK_NAG_WINDOW:
        return start
    return None


def _stuck_release_after() -> timedelta:
    raw = os.environ.get("RELEASE_STUCK_AFTER_HOURS", "").strip()
    if not raw:
        return timedelta(hours=_DEFAULT_STUCK_AFTER_HOURS)
    try:
        return timedelta(hours=float(raw))
    except ValueError:
        log.warning(
            "RELEASE_STUCK_AFTER_HOURS=%r is not a number; using %sh",
            raw,
            _DEFAULT_STUCK_AFTER_HOURS,
        )
        return timedelta(hours=_DEFAULT_STUCK_AFTER_HOURS)


@dataclass
class ReleaseProgressState:
    """What the release-progress poller has already said, held in process.

    `last_version` is seeded on first observation rather than starting
    empty, because the poller announces *transitions*: an empty map would
    replay every app's current RC and Production deployment into Slack on
    every bot restart. The cost of seeding is at most one missed announcement,
    when the bot restarts in the window between a deploy landing and the next
    poll -- much cheaper than a release channel that repeats itself, which is
    the failure that makes people mute it.

    `nagged_at` only stops repeat posts within one daily reminder window.
    The window itself is what limits a stuck release to one reminder a day
    across restarts (see `_stuck_nag_window_start`).
    """

    # The release version of the newest successful deployment, not its
    # GitHub Deployment id: the QA job records a fresh Deployment every time
    # an infra-only merge re-runs it, so the id changes with no new release.
    # None means "polled and confirmed no successful deployment yet" -- a real
    # baseline, distinct from a (app, environment) pair never having been
    # polled at all (absent from the dict). See _announce_deployments.
    last_version: dict[tuple[str, str], str | None] = field(default_factory=dict)
    nagged_at: dict[tuple[str, str], datetime] = field(default_factory=dict)
    # Refused issues already reported, by (app, issue number). An app absent
    # from `refusals_seeded` has not been polled yet; its first poll records
    # the refusals from before this process started without posting them.
    refusals_announced: set[tuple[str, int]] = field(default_factory=set)
    refusals_seeded: set[str] = field(default_factory=set)
    # Closed release issues Production never took, already reported; seeded
    # per app the same way as refusals.
    stranded_announced: set[tuple[str, int]] = field(default_factory=set)
    stranded_seeded: set[str] = field(default_factory=set)


def _format_age(age: timedelta) -> str:
    hours = int(age.total_seconds() // 3600)
    return f"{hours}h" if hours < 24 else f"{hours // 24}d"  # noqa: PLR2004


async def _outstanding_mentions(client, issue) -> str:
    """Render the authors with unchecked items on *issue*, or "" for none.

    The RC announcement is how an engineer learns their commit is on RC and
    needs verifying, so it names them rather than leaving every author to
    notice a channel message. An author with several items is named once, and
    one whose items are all checked is not named. A lookup failure drops the
    names, not the announcement.
    """
    if not issue or not issue.get("body"):
        return ""
    outstanding = github.unchecked_authors(issue["body"])
    if not outstanding:
        return ""
    try:
        return await slack_users.format_authors(client, outstanding)
    except Exception:
        log.exception("Failed to render the outstanding authors of %s", issue["url"])
        return ""


async def _milestone_text(app_name, cfg, environment, deployment, client) -> str:
    """Render the Slack message for a deployment that just reached success."""
    version = deployment["version"]
    issue = None
    try:
        issue = await github.release_issue_for_version(cfg.repo, version)
    except Exception:
        # The milestone still goes out without the link; "what is in this
        # release" is one click worse, not missing.
        log.exception("Failed to find the release issue for %s %s", app_name, version)
    if issue is None and environment == github.RC_ENVIRONMENT:
        # Nobody is chased for a release whose issue was not found, and the
        # version is recorded as announced, so leave a trace.
        log.warning(
            "No release issue found for %s %s; its authors were not mentioned",
            app_name,
            version,
        )
    link = f" <{issue['url']}|Release issue>" if issue else ""
    if environment == github.PRODUCTION_ENVIRONMENT:
        return f"🎉 `{app_name}` {version} is live in production.{link}"
    if issue and github.release_state(issue.get("labels") or []) == "abandoned":
        # The deploy finished after the release was abandoned (the QA job and
        # the abandon job race), so RC runs it, but nobody should verify it.
        return (
            f"🚢 `{app_name}` {version} is deployed to RC, but the release was "
            f"abandoned.{link} Nothing to verify; RC runs it until the next "
            "release."
        )
    text = (
        f"🚢 `{app_name}` {version} is deployed to RC.{link}"
        " Check off your items once you have verified them."
    )
    if mentions := await _outstanding_mentions(client, issue):
        text += f"\nStill waiting on: {mentions}"
    return text


async def _announce_deployments(app, repos, state: ReleaseProgressState) -> bool:
    """Post to Slack when an app's RC or Production deployment changes.

    Reads GitHub Deployments rather than watching the cluster: the pipeline
    already records one per environment (`_define_release_resources`), and
    they carry the release version and therefore the release issue, which a
    Kubernetes rollout event does not.

    This does not replace kubewatch-webhook-handler, and does not duplicate it
    either. kubewatch reports *rollouts* -- every workload, including infra
    changes that are not releases -- routed by the `ol.mit.edu/slack-channel`
    pod label, which most workloads do not set, so it lands in the ops
    channel. This reports *releases*, in the product channel from
    bridge.settings.apps, naming the version and linking what is in it. The
    two only collide if a team labels its workload with the same product
    channel; that is a per-workload choice, not something to arbitrate here.
    """
    ok = True
    for app_name, cfg in repos.items():
        channel = _announce_channel(cfg)
        if not channel:
            continue
        for environment in (github.RC_ENVIRONMENT, github.PRODUCTION_ENVIRONMENT):
            try:
                deployment = await github.latest_successful_deployment(
                    cfg.repo, environment
                )
            except Exception:
                ok = False
                log.exception(
                    "Failed to read %s deployments for %s", environment, app_name
                )
                continue
            key = (app_name, environment)
            # Distinguish "never polled this (app, environment)" from "polled
            # it and there was no successful deployment yet" -- both leave
            # `.get(key)` as None, but only the former should suppress the
            # announcement. Collapsing them missed a brand-new app's very
            # first deployment: it would poll None once (recording nothing),
            # then see a real id with no key present and treat that first
            # real deployment as the restart-seed case instead of a genuine
            # no-deployment -> deployed transition.
            first_observation = key not in state.last_version
            if deployment is None:
                state.last_version.setdefault(key, None)
                continue
            previous = state.last_version.get(key)
            state.last_version[key] = deployment["version"]
            if first_observation or previous == deployment["version"]:
                # First observation seeds the watcher; an unchanged version is
                # the steady state between releases, including every
                # infra-only QA re-run, which redeploys the same release under
                # a new Deployment id. A hotfix is announced: it is cut as a
                # new version.
                continue
            try:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=await _milestone_text(
                        app_name, cfg, environment, deployment, app.client
                    ),
                )
            except Exception:
                ok = False
                log.exception(
                    "Failed to announce the %s deployment of %s", environment, app_name
                )
                # Put the previous version back so the next poll retries this
                # milestone instead of silently treating it as announced.
                state.last_version[key] = previous
    return ok


async def _find_release_issue(app_name, cfg, version) -> dict[str, Any] | None:
    """Return the release issue for *version*, or None if it is missing or errors."""
    try:
        return await github.release_issue_for_version(cfg.repo, version)
    except Exception:
        log.exception("Failed to find the release issue for %s %s", app_name, version)
        return None


async def _stuck_release_text(app_name, cfg, in_flight, age: timedelta, client) -> str:
    version = in_flight["version"]
    reached = set()
    for environment in (github.RC_ENVIRONMENT, github.PRODUCTION_ENVIRONMENT):
        deployment = await github.latest_successful_deployment(cfg.repo, environment)
        if deployment is not None and deployment["version"] == version:
            reached.add(environment)
    if github.PRODUCTION_ENVIRONMENT in reached:
        # The deploy landed and `action: finish` did not. The release branch
        # outliving its production deploy is what freezes the calver counter,
        # so the next release silently reuses this version number.
        state_line = (
            "It reached production but the release never finished, so its "
            "branch is still open and the next release will collide with "
            "this version."
        )
    elif github.RC_ENVIRONMENT in reached:
        state_line = "It is deployed to RC and waiting to be promoted."
    else:
        state_line = "It has not reached RC."
    issue = await _find_release_issue(app_name, cfg, version)
    branch_link = f"<{in_flight['url']}|{in_flight['branch']}>"
    link = branch_link
    if issue:
        link = f"<{issue['url']}|Release issue>"
        # After production the leftover branch is the problem, so link it too.
        if github.PRODUCTION_ENVIRONMENT in reached:
            link += f" · {branch_link}"
    # Only RC is waiting on verification: before it there is nothing to
    # verify, and after production the checklist gates nothing.
    waiting = ""
    if reached == {github.RC_ENVIRONMENT} and (
        mentions := await _outstanding_mentions(client, issue)
    ):
        waiting = f"\nStill waiting on: {mentions}"
    return (
        f"⏳ `{app_name}` {version} was cut {_format_age(age)} ago and is not "
        f"finished. {state_line} {link}{waiting}\n"
        f"`/doof release {app_name} {_SUPERSEDE} {version}` replaces it with a "
        f"new release; `/doof abandon {app_name}` drops it."
    )


async def _nag_stuck_releases(app, repos, state: ReleaseProgressState) -> bool:
    """Report releases that were cut and never shipped, once a day."""
    now = _now()
    window_start = _stuck_nag_window_start(now)
    if window_start is None:
        return True
    ok = True
    threshold = _stuck_release_after()
    for app_name, cfg in repos.items():
        channel = _announce_channel(cfg)
        if not channel:
            continue
        try:
            in_flight = await github.in_flight_release(cfg.repo)
        except Exception:
            ok = False
            log.exception("Failed to check for a stuck release for %s", app_name)
            continue
        if not in_flight or in_flight.get("cut_at") is None:
            continue
        age = now - in_flight["cut_at"]
        if age < threshold:
            continue
        key = (app_name, in_flight["version"])
        last_nag = state.nagged_at.get(key)
        if last_nag is not None and last_nag >= window_start:
            continue
        try:
            text = await _stuck_release_text(app_name, cfg, in_flight, age, app.client)
        except Exception:
            ok = False
            log.exception(
                "Failed to describe the stuck release %s for %s",
                in_flight["version"],
                app_name,
            )
            continue
        try:
            await app.client.chat_postMessage(
                channel=await slack_channels.resolve(app.client, channel), text=text
            )
        except Exception:
            ok = False
            log.exception(
                "Failed to report the stuck release %s for %s",
                in_flight["version"],
                app_name,
            )
            continue
        state.nagged_at[key] = now
    return ok


# How far back to look for a refused release issue. A refusal is reported on
# the next poll; this bounds the query.
_REFUSAL_LOOKBACK = timedelta(days=1)
# On the first pass after the bot starts, a refusal labelled this long before
# the start is still reported. The common restart is a deploy of the bot, which
# takes minutes, and a refusal landing in it is exactly the one nobody saw.
# One reported just before a restart may be reported twice.
_REFUSAL_STARTUP_GRACE = timedelta(minutes=15)


def _infrastructure_gate_shape(app_name: str) -> str:
    """Return the regex for *app_name*'s infrastructure-only gate title.

    Kept in step with ``classify`` in classify_promotion.py, which writes the
    title, and ``is_gate_title`` in supersede_gate_issues.py, which matches it.
    """
    return rf"Release {re.escape(app_name)} infrastructure @ \S+"


def _is_infrastructure_gate(app_name: str, title: str) -> bool:
    """Return whether *title* is *app_name*'s infrastructure-only gate title."""
    return bool(re.fullmatch(_infrastructure_gate_shape(app_name), title.strip()))


def _is_gate_title(app_name: str, title: str) -> bool:
    """Return whether *title* is one of *app_name*'s release gate titles.

    Two apps can share a repository (mit-learn and mit-learn-nextjs did until
    the frontend moved to mitodl/learn-frontend), so a refused issue is
    attributed to an app by its whole title, as the pipeline's
    supersede_gate_issues.py does.
    """
    # The bare title names no version, and Production refuses it.
    shapes = (
        _infrastructure_gate_shape(app_name),
        rf"Release {re.escape(app_name)} \S+",
        rf"Release {re.escape(app_name)}",
    )
    return any(re.fullmatch(shape, title.strip()) for shape in shapes)


async def _announce_refusals(app, repos, state: ReleaseProgressState) -> bool:
    """Post to Slack when Production refuses a release issue it took.

    The Production job's assert-gate-names-deploy refuses an approval that no
    longer matches what would deploy -- usually because QA moved past the
    ol-infrastructure commit the issue approved -- and labels the issue
    `ops:refused`. Before the label, a refusal was only a red build, and the
    Slack thread said the deploy had started.

    The label is best-effort: Concourse can lose an `on_failure` hook. So its
    absence never means the deploy went ahead; that is only ever read from the
    GitHub Deployment (`_announce_deployments`). An issue also labelled
    abandoned is not reported: it was retired, so nobody is waiting on it.
    """
    ok = True
    since = _now() - _REFUSAL_LOOKBACK
    for app_name, cfg in repos.items():
        channel = _announce_channel(cfg)
        if not channel:
            continue
        try:
            refused = await github.refused_release_issues(cfg.repo, since)
        except Exception:
            ok = False
            log.exception("Failed to look for refused release issues for %s", app_name)
            continue
        seeding = app_name not in state.refusals_seeded
        for issue in refused:
            if not _is_gate_title(app_name, issue["title"]):
                continue
            key = (app_name, issue["number"])
            if key in state.refusals_announced:
                continue
            from_before_start = (
                issue["updated_at"] is None
                or issue["updated_at"] < _started_at - _REFUSAL_STARTUP_GRACE
            )
            if (seeding and from_before_start) or github.release_state(
                issue["labels"]
            ) != "refused":
                state.refusals_announced.add(key)
                continue
            version = github.extract_version(issue["body"]) or issue["title"]
            try:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=(
                        f"⛔ `{app_name}` {version} was not deployed: Production "
                        f"refused <{issue['url']}|#{issue['number']}> because it "
                        "no longer matches what would deploy, usually because QA "
                        "has moved past the ol-infrastructure commit it approved. "
                        "Approve the newest release issue instead. "
                        f"{_production_job_url(app_name, cfg)}"
                    ),
                )
            except Exception:
                ok = False
                log.exception(
                    "Failed to report the refusal of %s #%s", app_name, issue["number"]
                )
                continue
            state.refusals_announced.add(key)
        state.refusals_seeded.add(app_name)
    return ok


# A closed release issue that Production has not labelled consumed after this
# long is reported. The gate is checked every 5 minutes, and Production queues
# behind a running QA job for that app. QA usually finishes within 30 minutes,
# so a shorter wait would report deploys that are only slow; one QA run has
# taken over an hour, which would be reported early.
_STRANDED_AFTER = timedelta(minutes=45)
# Only issues closed this recently are considered, which also keeps old
# releases from before the consumed label existed out of it.
_STRANDED_LOOKBACK = timedelta(days=1)


def _gate_version(title: str) -> str | None:
    """Return the version a gate issue title names, or None for the bare title."""
    words = title.split()
    # "Release <app> <version>" or "Release <app> infrastructure @ <version>".
    return words[-1] if len(words) > 2 else None  # noqa: PLR2004


async def _deployed_since_close(cfg, repos, issue: dict[str, Any]) -> bool:
    """Return whether a Production deploy of *issue*'s version began after it closed."""
    version = _gate_version(issue["title"])
    # A repository two apps share holds both apps' Deployments under the same
    # version numbers, so there only the label is evidence.
    shares_repo = sum(c.repo == cfg.repo for c in repos.values()) > 1
    if version is None or shares_repo:
        return False
    # Matched on the version because every app records its Deployments in
    # the same Production environment, and on when the Deployment was created,
    # not finished, so a deploy already under way at the close does not count.
    return await github.deployment_created_since(
        cfg.repo, github.PRODUCTION_ENVIRONMENT, version, issue["closed_at"]
    )


def _qa_job_url(app_name: str, cfg) -> str:
    # The job whose success makes the release deployable to Production: QA for
    # a k8s app, the RC job for a tag-only one.
    return concourse.job_url(cfg.pipeline, config.job_name(app_name, cfg, "qa_job"))


def _overdue_approval(app_name: str, issue: dict[str, Any], now: datetime) -> bool:
    """Return whether *issue* approved a deploy that should have started by now.

    It must be one of *app_name*'s gate issues, closed within the lookback and
    at least _STRANDED_AFTER ago, and still unclaimed: not consumed, refused
    or abandoned.
    """
    closed_at = issue["closed_at"]
    return (
        closed_at is not None
        and now - _STRANDED_LOOKBACK <= closed_at <= now - _STRANDED_AFTER
        and _is_gate_title(app_name, issue["title"])
        and github.release_state(issue["labels"]) in {"release", "promote-ready"}
    )


def _stranded_text(app_name: str, cfg, issue: dict[str, Any], age: timedelta) -> str:
    minutes = int(age.total_seconds() // 60)
    return (
        f"⚠️ `{app_name}` <{issue['url']}|#{issue['number']}> was closed "
        f"{minutes} minutes ago, but Production has not taken it, so nothing "
        "has deployed. If the Production job has no pending build, Concourse "
        "has no QA run it can deploy (this happens after the release resource "
        "types are updated): start a new QA build (not a re-run of an old one, "
        "which reuses the old inputs), then approve the release issue it posts. "
        f"QA: {_qa_job_url(app_name, cfg)} "
        f"Production: {_production_job_url(app_name, cfg)}"
    )


async def _announce_stranded_approvals(app, repos, state: ReleaseProgressState) -> bool:
    """Post to Slack when a closed release issue has not been taken by Production.

    Closing the issue is the approval, and the Production build that takes it
    labels it `ops:consumed`. If no build does, nothing says so: the issue
    reads as approved and nothing deploys. On 2026-11-03
    https://github.com/mitodl/mitxpro/issues/4172 sat closed for 19 minutes
    because Production had no QA build it could use after the release
    resource's history was reset, then was refused once a newer QA build ran.
    A gate check that does not see the close, or a paused pipeline, looks the
    same from here, so the message points at the jobs rather than one cause.

    A refused or abandoned issue is handled elsewhere or nobody is waiting on
    it, so only issues still in the release or promote-ready state count. The
    consumed label is best-effort, so a Production Deployment of the issue's
    version started after the close also counts as taken.
    """
    ok = True
    now = _now()
    for app_name, cfg in repos.items():
        channel = _announce_channel(cfg)
        if not channel:
            continue
        try:
            closed = await github.closed_release_issues(
                cfg.repo, now - _STRANDED_LOOKBACK
            )
        except Exception:
            ok = False
            log.exception("Failed to look for closed release issues for %s", app_name)
            continue
        seeding = app_name not in state.stranded_seeded
        for issue in closed:
            key = (app_name, issue["number"])
            if key in state.stranded_announced or not _overdue_approval(
                app_name, issue, now
            ):
                continue
            closed_at = issue["closed_at"]
            due = closed_at + _STRANDED_AFTER
            if seeding and due < _started_at - _REFUSAL_STARTUP_GRACE:
                # Reportable well before this process started, so assumed
                # reported. As with refusals, one that fell due just before a
                # restart may be reported twice.
                state.stranded_announced.add(key)
                continue
            try:
                taken = await _deployed_since_close(cfg, repos, issue)
            except Exception:
                ok = False
                log.exception("Failed to read Production deployments for %s", app_name)
                continue
            if taken:
                state.stranded_announced.add(key)
                continue
            try:
                await app.client.chat_postMessage(
                    channel=await slack_channels.resolve(app.client, channel),
                    text=_stranded_text(app_name, cfg, issue, now - closed_at),
                )
            except Exception:
                ok = False
                log.exception(
                    "Failed to report the unconsumed release issue %s #%s",
                    app_name,
                    issue["number"],
                )
                continue
            state.stranded_announced.add(key)
        state.stranded_seeded.add(app_name)
    return ok


async def _poll_release_progress_loop(app, repos) -> None:
    state = ReleaseProgressState()
    while True:
        ok = True
        for step, name in (
            (_announce_deployments, "deployment milestone"),
            (_announce_refusals, "refused release"),
            (_announce_stranded_approvals, "unconsumed release issue"),
            (_nag_stuck_releases, "stuck release"),
        ):
            try:
                ok = await step(app, repos, state) and ok
            except Exception:
                # Neither step may take the other down, and an unexpected
                # exception here must not kill the task permanently and
                # silently the way an unguarded loop body would.
                log.exception("%s poll iteration failed", name)
                ok = False
        _poll_heartbeats[_RELEASE_PROGRESS_POLLER] = (datetime.now(tz=UTC), ok)
        await asyncio.sleep(_RELEASE_PROGRESS_POLL_SECONDS)


# poller name -> poll interval in seconds, for `/doof uptime`.
_POLLERS = {
    _READY_TO_PROMOTE_POLLER: _READY_TO_PROMOTE_POLL_SECONDS,
    _RELEASE_PROGRESS_POLLER: _RELEASE_PROGRESS_POLL_SECONDS,
}

# Security fix owners (security_fix_owners.py, hq#14414). Added to _POLLERS
# only when its own GitHub App is configured, so `/doof uptime` doesn't report
# a job that was never started as overdue. The poll only checks whether the
# day's pass is due; the pass itself runs once a weekday.
_SECURITY_FIX_OWNERS_POLLER = "security-fix-owners"
_SECURITY_FIX_OWNERS_POLL_SECONDS = 300


async def _run_security_fix_owners(repos: list[str], settings) -> bool:
    """Make sure every pilot repo's open fixes have owners; log what happened."""
    results = await asyncio.to_thread(security_fix_owners.run_sync, repos, settings)
    for line in security_fix_owners.summarize(results, assign=settings.assign):
        log.info("Security fix owners: %s", line)
    posted = await _post_security_follow_ups(results, settings)
    healthy = await _run_renovate_health(repos, settings)
    return (
        posted
        and healthy
        and not any(
            result.error
            or result.assign_failures
            or result.comment_failures
            or result.follow_up_error
            for result in results
        )
    )


async def _run_renovate_health(repos: list[str], settings) -> bool:
    """On the health weekday, check Renovate in every repo and post any problems.

    Returns False when a repo couldn't be checked or the post failed.
    """
    if _now().astimezone(settings.timezone).weekday() != settings.health_weekday:
        return True
    results = await asyncio.to_thread(
        renovate_health.run_sync, repos, settings.stale_days
    )
    text = renovate_health.health_text(results)
    if text is None:
        log.info("Renovate health: every repo looks healthy")
    elif not settings.health_post or _slack_app is None:
        for line in text.splitlines():
            log.info("Renovate health (not posted): %s", line)
    else:
        try:
            channel = await slack_channels.resolve(
                _slack_app.client, settings.health_channel
            )
            await _slack_app.client.chat_postMessage(channel=channel, text=text)
        except Exception:
            log.exception(
                "Failed to post Renovate health to %s", settings.health_channel
            )
            return False
    return not any(result.error for result in results)


async def _post_security_follow_ups(results, settings) -> bool:
    """Comment this pass's assigned and past-due fixes on today's standup post.

    One comment per pass, and none when there is nothing to report. A dry run
    logs the comment instead. Returns False when posting failed.
    """
    now = _now()
    # With assign off, the picks were never made, so the comment says so.
    text = security_fix_owners.discussion_text(
        results, now, assigned_for_real=settings.assign, settings=settings
    )
    if text is None:
        return True
    if not settings.post:
        for line in text.splitlines():
            log.info("Security fix standup comment (not posted): %s", line)
        return True
    day = now.astimezone(settings.timezone).date()
    try:
        url = await asyncio.to_thread(
            security_fix_owners.post_discussion_comment, text, day, settings
        )
    except Exception:
        log.exception(
            "Failed to comment security fixes on the %s standup discussion",
            settings.discussion_repo,
        )
        return False
    log.info("Security fix standup comment posted: %s", url)
    return True


async def _poll_security_fix_owners_loop(repos: list[str], settings) -> None:
    last_run: date | None = None
    # The heartbeat reports the last real pass, not the idle polls around it,
    # so a failed morning pass stays visible in `/doof uptime` all day.
    last_ok = True
    while True:
        now = _now()
        if security_fix_owners.is_due(now, last_run, settings):
            # One attempt a day: a failed repo or PR is logged, and the next
            # weekday's pass picks it up again.
            last_run = now.astimezone(settings.timezone).date()
            # Beat before the pass too, so a long pass doesn't read as overdue.
            _poll_heartbeats[_SECURITY_FIX_OWNERS_POLLER] = (_now(), last_ok)
            try:
                last_ok = await _run_security_fix_owners(repos, settings)
            except Exception:
                log.exception("Security fix owners pass failed")
                last_ok = False
        _poll_heartbeats[_SECURITY_FIX_OWNERS_POLLER] = (datetime.now(tz=UTC), last_ok)
        await asyncio.sleep(_SECURITY_FIX_OWNERS_POLL_SECONDS)


async def _report_unreachable_channels(app, repos) -> None:
    """Log configured channels the bot cannot post to, at boot.

    Every proactive message is fire-and-forget inside a poll loop, so a
    channel the bot was never invited to shows up only as a failed post
    buried in the logs hours later. Say it once, at startup, naming the
    channels.
    """
    configured = {
        channel
        for cfg in repos.values()
        if (channel := _announce_channel(cfg)) is not None
    }
    if not configured:
        return
    try:
        missing = await slack_channels.unresolvable(app.client, configured)
    except Exception:
        log.exception("Failed to check configured Slack channels at startup")
        return
    if missing:
        log.error(
            "Cannot resolve %s of %s configured Slack channel(s) to an id: %s."
            " Posts to these will fail with channel_not_found until the bot is"
            " invited to them (private channels are only visible to members)",
            len(missing),
            len(configured),
            ", ".join(missing),
        )


async def _report_unusable_user_overrides(app) -> None:
    """Log author overrides pointing at an unmentionable Slack account, at boot.

    Same reasoning as _report_unreachable_channels: the override list exists so
    that certain authors get a real ping, and a stale or mistyped id in it fails
    by producing a mention that notifies nobody -- which, read in the channel,
    is indistinguishable from the bug the list was added to fix.
    """
    try:
        unusable = await slack_users.unusable_overrides(app.client)
    except Exception:
        log.exception("Failed to check the Slack user overrides at startup")
        return
    if unusable:
        log.error(
            "%s SLACK_USER_OVERRIDES entr(ies) point at an account that cannot "
            "be mentioned, so those authors will be named without being "
            "notified: %s",
            len(unusable),
            "; ".join(unusable),
        )


def _start_security_fix_owners() -> None:
    """Start the security fix owners poller if its own GitHub App is configured."""
    if not security_fix_owners.is_configured():
        log.info(
            "Security fix owners job is off: SECURITY_FIXES_GITHUB_APP_* is not set"
        )
        return
    repos = config.load_security_fixes_repos()
    settings = security_fix_owners.load_settings()
    log.info(
        "Security fix owners job on for %s repo(s), weekdays at %s %s, "
        "committers from the last %s days (%s); standup comments in %s (%s); "
        "Renovate health in #%s (%s)",
        len(repos),
        settings.run_at.strftime("%H:%M"),
        settings.timezone.key,
        settings.committer_days,
        "assigning" if settings.assign else "dry run",
        settings.discussion_repo,
        "posting" if settings.post else "logged only",
        settings.health_channel,
        "posting" if settings.health_post else "logged only",
    )
    _POLLERS[_SECURITY_FIX_OWNERS_POLLER] = _SECURITY_FIX_OWNERS_POLL_SECONDS
    asyncio.create_task(_poll_security_fix_owners_loop(repos, settings))  # noqa: RUF006


async def main():
    app, repos = create_app()
    # Channel reachability is checked across every registered app, including
    # the legacy ones: an unresolvable channel is the kind of thing you want
    # to have found before the app is migrated, not on its first release.
    await _report_unreachable_channels(app, repos)
    await _report_unusable_user_overrides(app)
    watched = config.release_workflow_apps(repos)
    log.info(
        "Polling %s of %s registered app(s) on the release-resource workflow: %s",
        len(watched),
        len(repos),
        ", ".join(watched) or "none",
    )
    asyncio.create_task(_poll_ready_to_promote_loop(app, watched))  # noqa: RUF006
    asyncio.create_task(_poll_release_progress_loop(app, watched))  # noqa: RUF006
    _start_security_fix_owners()
    handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    await handler.start_async()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
