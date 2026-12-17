"""Tests for release_bot's Slack command handlers.

The handlers take their Slack callables (ack/respond) as arguments, so they
can be driven directly with async stubs -- no Slack app or socket needed.
"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import bot
import bot_config
import pytest
import slack_users


@pytest.fixture
def repos():
    return {
        "my-app": bot_config.AppConfig(
            pipeline="my-app-pipeline",
            repo="mitodl/my-app",
            branch="main",
            channel="C123",
            release_workflow=True,
        )
    }


@pytest.fixture
def mixed_repos(repos):
    """One migrated app alongside one still on the legacy pipeline."""
    return dict(
        repos,
        **{
            "legacy-app": bot_config.AppConfig(
                pipeline="legacy-app-pipeline",
                repo="mitodl/legacy-app",
                branch="master",
                channel="C456",
            )
        },
    )


@pytest.fixture
def slack():
    """Return (ack, respond) stubs plus a helper to read what was said."""

    class _Slack:
        def __init__(self):
            self.ack = AsyncMock()
            self.respond = AsyncMock()

        @property
        def said(self) -> str:
            return "\n".join(
                str(call.args[0]) for call in self.respond.call_args_list if call.args
            )

    return _Slack()


def _command(text: str) -> dict[str, str]:
    # `command` is the slash command Slack dispatched, as it sends it.
    return {"command": "/doof", "text": text}


def _record_trigger(calls: list[tuple[str, str, str]]):
    """Record the trigger call and return the build URL the handler reports."""

    def _trigger(pipeline, job):
        calls.append(("trigger", pipeline, job))
        return "http://build/1"

    return _trigger


@pytest.fixture(autouse=True)
def _no_running_release_build(monkeypatch):
    """Default to an idle release job; a running build changes /doof release."""
    monkeypatch.setattr(bot.concourse, "active_build_url", AsyncMock(return_value=None))
    # A job that never ran, so a failed trigger created no build.
    monkeypatch.setattr(bot.concourse, "newest_build_id", AsyncMock(return_value=0))


# The real one, before the release_build_watch fixture replaces it for every test.
_start_release_build_watch = bot._start_release_build_watch


@pytest.fixture(autouse=True)
def release_build_watch(monkeypatch):
    """Record build watches instead of polling Concourse after every trigger."""
    watch = MagicMock()
    monkeypatch.setattr(bot, "_start_release_build_watch", watch)
    return watch


@pytest.fixture(autouse=True)
def abandon_request(monkeypatch):
    """Record abandon requests instead of pushing tags to GitHub."""
    request = AsyncMock()
    monkeypatch.setattr(bot.github, "request_abandon", request)
    return request


@pytest.fixture(autouse=True)
def abandon_withdraw(monkeypatch):
    """Record withdrawn abandon requests instead of deleting tags on GitHub."""
    withdraw = AsyncMock()
    monkeypatch.setattr(bot.github, "withdraw_abandon_request", withdraw)
    return withdraw


@pytest.fixture(autouse=True)
def _no_pending_hotfix(monkeypatch):
    """Default to no pending hotfix, since one changes what /doof release does."""
    monkeypatch.setattr(
        bot.github, "pending_hotfix_requests", AsyncMock(return_value=[])
    )


@pytest.fixture(autouse=True)
def release_block_store(monkeypatch):
    """Fake the block store, on a Wednesday, so no test trips the Friday block."""
    store: dict[str, str] = {}

    async def get(_repo, app):
        return store.get(app)

    async def set_(_repo, app, message):
        store[app] = message

    async def clear(_repo, app):
        return store.pop(app, None) is not None

    monkeypatch.setattr(bot.github, "get_release_block", get)
    monkeypatch.setattr(bot.github, "set_release_block", set_)
    monkeypatch.setattr(bot.github, "clear_release_block", clear)
    monkeypatch.setattr(bot.blocks, "today", lambda: date(2026, 12, 9))
    return store


# ---------------------------------------------------------------------------
# /doof release
# ---------------------------------------------------------------------------


async def test_release_checks_the_resource_before_triggering(repos, slack, monkeypatch):
    """The check must happen first, or the build binds a stale version.

    The release resource is `check_every: never` with no webhook, so Concourse
    only checks it when asked. Triggering the job without checking made the
    new release reuse the *previous* release's version number and commit list
    -- the "why is it still 2026.8.3.1" symptom.
    """
    calls = []
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(
        bot.concourse,
        "check_resource",
        AsyncMock(side_effect=lambda p, r: calls.append(("check", p, r))),
    )
    monkeypatch.setattr(
        bot.concourse,
        "trigger_job",
        AsyncMock(side_effect=_record_trigger(calls)),
    )

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert calls == [
        ("check", "my-app-pipeline", "my-app-release"),
        ("trigger", "my-app-pipeline", "build-my-app-release-image"),
    ]
    assert "Release triggered" in slack.said


async def test_release_refuses_to_trigger_when_the_check_fails(
    repos, slack, monkeypatch
):
    """A failed check means a stale version -- better to stop than release it."""
    trigger = AsyncMock()
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(
        bot.concourse, "check_resource", AsyncMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    trigger.assert_not_called()
    assert "Refusing to trigger" in slack.said


_IN_FLIGHT = {
    "version": "2026.8.3.1",
    "branch": "releases/2026.8.3.1",
    "url": "https://github.com/mitodl/my-app/tree/releases/2026.8.3.1",
}


def _stale_in_flight() -> dict[str, Any]:
    return dict(_IN_FLIGHT, cut_at=datetime.now(tz=UTC) - timedelta(days=9))


async def test_release_asks_before_superseding_an_in_flight_release(
    repos, slack, monkeypatch
):
    """Superseding deletes a branch and tag. Doof refused; typing it twice by
    reflex must not discard the first cut.
    """
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_stale_in_flight())
    )
    check = AsyncMock()
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "check_resource", check)
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    check.assert_not_called()
    trigger.assert_not_called()
    said = slack.said
    assert "2026.8.3.1" in said
    assert "cut 9d ago" in said
    assert "/doof release my-app supersede 2026.8.3.1" in said
    # Not release state, so it is for whoever typed the command.
    assert slack.respond.call_args.kwargs["response_type"] == "ephemeral"
    # A refused command must not claim ownership of the next ready message.
    assert "my-app" not in bot._release_requesters


async def test_release_supersede_confirms_and_warns_what_was_discarded(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_stale_in_flight())
    )
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(
        repos, slack.ack, slack.respond, _command("my-app supersede 2026.8.3.1"), {}
    )

    trigger.assert_awaited_once()
    said = slack.said
    assert "Release triggered" in said
    assert "Superseding in-flight release" in said
    assert "2026.8.3.1" in said


async def test_release_supersede_with_nothing_in_flight_just_releases(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(
        repos, slack.ack, slack.respond, _command("my-app supersede 2026.8.3.1"), {}
    )

    trigger.assert_awaited_once()
    assert "Superseding" not in slack.said


async def test_release_refuses_when_the_in_flight_lookup_fails(
    repos, slack, monkeypatch
):
    """Without the lookup the bot cannot tell whether it would discard a release."""
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(side_effect=RuntimeError("github down")),
    )
    check = AsyncMock()
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "check_resource", check)
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    check.assert_not_called()
    trigger.assert_not_called()
    assert "Refusing to trigger" in slack.said


async def test_release_supersede_must_name_what_is_in_flight_now(
    repos, slack, monkeypatch
):
    """A confirmation for the release the person saw must not discard another."""
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_stale_in_flight())
    )
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(
        repos, slack.ack, slack.respond, _command("my-app supersede 2026.7.1.1"), {}
    )

    trigger.assert_not_called()
    said = slack.said
    assert "You confirmed `2026.7.1.1`" in said
    assert "/doof release my-app supersede 2026.8.3.1" in said


async def test_release_supersede_is_case_insensitive(repos, slack, monkeypatch):
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_stale_in_flight())
    )
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(
        repos, slack.ack, slack.respond, _command("my-app Supersede 2026.8.3.1"), {}
    )

    trigger.assert_awaited_once()


@pytest.mark.parametrize(
    "text", ["my-app supersede", "my-app supercede 2026.8.3.1", "my-app supersede a b"]
)
async def test_release_rejects_an_unrecognised_option(repos, slack, monkeypatch, text):
    """A bare or mistyped `supersede` must not be read as a plain release."""
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command(text), {})

    trigger.assert_not_called()
    said = slack.said
    assert "Unrecognised option" in said
    assert "supersede <version>" in said


async def test_release_refuses_while_a_release_build_is_running(
    repos, slack, monkeypatch
):
    """The release branch does not exist until the build reaches `create`.

    A second /doof release typed straight after the first finds nothing in
    flight, and would supersede the first one's freshly cut release.
    """
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    running = AsyncMock(return_value="http://ci/builds/7")
    monkeypatch.setattr(bot.concourse, "active_build_url", running)
    check = AsyncMock()
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "check_resource", check)
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    running.assert_awaited_once_with("my-app-pipeline", "build-my-app-release-image")
    check.assert_not_called()
    trigger.assert_not_called()
    assert "http://ci/builds/7" in slack.said
    assert slack.respond.call_args.kwargs["response_type"] == "ephemeral"


async def test_release_refuses_when_the_running_build_lookup_fails(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(side_effect=RuntimeError("boom"))
    )
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    trigger.assert_not_called()
    assert "Refusing to trigger" in slack.said


async def test_release_supersede_waits_for_a_running_release_build(
    repos, slack, monkeypatch
):
    """A confirmation does not skip the running-build check.

    Two `supersede 2026.8.3.1` commands sent before the first replacement build
    reaches `create`: GitHub still shows 2026.8.3.1 in flight, so both
    confirmations match. The first one's build is pending in Concourse by the
    time the second command gets the app lock, and it must refuse, or its
    create would supersede the first build's new release without asking.
    """
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_stale_in_flight())
    )
    builds: list[str] = []
    running = AsyncMock(side_effect=lambda *_a: builds[-1] if builds else None)
    monkeypatch.setattr(bot.concourse, "active_build_url", running)
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())

    async def _trigger(*_a):
        builds.append("http://ci/builds/7")
        return builds[-1]

    trigger = AsyncMock(side_effect=_trigger)
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)
    confirm = _command("my-app supersede 2026.8.3.1")

    await bot._cmd_release(repos, slack.ack, slack.respond, confirm, {})
    await bot._cmd_release(repos, slack.ack, slack.respond, confirm, {})

    trigger.assert_awaited_once()
    assert running.await_count == 2
    refusal = slack.respond.call_args
    assert "already running: http://ci/builds/7" in refusal.args[0]
    assert refusal.kwargs["response_type"] == "ephemeral"


async def test_release_rejects_an_unknown_app(repos, slack, monkeypatch):
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)
    await bot._cmd_release(repos, slack.ack, slack.respond, _command("nope"), {})
    trigger.assert_not_called()
    assert "Unknown app" in slack.said


# ---------------------------------------------------------------------------
# /doof preview
# ---------------------------------------------------------------------------


async def test_preview_reports_the_next_version_and_its_commits(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "release_preview",
        AsyncMock(
            return_value={
                "version": "2026.8.12.1",
                "since": "2026.8.3.1",
                "commits": [
                    {
                        "sha": "abc12345678",  # pragma: allowlist secret
                        "message": "fix: a bug\n\nbody",
                        "author": "dev",
                    }
                ],
                "omitted": 0,
                "in_flight": None,
            }
        ),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "2026.8.12.1" in said
    assert "1 commit(s) since 2026.8.3.1" in said
    assert "fix: a bug" in said
    # Only the subject, not the body.
    assert "body" not in said.replace("fix: a bug", "")


async def test_preview_triggers_nothing(repos, slack, monkeypatch):
    """The whole point of preview: it must have no side effects."""
    check = AsyncMock()
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "check_resource", check)
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)
    monkeypatch.setattr(
        bot.github,
        "release_preview",
        AsyncMock(
            return_value={
                "version": "2026.8.12.1",
                "since": "2026.8.3.1",
                "commits": [],
                "omitted": 0,
                "in_flight": None,
            }
        ),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    check.assert_not_called()
    trigger.assert_not_called()
    assert "Nothing to release" in slack.said
    assert "nothing was triggered" in slack.said


async def test_preview_flags_an_in_flight_release(repos, slack, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "release_preview",
        AsyncMock(
            return_value={
                "version": "2026.8.12.1",
                "since": "2026.8.3.1",
                "commits": [],
                "omitted": 0,
                "in_flight": {
                    "version": "2026.8.3.1",
                    "branch": "releases/2026.8.3.1",
                    "url": "https://github.com/mitodl/my-app/tree/releases/2026.8.3.1",
                    "cut_at": None,
                },
            }
        ),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})
    assert "In flight" in slack.said
    assert "supersedes it" in slack.said


async def test_preview_reports_a_pending_hotfix_instead_of_the_normal_next_version(
    repos, slack, monkeypatch
):
    """A pending hotfix is what the resource would actually offer next.

    Without this, preview reports the calver-next version and every commit
    on the default branch -- contradicting what `/doof release` would cut
    (and refuse to), since the release resource offers the hotfix instead.
    """
    release_preview = AsyncMock()
    monkeypatch.setattr(bot.github, "release_preview", release_preview)
    monkeypatch.setattr(
        bot.github, "pending_hotfix_requests", AsyncMock(return_value=[_SHA])
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    release_preview.assert_not_awaited()
    said = slack.said
    assert "a hotfix of `aaaaaaa` is pending" in said
    assert "not a normal release" in said
    assert "/doof hotfix my-app aaaaaaa" in said


async def test_preview_fails_closed_when_the_pending_hotfix_check_errors(
    repos, slack, monkeypatch
):
    release_preview = AsyncMock()
    monkeypatch.setattr(bot.github, "release_preview", release_preview)
    monkeypatch.setattr(
        bot.github,
        "pending_hotfix_requests",
        AsyncMock(side_effect=RuntimeError("github down")),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    release_preview.assert_not_awaited()
    assert "Could not check" in slack.said


# ---------------------------------------------------------------------------
# /doof release-status
# ---------------------------------------------------------------------------


async def test_release_status_surfaces_a_stuck_release(repos, slack, monkeypatch):
    """A releases/ branch outliving production is the failure to surface."""
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    # Promotion closed the issue, so it is only found by version.
    monkeypatch.setattr(
        bot.github,
        "release_issue_for_version",
        AsyncMock(return_value={"url": "https://github.com/mitodl/my-app/issues/9"}),
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(
            return_value={
                "version": "2026.8.3.1",
                "branch": "releases/2026.8.3.1",
                "url": "https://github.com/mitodl/my-app/tree/releases/2026.8.3.1",
                "cut_at": datetime.now(tz=UTC) - timedelta(days=9),
            }
        ),
    )

    await bot._cmd_release_status(repos, slack.ack, slack.respond, _command(""), {})

    said = slack.said
    assert "in flight" in said
    assert "2026.8.3.1" in said
    assert "<https://github.com/mitodl/my-app/issues/9|Release issue>" in said


async def test_release_status_reports_checklist_progress(repos, slack, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app 2026.8.12.1",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": "- [x] **A** (#1) by a@x\n- [ ] **B** (#2) by b@x\n",
                    "labels": ["release"],
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_release_status(repos, slack.ack, slack.respond, _command(""), {})
    assert "1/2 checked" in slack.said
    assert (
        "<https://github.com/mitodl/my-app/issues/1|Release my-app 2026.8.12.1>"
        in slack.said
    )


_INFRA_GATE = {
    "number": 7,
    "title": "Release my-app infrastructure @ 2026.11.16.1",
    "url": "https://github.com/mitodl/my-app/issues/7",
    "body": "## Infrastructure changes (Production preview)\n",
    "labels": ["ops:release"],
}


def _cut_today(version: str) -> dict[str, Any]:
    return _in_flight(version, timedelta(0))


async def test_release_status_explains_a_cut_release_waiting_for_its_issue(
    repos, slack, monkeypatch
):
    """Between the cut and QA opening its issue, the old gate is still open.

    Shown side by side as two unrelated versions, that read as a mismatch
    (2026.11.16.1's infrastructure gate next to 2026.11.18.2 in flight).
    """
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_INFRA_GATE])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    monkeypatch.setattr(
        bot.github, "release_issue_for_version", AsyncMock(return_value=None)
    )

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    said = slack.said
    assert "2026.11.18.2>" in said
    assert said.endswith(
        "no release issue found for it (QA opens one after deploying a release)"
        " · open: <https://github.com/mitodl/my-app/issues/7|"
        "Release my-app infrastructure @ 2026.11.16.1>"
    )
    assert "🟡" not in said
    assert "checked" not in said


async def test_release_status_keeps_the_superseded_issue_s_progress_and_state(
    repos, slack, monkeypatch
):
    old = {
        "number": 6,
        "title": "Release my-app 2026.11.16.1",
        "url": "https://github.com/mitodl/my-app/issues/6",
        "body": (
            "## Release 2026.11.16.1\n- [x] **A** (#1) by a@x\n"
            "- [ ] **B** (#2) by b@x\n"
        ),
        "labels": ["ops:release", "ops:consumed", "ops:refused"],
    }
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[old])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    monkeypatch.setattr(
        bot.github, "release_issue_for_version", AsyncMock(return_value=None)
    )

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert slack.said.endswith(
        "open: <https://github.com/mitodl/my-app/issues/6|"
        "Release my-app 2026.11.16.1> (1/2 checked) · ⛔ refused by Production"
    )


async def test_release_status_links_the_in_flight_release_s_closed_issue(
    repos, slack, monkeypatch
):
    """A promoted release that never finished still has an issue to link."""
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_INFRA_GATE])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    monkeypatch.setattr(
        bot.github,
        "release_issue_for_version",
        AsyncMock(
            return_value={
                "url": "https://github.com/mitodl/my-app/issues/9",
                "labels": ["ops:release", "ops:consumed"],
            }
        ),
    )

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    said = slack.said
    assert "🟡 <https://github.com/mitodl/my-app/issues/7|" in said
    # Named and bracketed, so its state cannot read as the open issue's.
    assert said.endswith(
        "<https://github.com/mitodl/my-app/issues/9|its release issue>"
        " (taken by Production)"
    )
    assert "no release issue found" not in said


async def test_release_status_does_not_take_a_same_version_infra_gate_for_the_release(
    repos, slack, monkeypatch
):
    """A release stuck after Production, re-gated by an infrastructure merge.

    The infra gate's title names the in-flight version, but it is not the
    release's own issue, so that issue is still looked up and linked.
    """
    gate = {**_INFRA_GATE, "title": "Release my-app infrastructure @ 2026.11.18.2"}
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[gate])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    lookup = AsyncMock(
        return_value={
            "url": "https://github.com/mitodl/my-app/issues/9",
            "labels": ["ops:release", "ops:consumed"],
        }
    )
    monkeypatch.setattr(bot.github, "release_issue_for_version", lookup)

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    lookup.assert_awaited_once()
    assert slack.said.endswith(
        "<https://github.com/mitodl/my-app/issues/9|its release issue>"
        " (taken by Production)"
    )


@pytest.mark.parametrize("issues", [[], [_INFRA_GATE]])
async def test_release_status_flags_a_failed_in_flight_check(
    repos, slack, monkeypatch, issues
):
    """A failed branch lookup must not read as nothing in flight."""
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=issues)
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(side_effect=RuntimeError("GitHub is down")),
    )

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert slack.said.endswith(" · ⚠️ could not check for an in-flight release")


async def test_release_status_falls_back_when_the_issue_lookup_fails(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_INFRA_GATE])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    monkeypatch.setattr(
        bot.github,
        "release_issue_for_version",
        AsyncMock(side_effect=RuntimeError("GitHub is down")),
    )

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    said = slack.said
    assert "🟡 <https://github.com/mitodl/my-app/issues/7|" in said
    assert "no release issue found" not in said
    assert "🚧 in flight: " in said


@pytest.mark.parametrize(
    "title",
    ["Release my-app 2026.11.18.2", "Release my-app"],
)
async def test_release_status_does_not_look_up_the_issue_it_already_shows(
    repos, slack, monkeypatch, title
):
    issue = {
        "number": 8,
        "title": title,
        "url": "https://github.com/mitodl/my-app/issues/8",
        "body": "## Release 2026.11.18.2\n- [ ] **A** (#1) by a@x\n",
        "labels": ["ops:release"],
    }
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[issue])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_cut_today("2026.11.18.2")),
    )
    lookup = AsyncMock()
    monkeypatch.setattr(bot.github, "release_issue_for_version", lookup)

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    lookup.assert_not_awaited()
    assert "(0/1 checked) · 🚧 in flight: " in slack.said


# ---------------------------------------------------------------------------
# /doof wait-for-checkboxes
# ---------------------------------------------------------------------------


_NOT_FOUND = "users_not_found"


def _slack_client(users=None):
    """Return a Slack client resolving *users* by email and nothing else."""

    class _Error(Exception):
        def __init__(self, code):
            super().__init__(code)
            self.response = {"error": code}

    resolved = users or {}

    async def _lookup(email):
        if email not in resolved:
            raise _Error(_NOT_FOUND)
        return {"user": {"id": resolved[email]}}

    client = MagicMock()
    client.users_lookupByEmail = _lookup
    client.chat_postMessage = AsyncMock()
    return client


@pytest.fixture(autouse=True)
def _clear_watchers(monkeypatch):
    """Reset the module-global watcher state so it cannot leak between tests.

    `_slack_app` is set here because create_app() always populates it before
    the socket handler starts accepting commands, so a handler observing it
    unset is unreachable in the running bot. Its client resolves the fixture
    authors to Slack ids so mention rendering is exercised rather than stubbed.
    """
    app = MagicMock()
    app.client = _slack_client(
        {
            "alice@example.com": "UALICE",
            "bob@example.com": "UBOB",
            "carol@example.com": "UCAROL",
        }
    )
    monkeypatch.setattr(bot, "_slack_app", app)
    bot._checkbox_watchers.clear()
    bot._release_requesters.clear()
    bot._app_locks.clear()
    slack_users._cache.clear()
    slack_users._lookups_disabled = False
    yield
    bot._checkbox_watchers.clear()
    bot._release_requesters.clear()
    bot._app_locks.clear()
    slack_users._cache.clear()
    slack_users._lookups_disabled = False


async def test_wait_for_checkboxes_names_who_is_outstanding(repos, slack, monkeypatch):
    """Naming the people is the point -- an unchecked count chases nobody."""
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": (
                        "- [x] **A** (#1) by alice@example.com\n"
                        "- [ ] **B** (#2) by bob@example.com\n"
                        "- [ ] **C** (#3) by carol@example.com\n"
                    ),
                    "labels": ["release"],
                }
            ]
        ),
    )
    started: list[object] = []

    def _capture(coro):
        started.append(coro)
        coro.close()

    monkeypatch.setattr(bot.asyncio, "create_task", _capture)

    await bot._cmd_wait_for_checkboxes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    said = slack.said
    assert "1/3 checked" in said
    # Mentions, not the raw commit emails: only `<@U…>` notifies anyone.
    assert "<@UBOB>, <@UCAROL>" in said
    assert "bob@example.com" not in said
    assert "<@UALICE>" not in said
    assert len(started) == 1


async def test_wait_for_checkboxes_short_circuits_when_already_complete(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": "- [x] **A** (#1) by alice@example.com\n",
                    "labels": ["release"],
                }
            ]
        ),
    )
    started: list[object] = []
    monkeypatch.setattr(bot.asyncio, "create_task", started.append)

    await bot._cmd_wait_for_checkboxes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert "already checked off" in slack.said
    assert not started


async def test_wait_for_checkboxes_does_not_start_a_second_watcher(
    repos, slack, monkeypatch
):
    """A duplicate watcher would post every progress message twice."""
    bot._checkbox_watchers.add("my-app")
    started: list[object] = []
    monkeypatch.setattr(bot.asyncio, "create_task", started.append)
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock())

    await bot._cmd_wait_for_checkboxes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert "Already watching" in slack.said
    assert not started


async def test_wait_for_checkboxes_releases_its_slot_when_nothing_starts(
    repos, slack, monkeypatch
):
    """A preflight reservation must not leak when no watcher is started.

    The slot is claimed before the GitHub lookup so two concurrent invocations
    cannot both pass; every path that then declines to start a watcher has to
    give it back, or the app is locked out until the process restarts.
    """
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    started: list[object] = []
    monkeypatch.setattr(bot.asyncio, "create_task", started.append)

    await bot._cmd_wait_for_checkboxes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert not started
    assert "my-app" not in bot._checkbox_watchers, (
        "The reservation must be released when no watcher was started"
    )


async def test_wait_for_checkboxes_claims_its_slot_before_awaiting(
    repos, slack, monkeypatch
):
    """The slot must be taken before the first await, or the guard is a TOCTOU.

    Two concurrent Slack invocations would otherwise both pass preflight,
    interleave at open_release_issues, and each start a watcher -- posting
    every progress message twice.
    """
    claimed_during_lookup = []

    async def _issues(_repo):
        claimed_during_lookup.append("my-app" in bot._checkbox_watchers)
        return []

    monkeypatch.setattr(bot.github, "open_release_issues", _issues)
    monkeypatch.setattr(bot.asyncio, "create_task", lambda _coro: None)

    await bot._cmd_wait_for_checkboxes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert claimed_during_lookup == [True]


async def test_watch_checkboxes_leaves_the_ready_message_to_the_poller(
    repos, monkeypatch
):
    """The watcher must not post its own ready notification.

    `_notify_ready_to_promote` already posts one *with the promote button*,
    deduped by label. A second announcement here would put two ready messages
    in the channel, one of them without the button.
    """
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": "- [x] **A** (#1) by alice@example.com\n",
                    "labels": ["release"],
                }
            ]
        ),
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._watch_checkboxes(app, "my-app", repos["my-app"], "C123")

    app.client.chat_postMessage.assert_not_called()
    assert "my-app" not in bot._checkbox_watchers


async def test_watch_checkboxes_sleeps_before_retrying_a_failed_refresh(
    repos, monkeypatch
):
    """Every loop path must pace itself against the GitHub API."""
    issue = {
        "number": 1,
        "title": "Release my-app",
        "url": "https://github.com/mitodl/my-app/issues/1",
        "body": "- [ ] **A** (#1) by alice@example.com\n",
        "labels": ["release"],
    }
    done = {"body": "- [x] **A** (#1) by alice@example.com\n"}
    calls = {"n": 0}

    async def _issues(_repo):
        calls["n"] += 1
        if calls["n"] == 2:  # the refresh
            msg = "GitHub is down"
            raise RuntimeError(msg)
        if calls["n"] >= 3:
            return [{**issue, **done}]
        return [issue]

    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot.github, "open_release_issues", _issues)
    monkeypatch.setattr(bot.asyncio, "sleep", _sleep)
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._watch_checkboxes(app, "my-app", repos["my-app"], "C123")

    # One sleep for the normal cadence, one after the failed refresh.
    assert sleeps == [bot._CHECKBOX_POLL_SECONDS, bot._CHECKBOX_POLL_SECONDS]


async def test_watch_checkboxes_thanks_people_by_mention(repos, monkeypatch):
    """The thank-you is also the signal that a box was seen; it must notify."""
    issue = {
        "number": 1,
        "title": "Release my-app",
        "url": "https://github.com/mitodl/my-app/issues/1",
        "body": (
            "- [ ] **A** (#1) by alice@example.com\n"
            "- [ ] **B** (#2) by bob@example.com\n"
        ),
        "labels": ["release"],
    }
    alice_done = (
        "- [x] **A** (#1) by alice@example.com\n- [ ] **B** (#2) by bob@example.com\n"
    )
    refreshed = {**issue, "body": alice_done}
    done = {**issue, "body": alice_done.replace("- [ ]", "- [x]")}
    bodies = [issue, refreshed, done]

    async def _issues(_repo):
        return [bodies.pop(0)] if bodies else [done]

    monkeypatch.setattr(bot.github, "open_release_issues", _issues)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())
    app = MagicMock()
    app.client = _slack_client({"alice@example.com": "UALICE"})

    await bot._watch_checkboxes(app, "my-app", repos["my-app"], "C123")

    posted = app.client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "<@UALICE>" in posted
    assert "alice@example.com" not in posted


# ---------------------------------------------------------------------------
# ready-to-promote notification
# ---------------------------------------------------------------------------


async def test_release_records_who_asked_for_it(repos, slack, monkeypatch):
    """The requester is who the ready-to-promote message has to ping."""
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(return_value="http://build/1")
    )

    await bot._cmd_release(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "UDANA"}
    )

    assert bot._release_requesters["my-app"] == "UDANA"


async def test_ready_to_promote_pings_the_release_requester(repos, monkeypatch):
    """Posting "ready to promote" addressed to nobody chases nobody.

    Doof pinged the release manager here; the closest thing this bot knows is
    whoever ran `/doof release`.
    """
    bot._release_requesters["my-app"] = "UDANA"
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": (
                        "## Release 2026.9.1.1\n\n- [x] **A** (#1) by alice@example.com"
                    ),
                    "labels": ["release"],
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "add_issue_label", AsyncMock())
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    blocks = app.client.chat_postMessage.call_args.kwargs["blocks"]
    assert "<@UDANA>" in blocks[0]["text"]["text"]


async def test_ready_to_promote_omits_the_ping_when_nobody_is_recorded(
    repos, monkeypatch
):
    """A bot restart loses the requester; the notification still has to go out."""
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": (
                        "## Release 2026.9.1.1\n\n- [x] **A** (#1) by alice@example.com"
                    ),
                    "labels": ["release"],
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "add_issue_label", AsyncMock())
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    blocks = app.client.chat_postMessage.call_args.kwargs["blocks"]
    assert "cc" not in blocks[0]["text"]["text"]
    assert blocks[1]["elements"][0]["value"] == "my-app:2026.9.1.1"


async def test_promote_clears_the_recorded_requester(repos, slack, monkeypatch):
    """A stale requester would ping the wrong person on the next release."""
    bot._release_requesters["my-app"] = "UDANA"
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": "## Release 2026.9.1.1\n",
                    "labels": ["release"],
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "close_release_issue", AsyncMock())
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "UOTHER"}
    )

    assert "my-app" not in bot._release_requesters


def _ready_issue():
    return {
        "number": 1,
        "title": "Release my-app",
        "url": "https://github.com/mitodl/my-app/issues/1",
        "body": "## Release 2026.9.1.1\n\n- [x] **A** (#1) by alice@example.com",
        "labels": ["release"],
    }


async def test_ready_to_promote_stops_pinging_after_the_first_post(repos, monkeypatch):
    """A failed label write leaves the issue eligible on every 120s poll.

    The duplicate message is a known nuisance; repeating the @-mention with it
    would turn that into a notification every two minutes for the same person.
    """
    bot._release_requesters["my-app"] = "UDANA"
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_ready_issue()])
    )
    monkeypatch.setattr(
        bot.github,
        "add_issue_label",
        AsyncMock(side_effect=RuntimeError("GitHub is down")),
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)
    await bot._notify_ready_to_promote(app, repos)

    first, second = app.client.chat_postMessage.call_args_list
    assert "<@UDANA>" in first.kwargs["blocks"][0]["text"]["text"]
    assert "<@UDANA>" not in second.kwargs["blocks"][0]["text"]["text"]


async def test_a_failed_post_keeps_the_requester_for_the_next_poll(repos, monkeypatch):
    """Dropping the requester on a failed post would lose the ping entirely."""
    bot._release_requesters["my-app"] = "UDANA"
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_ready_issue()])
    )
    monkeypatch.setattr(bot.github, "add_issue_label", AsyncMock())
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock(side_effect=RuntimeError("Slack is down"))

    await bot._notify_ready_to_promote(app, repos)

    assert bot._release_requesters["my-app"] == "UDANA"


@pytest.mark.parametrize("label", ["ops:promote-ready", "promote-ready"])
async def test_ready_to_promote_skips_either_ready_label_name(
    repos, monkeypatch, label
):
    """Renaming `promote-ready` in a repo must not re-announce every release."""
    issue = _ready_issue()
    issue["labels"] = ["release", label]
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[issue])
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    app.client.chat_postMessage.assert_not_awaited()


async def test_ready_to_promote_skips_a_checked_infrastructure_only_issue(
    repos, monkeypatch, caplog
):
    """Its checklist is its ol-infrastructure PRs; it has no version to promote."""
    issue = {
        "number": 2,
        "title": "Release my-app infrastructure @ 2026.9.1.1",
        "url": "https://github.com/mitodl/my-app/issues/2",
        "body": (
            "## Infrastructure changes (Production preview)\n\n"
            "- [x] **Infra** ([ol-infrastructure#7]"
            "(https://github.com/mitodl/ol-infrastructure/pull/7)) by carol@example.com"
        ),
        "labels": ["ops:release"],
    }
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[issue])
    )
    add = AsyncMock()
    monkeypatch.setattr(bot.github, "add_issue_label", add)
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    assert await bot._notify_ready_to_promote(app, repos) is True

    app.client.chat_postMessage.assert_not_awaited()
    add.assert_not_awaited()
    assert "no version header" not in caplog.text


async def test_ready_to_promote_writes_the_ops_label(repos, monkeypatch):
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_ready_issue()])
    )
    add = AsyncMock()
    monkeypatch.setattr(bot.github, "add_issue_label", add)
    monkeypatch.setattr(
        bot.slack_channels, "resolve", AsyncMock(side_effect=lambda _c, ch: ch)
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    add.assert_awaited_once_with("mitodl/my-app", 1, "ops:promote-ready")


# ---------------------------------------------------------------------------
# Deploy milestone announcements
# ---------------------------------------------------------------------------


def _deployment(deployment_id: int, version: str, environment: str) -> dict[str, Any]:
    return {
        "id": deployment_id,
        "version": version,
        "sha": "abc123",
        "environment": environment,
        "deployed_at": datetime.now(tz=UTC),
        "url": "",
    }


@pytest.fixture
def slack_app():
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()
    return app


@pytest.fixture
def _no_release_issue(monkeypatch):
    monkeypatch.setattr(
        bot.github, "release_issue_for_version", AsyncMock(return_value=None)
    )


def _deployments_by_environment(mapping: dict[str, dict[str, Any] | None]):
    async def _lookup(_repo, environment):
        return mapping.get(environment)

    return _lookup


@pytest.mark.usefixtures("_no_release_issue")
async def test_first_poll_seeds_instead_of_announcing(repos, slack_app, monkeypatch):
    """A restart must not replay whatever is already deployed into the channel.

    The watcher reports transitions, so its first observation of an app is a
    baseline, not news -- otherwise every bot deploy would re-announce every
    app's current RC and production release.
    """
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {
                bot.github.RC_ENVIRONMENT: _deployment(1, "2026.9.2.1", "RC"),
                bot.github.PRODUCTION_ENVIRONMENT: _deployment(
                    2, "2026.9.1.1", "Production"
                ),
            }
        ),
    )
    state = bot.ReleaseProgressState()

    await bot._announce_deployments(slack_app, repos, state)

    slack_app.client.chat_postMessage.assert_not_called()
    assert state.last_version[("my-app", "RC")] == "2026.9.2.1"
    assert state.last_version[("my-app", "Production")] == "2026.9.1.1"


async def test_new_rc_deployment_announces_version_and_release_issue(
    repos, slack_app, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {bot.github.RC_ENVIRONMENT: _deployment(7, "2026.9.2.1", "RC")}
        ),
    )
    monkeypatch.setattr(
        bot.github,
        "release_issue_for_version",
        AsyncMock(
            return_value={
                "number": 12,
                "url": "https://github.com/mitodl/my-app/issues/12",
                "title": "Release my-app 2026.9.2.1",
            }
        ),
    )
    state = bot.ReleaseProgressState(last_version={("my-app", "RC"): "2026.9.1.1"})

    await bot._announce_deployments(slack_app, repos, state)

    text = slack_app.client.chat_postMessage.call_args.kwargs["text"]
    assert "2026.9.2.1" in text
    assert "RC" in text
    # The link is the whole point: it is what makes "what is in this release"
    # one click away, which is what the kubewatch notifications lack.
    assert "https://github.com/mitodl/my-app/issues/12" in text


_RC_ISSUE_URL = "https://github.com/mitodl/my-app/issues/12"
_MIXED_CHECKLIST = (
    "## Release 2026.9.2.1\n\n"
    "- [ ] **A** (#1) by alice@example.com\n"
    "- [ ] **B** (#2) by alice@example.com\n"
    "- [ ] **C** (#3) by bob@example.com\n"
    "- [x] **D** (#4) by carol@example.com\n"
)


async def _announce_rc(repos, slack_app, monkeypatch, issue, environment="RC"):
    """Announce a new *environment* deployment of 2026.9.2.1; return the text."""
    slack_app.client = _slack_client(
        {"alice@example.com": "UALICE", "bob@example.com": "UBOB"}
    )
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {environment: _deployment(7, "2026.9.2.1", environment)}
        ),
    )
    monkeypatch.setattr(
        bot.github, "release_issue_for_version", AsyncMock(return_value=issue)
    )
    state = bot.ReleaseProgressState(last_version={("my-app", environment): "old"})
    await bot._announce_deployments(slack_app, repos, state)
    return slack_app.client.chat_postMessage.call_args.kwargs["text"]


def _issue(body):
    return {"number": 12, "url": _RC_ISSUE_URL, "title": "Release", "body": body}


async def test_rc_announcement_mentions_each_author_with_unchecked_items_once(
    repos, slack_app, monkeypatch
):
    text = await _announce_rc(repos, slack_app, monkeypatch, _issue(_MIXED_CHECKLIST))

    assert "Still waiting on: <@UALICE>, <@UBOB>" in text
    assert text.count("<@UALICE>") == 1
    assert "alice@example.com" not in text
    # carol checked her only item, so she is not chased.
    assert "carol" not in text


async def test_rc_announcement_cannot_be_made_to_ping_the_channel(
    repos, slack_app, monkeypatch
):
    """A backtick must not close the code span and expose a <!channel> token."""
    body = "- [ ] **A** (#1) by x`<!channel>`@example.com\n"

    text = await _announce_rc(repos, slack_app, monkeypatch, _issue(body))

    assert "<!channel>" not in text
    assert "Still waiting on: `x!channel`" in text


async def test_rc_announcement_falls_back_to_a_name_without_a_slack_match(
    repos, slack_app, monkeypatch
):
    body = "- [ ] **A** (#1) by stranger@example.com\n"

    text = await _announce_rc(repos, slack_app, monkeypatch, _issue(body))

    assert "Still waiting on: `stranger`" in text
    assert "stranger@example.com" not in text


@pytest.mark.parametrize(
    "body",
    [
        "- [x] **A** (#1) by alice@example.com\n",
        "## Release 2026.9.2.1\n\nNo checklist items.",
        "",
    ],
    ids=["all checked", "no items", "empty body"],
)
async def test_rc_announcement_names_nobody_when_nothing_is_outstanding(
    repos, slack_app, monkeypatch, body
):
    text = await _announce_rc(repos, slack_app, monkeypatch, _issue(body))

    assert "Still waiting on" not in text
    assert _RC_ISSUE_URL in text


async def test_rc_announcement_still_goes_out_without_a_release_issue(
    repos, slack_app, monkeypatch
):
    """The issue can be missing, e.g. when a lookup found nothing."""
    text = await _announce_rc(repos, slack_app, monkeypatch, None)

    assert "2026.9.2.1" in text
    assert "Still waiting on" not in text


async def test_rc_announcement_survives_a_failure_rendering_the_authors(
    repos, slack_app, monkeypatch
):
    monkeypatch.setattr(
        bot.slack_users, "format_authors", AsyncMock(side_effect=RuntimeError("x"))
    )

    text = await _announce_rc(repos, slack_app, monkeypatch, _issue(_MIXED_CHECKLIST))

    assert "2026.9.2.1" in text
    assert _RC_ISSUE_URL in text
    assert "Still waiting on" not in text


@pytest.mark.parametrize("label", ["ops:abandoned", "abandoned"])
async def test_rc_announcement_of_an_abandoned_release_chases_nobody(
    repos, slack_app, monkeypatch, label
):
    """The QA deploy can finish just after the abandon closed its issue.

    Live on ol-analytics-api 2026-11-23: 2026.11.23.3 reached RC a minute
    before its abandon, and the announcement asked its author to verify it.
    """
    issue = {**_issue(_MIXED_CHECKLIST), "labels": ["ops:release", label]}

    text = await _announce_rc(repos, slack_app, monkeypatch, issue)

    assert "2026.9.2.1 is deployed to RC, but the release was abandoned" in text
    assert _RC_ISSUE_URL in text
    assert "Still waiting on" not in text
    assert "Check off" not in text
    assert "<@" not in text


async def test_rc_announcement_of_a_consumed_release_still_chases_authors(
    repos, slack_app, monkeypatch
):
    """Only an abandoned label changes the announcement."""
    issue = {**_issue(_MIXED_CHECKLIST), "labels": ["ops:release", "ops:consumed"]}

    text = await _announce_rc(repos, slack_app, monkeypatch, issue)

    assert "Still waiting on: <@UALICE>, <@UBOB>" in text


async def test_production_announcement_does_not_chase_authors(
    repos, slack_app, monkeypatch
):
    """Promotion is authorized; unchecked boxes are no longer anyone's to-do."""
    text = await _announce_rc(
        repos,
        slack_app,
        monkeypatch,
        _issue(_MIXED_CHECKLIST),
        environment="Production",
    )

    assert "live in production" in text
    assert "Still waiting on" not in text


@pytest.mark.usefixtures("_no_release_issue")
async def test_production_deployment_announces_separately(
    repos, slack_app, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {
                bot.github.PRODUCTION_ENVIRONMENT: _deployment(
                    9, "2026.9.2.1", "Production"
                )
            }
        ),
    )
    state = bot.ReleaseProgressState(
        last_version={("my-app", "Production"): "2026.9.1.1"}
    )

    await bot._announce_deployments(slack_app, repos, state)

    text = slack_app.client.chat_postMessage.call_args.kwargs["text"]
    assert "production" in text.lower()
    assert "2026.9.2.1" in text


@pytest.mark.usefixtures("_no_release_issue")
async def test_unchanged_deployment_is_not_re_announced(repos, slack_app, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {bot.github.RC_ENVIRONMENT: _deployment(7, "2026.9.2.1", "RC")}
        ),
    )
    state = bot.ReleaseProgressState()

    await bot._announce_deployments(slack_app, repos, state)
    await bot._announce_deployments(slack_app, repos, state)
    await bot._announce_deployments(slack_app, repos, state)

    slack_app.client.chat_postMessage.assert_not_called()


@pytest.mark.usefixtures("_no_release_issue")
async def test_an_infra_only_redeploy_of_the_same_version_is_not_announced(
    repos, slack_app, monkeypatch
):
    """A new Deployment id for the release already on RC is not a release.

    Regression: the QA job re-runs on any merge under the ol-infrastructure
    paths it watches (src/ol_infrastructure/lib among them) and records a fresh
    RC Deployment each time, with the same version. Keying on the id announced
    ol-analytics-api 2026.10.1.1 as "deployed to RC" after an unrelated
    labels change, six days after it actually was.
    """
    current = {"deployment": _deployment(7, "2026.10.1.1", "RC")}

    async def _lookup(_repo, environment):
        if environment != bot.github.RC_ENVIRONMENT:
            return None
        return current["deployment"]

    monkeypatch.setattr(bot.github, "latest_successful_deployment", _lookup)
    state = bot.ReleaseProgressState()
    await bot._announce_deployments(slack_app, repos, state)

    current["deployment"] = _deployment(8, "2026.10.1.1", "RC")
    await bot._announce_deployments(slack_app, repos, state)
    slack_app.client.chat_postMessage.assert_not_called()

    current["deployment"] = _deployment(9, "2026.10.7.1", "RC")
    await bot._announce_deployments(slack_app, repos, state)
    slack_app.client.chat_postMessage.assert_called_once()
    assert "2026.10.7.1" in slack_app.client.chat_postMessage.call_args.kwargs["text"]


@pytest.mark.usefixtures("_no_release_issue")
async def test_a_brand_new_apps_first_ever_deployment_is_announced(
    repos, slack_app, monkeypatch
):
    """A never-deployed app's first real deployment is news, not a restart-seed.

    Regression: collapsing "never polled this (app, environment)" and "polled
    it and found nothing yet" both looked like `.get(key) is None`, so the
    first real deployment for a brand-new app was silently swallowed as if it
    were an already-known deployment observed right after a bot restart.
    """
    rc_calls = {"n": 0}

    async def _lookup(_repo, environment):
        # Production never has a deployment in this test; only RC's polls
        # progress, so the assertions below can inspect a single message.
        if environment != bot.github.RC_ENVIRONMENT:
            return None
        rc_calls["n"] += 1
        return None if rc_calls["n"] == 1 else _deployment(7, "2026.9.2.1", "RC")

    monkeypatch.setattr(bot.github, "latest_successful_deployment", _lookup)
    state = bot.ReleaseProgressState()

    await bot._announce_deployments(slack_app, repos, state)
    slack_app.client.chat_postMessage.assert_not_called()
    assert state.last_version[("my-app", "RC")] is None

    await bot._announce_deployments(slack_app, repos, state)

    slack_app.client.chat_postMessage.assert_called_once()
    text = slack_app.client.chat_postMessage.call_args.kwargs["text"]
    assert "2026.9.2.1" in text
    assert state.last_version[("my-app", "RC")] == "2026.9.2.1"


@pytest.mark.usefixtures("_no_release_issue")
async def test_a_failed_post_is_retried_on_the_next_poll(repos, slack_app, monkeypatch):
    """Recording a milestone as announced when the post failed loses it forever."""
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {bot.github.RC_ENVIRONMENT: _deployment(7, "2026.9.2.1", "RC")}
        ),
    )
    slack_app.client.chat_postMessage = AsyncMock(
        side_effect=RuntimeError("slack down")
    )
    state = bot.ReleaseProgressState(last_version={("my-app", "RC"): "2026.9.1.1"})

    await bot._announce_deployments(slack_app, repos, state)

    assert state.last_version[("my-app", "RC")] == "2026.9.1.1"
    slack_app.client.chat_postMessage = AsyncMock()
    await bot._announce_deployments(slack_app, repos, state)
    slack_app.client.chat_postMessage.assert_called_once()


# ---------------------------------------------------------------------------
# Stuck-release reporting
# ---------------------------------------------------------------------------


# 10:05 ET, inside the daily reminder window.
_IN_NAG_WINDOW = datetime(2026, 10, 28, 14, 5, tzinfo=UTC)


@pytest.fixture
def _in_nag_window(monkeypatch):
    monkeypatch.setattr(bot, "_now", lambda: _IN_NAG_WINDOW)


def _in_flight(version: str, age: timedelta) -> dict[str, Any]:
    return {
        "version": version,
        "branch": f"releases/{version}",
        "url": f"https://github.com/mitodl/my-app/tree/releases/{version}",
        "cut_at": bot._now() - age,
    }


@pytest.mark.usefixtures("_in_nag_window")
async def test_a_young_release_is_not_reported_as_stuck(repos, slack_app, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.2.1", timedelta(hours=2))),
    )

    await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())

    slack_app.client.chat_postMessage.assert_not_called()


@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_a_release_deployed_to_production_but_unfinished_is_called_out(
    repos, slack_app, monkeypatch
):
    """The ol-analytics-api failure: shipped, branch never merged, nothing red.

    This has to read differently from "waiting to be promoted" -- the branch
    outliving its production deploy is what freezes the calver counter, so the
    next release collides with this version.
    """
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.8.3.1", timedelta(days=30))),
    )
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {
                bot.github.RC_ENVIRONMENT: _deployment(1, "2026.8.3.1", "RC"),
                bot.github.PRODUCTION_ENVIRONMENT: _deployment(
                    2, "2026.8.3.1", "Production"
                ),
            }
        ),
    )
    state = bot.ReleaseProgressState()

    await bot._nag_stuck_releases(slack_app, repos, state)

    text = slack_app.client.chat_postMessage.call_args.kwargs["text"]
    assert "2026.8.3.1" in text
    assert "30d" in text
    assert "never finished" in text
    assert "releases/2026.8.3.1" in text
    # The message a manager sees when `finish` failed has to say how to move on.
    assert "/doof release my-app supersede 2026.8.3.1" in text
    assert "/doof abandon my-app" in text
    assert state.nagged_at[("my-app", "2026.8.3.1")] is not None


@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_a_release_that_never_reached_rc_says_so(repos, slack_app, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.1.1", timedelta(days=2))),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )

    await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())

    text = slack_app.client.chat_postMessage.call_args.kwargs["text"]
    assert "has not reached RC" in text


@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_a_stuck_release_is_not_re_reported_every_poll(
    repos, slack_app, monkeypatch
):
    """Doof re-nagged every 24h, not every poll cycle."""
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.1.1", timedelta(days=2))),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )
    state = bot.ReleaseProgressState()

    await bot._nag_stuck_releases(slack_app, repos, state)
    await bot._nag_stuck_releases(slack_app, repos, state)
    await bot._nag_stuck_releases(slack_app, repos, state)

    slack_app.client.chat_postMessage.assert_called_once()


@pytest.mark.parametrize(
    ("now", "in_window"),
    [
        pytest.param(datetime(2026, 10, 28, 13, 59, tzinfo=UTC), False, id="09:59"),
        pytest.param(datetime(2026, 10, 28, 14, 0, tzinfo=UTC), True, id="10:00"),
        pytest.param(datetime(2026, 10, 28, 14, 29, tzinfo=UTC), True, id="10:29"),
        pytest.param(datetime(2026, 10, 28, 14, 30, tzinfo=UTC), False, id="10:30"),
        # After the switch to EST, 10:00 ET is 15:00 UTC.
        pytest.param(datetime(2026, 12, 1, 14, 0, tzinfo=UTC), False, id="est-09:00"),
        pytest.param(datetime(2026, 12, 1, 15, 0, tzinfo=UTC), True, id="est-10:00"),
    ],
)
def test_the_reminder_window_is_10_to_10_30_eastern(now, in_window):
    assert (bot._stuck_nag_window_start(now) is not None) == in_window


@pytest.mark.parametrize(
    ("age", "reported"),
    [
        # Cut at 14:00 ET the day before: 20h old when the window opens.
        pytest.param(timedelta(hours=20, minutes=5), True, id="cut-14:00"),
        pytest.param(timedelta(hours=16, minutes=5), True, id="cut-18:00"),
        pytest.param(timedelta(hours=15, minutes=5), False, id="cut-19:00"),
    ],
)
@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_a_release_cut_by_18_00_is_reported_the_next_morning(
    repos, slack_app, monkeypatch, age, reported
):
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.10.27.1", age)),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )

    await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())

    assert slack_app.client.chat_postMessage.called == reported


@pytest.mark.usefixtures("_no_release_issue")
async def test_a_restart_outside_the_window_does_not_re_report(
    repos, slack_app, monkeypatch
):
    """The xpro 2026.10.27.1 repeats: each new pod re-posted on its first poll.

    A fresh state is what a restarted bot has. Outside the window it says
    nothing, and does not even ask GitHub.
    """
    monkeypatch.setattr(bot, "_now", lambda: datetime(2026, 10, 28, 17, 35, tzinfo=UTC))
    in_flight = AsyncMock(return_value=_in_flight("2026.10.27.1", timedelta(days=1)))
    monkeypatch.setattr(bot.github, "in_flight_release", in_flight)

    assert (
        await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())
        is True
    )

    slack_app.client.chat_postMessage.assert_not_called()
    in_flight.assert_not_called()


@pytest.mark.usefixtures("_no_release_issue")
async def test_a_stuck_release_is_reported_again_the_next_day(
    repos, slack_app, monkeypatch
):
    cut_at = _IN_NAG_WINDOW - timedelta(days=2)
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(
            return_value=dict(_in_flight("2026.9.1.1", timedelta()), cut_at=cut_at)
        ),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )
    state = bot.ReleaseProgressState()

    for now in (
        _IN_NAG_WINDOW,
        _IN_NAG_WINDOW + timedelta(minutes=10),
        _IN_NAG_WINDOW + timedelta(days=1),
    ):
        monkeypatch.setattr(bot, "_now", lambda now=now: now)
        await bot._nag_stuck_releases(slack_app, repos, state)

    assert slack_app.client.chat_postMessage.call_count == 2


@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_a_failed_reminder_is_retried_within_the_window(
    repos, slack_app, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.1.1", timedelta(days=2))),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )
    slack_app.client.chat_postMessage.side_effect = [RuntimeError("slack down"), None]
    state = bot.ReleaseProgressState()

    assert await bot._nag_stuck_releases(slack_app, repos, state) is False
    assert await bot._nag_stuck_releases(slack_app, repos, state) is True

    assert slack_app.client.chat_postMessage.call_count == 2
    assert ("my-app", "2026.9.1.1") in state.nagged_at


@pytest.mark.usefixtures("_no_release_issue", "_in_nag_window")
async def test_the_stuck_threshold_is_configurable(repos, slack_app, monkeypatch):
    monkeypatch.setenv("RELEASE_STUCK_AFTER_HOURS", "1")
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.2.1", timedelta(hours=2))),
    )
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", _deployments_by_environment({})
    )

    await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())

    slack_app.client.chat_postMessage.assert_called_once()


async def _nag_stuck(repos, slack_app, monkeypatch, deployed_to, issue):
    """Report 2026.9.2.1, cut 3d ago and deployed to *deployed_to*; return the text."""
    monkeypatch.setattr(bot, "_now", lambda: _IN_NAG_WINDOW)
    slack_app.client = _slack_client(
        {"alice@example.com": "UALICE", "bob@example.com": "UBOB"}
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.2.1", timedelta(days=3))),
    )
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        _deployments_by_environment(
            {env: _deployment(1, "2026.9.2.1", env) for env in deployed_to}
        ),
    )
    lookup = issue if isinstance(issue, AsyncMock) else AsyncMock(return_value=issue)
    monkeypatch.setattr(bot.github, "release_issue_for_version", lookup)
    await bot._nag_stuck_releases(slack_app, repos, bot.ReleaseProgressState())
    return slack_app.client.chat_postMessage.call_args.kwargs["text"]


async def test_a_stuck_rc_release_links_its_issue_and_tags_outstanding_authors(
    repos, slack_app, monkeypatch
):
    text = await _nag_stuck(
        repos,
        slack_app,
        monkeypatch,
        [bot.github.RC_ENVIRONMENT],
        _issue(_MIXED_CHECKLIST),
    )

    assert f"<{_RC_ISSUE_URL}|Release issue>" in text
    assert "tree/releases/" not in text
    assert "Still waiting on: <@UALICE>, <@UBOB>" in text
    assert "carol" not in text


@pytest.mark.parametrize(
    "deployed_to",
    [
        pytest.param([], id="not-on-rc"),
        pytest.param(
            [bot.github.RC_ENVIRONMENT, bot.github.PRODUCTION_ENVIRONMENT],
            id="in-production",
        ),
    ],
)
async def test_a_stuck_release_off_rc_links_its_issue_without_tagging(
    repos, slack_app, monkeypatch, deployed_to
):
    """Before RC there is nothing to verify; after production nothing is gated."""
    text = await _nag_stuck(
        repos, slack_app, monkeypatch, deployed_to, _issue(_MIXED_CHECKLIST)
    )

    assert _RC_ISSUE_URL in text
    assert "Still waiting on" not in text
    assert "<@U" not in text
    # Only a release that reached production still needs its branch dealt with.
    in_production = bot.github.PRODUCTION_ENVIRONMENT in deployed_to
    assert ("|releases/2026.9.2.1>" in text) == in_production


async def test_a_stuck_release_falls_back_to_its_branch_without_an_issue(
    repos, slack_app, monkeypatch
):
    text = await _nag_stuck(
        repos,
        slack_app,
        monkeypatch,
        [bot.github.RC_ENVIRONMENT],
        AsyncMock(side_effect=RuntimeError("github down")),
    )

    assert (
        "<https://github.com/mitodl/my-app/tree/releases/2026.9.2.1"
        "|releases/2026.9.2.1>" in text
    )
    assert "Still waiting on" not in text


# ---------------------------------------------------------------------------
# channel resolution
# ---------------------------------------------------------------------------


async def test_proactive_posts_go_to_the_resolved_channel_id(repos, monkeypatch):
    """chat.postMessage rejects the configured name; it must get the id."""
    monkeypatch.setattr(
        bot.slack_channels, "resolve", AsyncMock(return_value="C0RESOLVED")
    )
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": (
                        "## Release 2026.9.1.1\n\n- [x] **A** (#1) by alice@example.com"
                    ),
                    "labels": ["release"],
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "add_issue_label", AsyncMock())
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    assert app.client.chat_postMessage.call_args.kwargs["channel"] == "C0RESOLVED"


async def test_startup_reports_channels_the_bot_cannot_reach(
    repos, monkeypatch, caplog
):
    """A channel the bot was never invited to must be visible at boot.

    Otherwise it surfaces only as a failed post inside a poll loop, which is
    how 137 channel_not_found errors went unnoticed.
    """
    monkeypatch.setattr(
        bot.slack_channels,
        "unresolvable",
        AsyncMock(return_value=["product-mit-learn"]),
    )
    app = MagicMock()

    with caplog.at_level("ERROR"):
        await bot._report_unreachable_channels(app, repos)

    assert "product-mit-learn" in caplog.text


async def test_startup_check_survives_a_slack_failure(repos, monkeypatch):
    """A validation that can kill startup is worse than no validation."""
    monkeypatch.setattr(
        bot.slack_channels,
        "unresolvable",
        AsyncMock(side_effect=RuntimeError("Slack is down")),
    )

    await bot._report_unreachable_channels(MagicMock(), repos)


async def test_release_refuses_an_app_still_on_the_legacy_pipeline(
    mixed_repos, slack, monkeypatch
):
    """`build-<app>-release-image` does not exist in the legacy pipeline.

    Triggering it 404s in Concourse with nothing in the message that explains
    why, so the refusal has to happen before the call.
    """
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_release(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {}
    )

    assert calls == []
    assert "legacy" in slack.said
    assert "Doof" in slack.said


async def test_preview_refuses_a_legacy_app_rather_than_answering_wrongly(
    mixed_repos, slack, monkeypatch
):
    """A legacy app's releases are not calver-tagged.

    `release_preview` would then name a calver version the legacy pipeline
    will never cut -- a confidently wrong answer, which is worse than the 404
    the mutating commands get.
    """
    preview = AsyncMock()
    monkeypatch.setattr(bot.github, "release_preview", preview)

    await bot._cmd_preview(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {}
    )

    preview.assert_not_awaited()
    assert "legacy" in slack.said


async def test_promote_refuses_a_legacy_app(mixed_repos, slack, monkeypatch):
    """Closing a release issue is only half of promote; the gate is the rest."""
    close = AsyncMock()
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot.github, "close_release_issue", close)

    await bot._cmd_promote(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {"user_id": "U1"}
    )

    close.assert_not_awaited()
    assert "legacy" in slack.said


async def test_abandon_refuses_a_legacy_app(mixed_repos, slack, monkeypatch):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )

    await bot._cmd_abandon(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {}
    )

    assert calls == []
    assert "legacy" in slack.said


async def test_promote_button_refuses_a_legacy_app(mixed_repos, monkeypatch):
    """The button carries an app name from a message, so it is not trusted."""
    close = AsyncMock()
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot.github, "close_release_issue", close)
    say = AsyncMock()
    client = AsyncMock()

    await bot._handle_promote_button(
        mixed_repos, AsyncMock(), _promote_body("legacy-app"), say, client
    )

    close.assert_not_awaited()
    assert "legacy" in str(say.call_args.args[0])
    # The payload carries channel/ts/blocks, so this would catch an edit
    # added to the legacy path -- the message must stay untouched.
    client.chat_update.assert_not_awaited()


async def test_wait_for_checkboxes_refuses_a_legacy_app(
    mixed_repos, slack, monkeypatch
):
    """No release issue is ever created for a legacy app, so nothing to watch."""
    monkeypatch.setattr(bot, "_slack_app", MagicMock())
    issues = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.github, "open_release_issues", issues)

    await bot._cmd_wait_for_checkboxes(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {}
    )

    issues.assert_not_awaited()
    assert "legacy-app" not in bot._checkbox_watchers
    assert "legacy" in slack.said


async def test_release_status_names_the_apps_it_left_out(
    mixed_repos, slack, monkeypatch
):
    """A short list must not read as "everything is quiet" during the rollout."""
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_release_status(
        mixed_repos, slack.ack, slack.respond, _command(""), {}
    )

    said = slack.said
    assert "my-app" in said
    assert "legacy-app" in said
    assert "legacy pipeline" in said


async def test_release_status_queries_only_migrated_apps(
    mixed_repos, slack, monkeypatch
):
    queried: list[str] = []

    async def _issues(repo_slug):
        queried.append(repo_slug)
        return []

    monkeypatch.setattr(bot.github, "open_release_issues", _issues)
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_release_status(
        mixed_repos, slack.ack, slack.respond, _command(""), {}
    )

    assert queried == ["mitodl/my-app"]


async def test_main_polls_only_migrated_apps(mixed_repos, monkeypatch):
    """Polling a legacy repo every 120s is a guaranteed miss on rate limit.

    Driven through `main()` rather than through the filter helper, because
    the helper being correct proves nothing if `main()` hands either loop the
    unfiltered mapping -- which is the wiring that would actually regress.
    """
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    app = MagicMock()
    monkeypatch.setattr(bot, "create_app", lambda: (app, mixed_repos))
    monkeypatch.setattr(bot, "_report_unreachable_channels", AsyncMock())

    polled: list[list[str]] = []

    async def _loop(_app, repos):
        polled.append(list(repos))

    monkeypatch.setattr(bot, "_poll_ready_to_promote_loop", _loop)
    monkeypatch.setattr(bot, "_poll_release_progress_loop", _loop)
    handler = MagicMock()
    handler.start_async = AsyncMock()
    monkeypatch.setattr(bot, "AsyncSocketModeHandler", MagicMock(return_value=handler))

    await bot.main()
    # main() starts the loops with create_task and then blocks on the socket
    # handler; yield once so both scheduled tasks actually run.
    await asyncio.sleep(0)

    assert polled == [["my-app"], ["my-app"]]
    handler.start_async.assert_awaited_once()


async def test_startup_channel_check_still_covers_legacy_apps(mixed_repos, monkeypatch):
    """Narrowing the pollers must not narrow the boot-time channel check.

    An unreachable channel is worth finding before an app is migrated, not on
    its first release.
    """
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    checked = AsyncMock()
    monkeypatch.setattr(bot, "create_app", lambda: (MagicMock(), mixed_repos))
    monkeypatch.setattr(bot, "_report_unreachable_channels", checked)

    async def _loop(_app, _repos):
        return

    monkeypatch.setattr(bot, "_poll_ready_to_promote_loop", _loop)
    monkeypatch.setattr(bot, "_poll_release_progress_loop", _loop)
    handler = MagicMock()
    handler.start_async = AsyncMock()
    monkeypatch.setattr(bot, "AsyncSocketModeHandler", MagicMock(return_value=handler))

    await bot.main()
    await asyncio.sleep(0)

    checked.assert_awaited_once()
    assert list(checked.await_args_list[0].args[1]) == ["my-app", "legacy-app"]


# ---------------------------------------------------------------------------
# /doof publish
# ---------------------------------------------------------------------------


@pytest.fixture
def _libraries(monkeypatch):
    """Install a monorepo and a single-artifact library, both in team `main`."""
    monkeypatch.setattr(
        bot,
        "_libraries",
        {
            "ol-django": bot_config.LibraryConfig(
                pipeline="publish-ol-django-pypi",
                team="main",
                package_job_prefix="build-",
                github_repo="mitodl/ol-django",
            ),
            "mit-learn-api-client": bot_config.LibraryConfig(
                pipeline="mit-learn-api-client",
                team="main",
                publish_job="publish",
                registry="npm",
            ),
        },
    )
    monkeypatch.setattr(
        bot,
        "_unpublishable_libraries",
        {"edx-api-client": "no publish pipeline yet -- still goes through Doof."},
    )
    monkeypatch.setattr(
        bot.concourse, "pipeline_is_paused", AsyncMock(return_value=False)
    )


def _record_publish(calls: list[tuple[str, str, str]]):
    """Record a (pipeline, job, team) trigger and return the reported build URL."""

    def _trigger(pipeline, job, team):
        calls.append((pipeline, job, team))
        return "http://build/1"

    return _trigger


@pytest.mark.usefixtures("_libraries")
async def test_publish_triggers_the_registered_job_on_the_registered_team(
    repos, slack, monkeypatch
):
    """The whole bug in one assertion.

    The old handler looked the name up in `repos` (apps), triggered a job
    literally named `publish` in `<name>-pipeline`, and used the bot's ambient
    `infrastructure` team. All three were wrong for every library.
    """
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_publish(calls))
    )

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("mit-learn-api-client"), {}
    )

    assert calls == [("mit-learn-api-client", "publish", "main")]
    assert "npm" in slack.said
    assert "http://build/1" in slack.said


@pytest.mark.usefixtures("_libraries")
async def test_publish_resolves_a_monorepo_package_to_its_job(
    repos, slack, monkeypatch
):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.concourse, "list_jobs", AsyncMock(return_value=["build-mail", "build-scim"])
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_publish(calls))
    )

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("ol-django scim"), {}
    )

    assert calls == [("publish-ol-django-pypi", "build-scim", "main")]


@pytest.mark.usefixtures("_libraries")
async def test_publish_lists_a_monorepos_packages_when_none_is_named(
    repos, slack, monkeypatch
):
    """Read off the live pipeline: a static list goes stale on the next package."""
    monkeypatch.setattr(
        bot.concourse, "list_jobs", AsyncMock(return_value=["build-mail", "build-scim"])
    )
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(repos, slack.ack, slack.respond, _command("ol-django"), {})

    assert "mail" in slack.said
    assert "scim" in slack.said
    trigger.assert_not_awaited()


@pytest.mark.usefixtures("_libraries")
async def test_publish_rejects_a_package_the_pipeline_does_not_define(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.concourse, "list_jobs", AsyncMock(return_value=["build-mail"])
    )
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("ol-django nonesuch"), {}
    )

    assert "nonesuch" in slack.said
    trigger.assert_not_awaited()


@pytest.mark.usefixtures("_libraries")
async def test_publish_refuses_a_paused_pipeline_rather_than_reporting_a_dead_build(
    repos, slack, monkeypatch
):
    """A build in a paused pipeline is created and then never scheduled.

    Reporting its URL reads as success while the build sits at "pending"
    forever. publish-ol-django-pypi is paused today, so this is the first
    thing a real publish of it would hit.
    """
    monkeypatch.setattr(
        bot.concourse, "list_jobs", AsyncMock(return_value=["build-mail"])
    )
    monkeypatch.setattr(
        bot.concourse, "pipeline_is_paused", AsyncMock(return_value=True)
    )
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("ol-django mail"), {}
    )

    assert "paused" in slack.said
    trigger.assert_not_awaited()


@pytest.mark.usefixtures("_libraries")
async def test_publish_still_triggers_when_the_paused_check_fails(
    repos, slack, monkeypatch
):
    """The paused check is advisory; failing it must not block a publish."""
    monkeypatch.setattr(
        bot.concourse,
        "pipeline_is_paused",
        AsyncMock(side_effect=RuntimeError("Concourse is down")),
    )
    trigger = AsyncMock(return_value="http://build/1")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("mit-learn-api-client"), {}
    )

    trigger.assert_awaited_once()


@pytest.mark.usefixtures("_libraries")
async def test_publish_explains_a_library_that_has_no_pipeline(
    repos, slack, monkeypatch
):
    """Doof can publish these. Calling them "unknown" would read as a typo."""
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(
        repos, slack.ack, slack.respond, _command("edx-api-client"), {}
    )

    assert "still goes through Doof" in slack.said
    trigger.assert_not_awaited()


@pytest.mark.usefixtures("_libraries")
async def test_publish_points_an_app_name_at_the_release_command(
    repos, slack, monkeypatch
):
    """`my-app` is in the app registry; publish is the wrong verb for it."""
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert "/doof release my-app" in slack.said
    trigger.assert_not_awaited()


@pytest.mark.usefixtures("_libraries")
async def test_publish_with_no_argument_lists_the_libraries(repos, slack, monkeypatch):
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_publish(repos, slack.ack, slack.respond, _command(""), {})

    assert "ol-django" in slack.said
    assert "mit-learn-api-client" in slack.said
    trigger.assert_not_awaited()


# /doof hotfix, and what a pending request does to release and abandon
# ---------------------------------------------------------------------------

_SHA = "a" * 40
_OTHER_SHA = "b" * 40


@pytest.fixture
def hotfix_api(monkeypatch):
    """Stub every GitHub and Concourse call /doof hotfix makes, in call order."""
    api = MagicMock()
    api.calls = []
    api.resolve_commit = AsyncMock(return_value=_SHA)
    api.in_flight_release = AsyncMock(return_value=None)
    api.pending_hotfix_requests = AsyncMock(return_value=[])
    api.request_hotfix = AsyncMock(
        side_effect=lambda repo, sha: api.calls.append(("request", repo, sha))
    )
    api.check_resource = AsyncMock(
        side_effect=lambda p, r: api.calls.append(("check", p, r))
    )
    api.trigger_job = AsyncMock(side_effect=_record_trigger(api.calls))
    for name in (
        "resolve_commit",
        "in_flight_release",
        "pending_hotfix_requests",
        "request_hotfix",
    ):
        monkeypatch.setattr(bot.github, name, getattr(api, name))
    for name in ("check_resource", "trigger_job"):
        monkeypatch.setattr(bot.concourse, name, getattr(api, name))
    return api


async def test_hotfix_requests_then_checks_then_triggers(repos, slack, hotfix_api):
    """The request has to exist before the check, or check offers a release."""
    await bot._cmd_hotfix(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app aaaaaaa"),
        {"user_id": "UDANA"},
    )

    hotfix_api.resolve_commit.assert_awaited_once_with("mitodl/my-app", "aaaaaaa")
    assert hotfix_api.calls == [
        ("request", "mitodl/my-app", _SHA),
        ("check", "my-app-pipeline", "my-app-release"),
        ("trigger", "my-app-pipeline", "build-my-app-release-image"),
    ]
    assert "Hotfix of `aaaaaaa` triggered" in slack.said
    assert bot._release_requesters["my-app"] == "UDANA"


async def test_hotfix_rejects_something_that_is_not_a_sha(repos, slack, hotfix_api):
    await bot._cmd_hotfix(repos, slack.ack, slack.respond, _command("my-app main"), {})

    assert slack.said.startswith("`main` is not a commit SHA.")
    assert "Usage: `/doof hotfix <app> <sha> [<sha> ...]`" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_without_a_sha_asks_for_one(repos, slack, hotfix_api):
    await bot._cmd_hotfix(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert slack.said.startswith("`/doof hotfix` needs the commit to hotfix.")
    assert "e.g. `/doof hotfix my-app 1a2b3c4`" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_checks_the_app_before_the_sha(repos, slack, hotfix_api):
    """A mistyped app is the problem to report, not the SHA after it."""
    await bot._cmd_hotfix(repos, slack.ack, slack.respond, _command("nope"), {})

    assert slack.said.startswith("Unknown app `nope`.")
    assert hotfix_api.calls == []


async def test_hotfix_refuses_while_a_release_is_in_flight(repos, slack, hotfix_api):
    """The release resource refuses too, but only once a build is running."""
    hotfix_api.in_flight_release.return_value = _in_flight(
        "2026.9.9.1", timedelta(days=1)
    )

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    assert "is in flight" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_refuses_while_a_release_build_is_running(
    repos, slack, hotfix_api, monkeypatch
):
    """A triggered hotfix has no release branch until its cut, so GitHub misses it."""
    running = AsyncMock(return_value="http://ci/builds/7")
    monkeypatch.setattr(bot.concourse, "active_build_url", running)

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    running.assert_awaited_once_with("my-app-pipeline", "build-my-app-release-image")
    assert "already running: http://ci/builds/7" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_refuses_when_the_running_build_lookup_fails(
    repos, slack, hotfix_api, monkeypatch
):
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(side_effect=RuntimeError("boom"))
    )

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    assert "Could not check whether a release build" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_refuses_while_another_hotfix_is_pending(repos, slack, hotfix_api):
    hotfix_api.pending_hotfix_requests.return_value = [_OTHER_SHA]

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    assert "`bbbbbbb` is already pending" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_reuses_its_own_pending_request(repos, slack, hotfix_api):
    """Re-running after a failed trigger must not trip over its own tag."""
    hotfix_api.pending_hotfix_requests.return_value = [_SHA]

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    assert hotfix_api.calls == [
        ("check", "my-app-pipeline", "my-app-release"),
        ("trigger", "my-app-pipeline", "build-my-app-release-image"),
    ]


async def test_hotfix_says_how_to_retry_when_the_trigger_fails(
    repos, slack, hotfix_api
):
    hotfix_api.trigger_job.side_effect = RuntimeError("boom")

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {_SHA}"), {}
    )

    assert "requested but not started" in slack.said


async def test_release_refuses_while_a_hotfix_is_pending(repos, slack, monkeypatch):
    """The build would cut the pending hotfix, not the release asked for."""
    trigger = AsyncMock()
    monkeypatch.setattr(
        bot.github, "pending_hotfix_requests", AsyncMock(return_value=[_SHA])
    )
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})

    trigger.assert_not_called()
    assert "would cut that hotfix instead" in slack.said


async def test_abandon_with_nothing_in_flight_only_cancels_requests(
    repos, slack, monkeypatch
):
    """With nothing in flight, the abandon job can delete production's tag."""
    trigger = AsyncMock()
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[_SHA])
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    trigger.assert_not_called()
    assert "Cancelled the pending hotfix of `aaaaaaa`" in slack.said
    assert "nothing to abandon" in slack.said


async def test_abandon_watches_its_build_for_the_requester(
    repos, slack, monkeypatch, release_build_watch
):
    """A refused abandon leaves the release in flight; the watch says so."""
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger([]))
    )

    await bot._cmd_abandon(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "UDANA"}
    )

    release_build_watch.assert_called_once_with(
        "my-app",
        repos["my-app"],
        "http://build/1",
        requester="UDANA",
        abandon_version="2026.9.9.1",
    )


async def test_abandon_with_nothing_in_flight_watches_nothing(
    repos, slack, monkeypatch, release_build_watch
):
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    release_build_watch.assert_not_called()


async def test_abandon_triggers_the_job_for_an_in_flight_release(
    repos, slack, monkeypatch
):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert calls == [("trigger", "my-app-pipeline", "abandon-my-app-release")]
    said = slack.said
    # Not "Abandoning <version>": the job abandons what its own check finds
    # in flight, read later than in_flight_release here.
    assert "abandon triggered" in said
    assert "last seen in flight" in said
    assert "2026.9.9.1" in said


async def test_abandon_requests_the_release_it_saw_before_triggering(
    repos, slack, monkeypatch, abandon_request
):
    """The job re-reads what is in flight; the request pins it to this release.

    Without it, a supersede cut between this command and the build's check
    is the release the build cancels.
    """
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    abandon_request.side_effect = lambda repo, version: calls.append(
        ("request", repo, version)
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert calls == [
        ("request", repos["my-app"].repo, "2026.9.9.1"),
        ("trigger", "my-app-pipeline", "abandon-my-app-release"),
    ]


async def test_abandon_triggers_nothing_when_the_request_fails(
    repos, slack, monkeypatch, abandon_request, release_build_watch
):
    """Without a request the job would refuse; say so here instead."""
    trigger = AsyncMock()
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[_SHA])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    abandon_request.side_effect = RuntimeError("branch gone")
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    trigger.assert_not_called()
    release_build_watch.assert_not_called()
    said = slack.said
    assert "Could not request the abandon of `my-app` 2026.9.9.1" in said
    assert "nothing abandoned" in said
    # The hotfix requests are gone already; the reply must not hide that.
    assert "Cancelled the pending hotfix of `aaaaaaa`" in said


async def test_abandon_withdraws_its_request_when_the_trigger_fails(
    repos, slack, monkeypatch, abandon_withdraw
):
    """Otherwise a later manual run of the job would cancel the release."""
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=RuntimeError("boom"))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    abandon_withdraw.assert_awaited_once_with(repos["my-app"].repo, "2026.9.9.1")
    assert "still pending" not in slack.said


async def test_abandon_says_so_when_its_request_cannot_be_withdrawn(
    repos, slack, monkeypatch, abandon_withdraw
):
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=RuntimeError("boom"))
    )
    abandon_withdraw.side_effect = RuntimeError("github down")

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "Failed to trigger release abandon" in said
    assert "abandon request for 2026.9.9.1 may still be pending" in said


def _abandon_in_flight(monkeypatch, cancel=None):
    """Put 2026.9.9.1 in flight for `my-app`, with no hotfix requests."""
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", cancel or AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )


async def test_abandon_withdraws_a_request_that_failed_part_way(
    repos, slack, monkeypatch, abandon_request, abandon_withdraw
):
    """GitHub can create the tag and then fail the response."""
    _abandon_in_flight(monkeypatch)
    abandon_request.side_effect = TimeoutError("read timed out")
    monkeypatch.setattr(bot.concourse, "trigger_job", AsyncMock())

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    abandon_withdraw.assert_awaited_once_with(repos["my-app"].repo, "2026.9.9.1")
    assert "may still be pending" not in slack.said


async def test_abandon_says_a_failed_request_may_be_pending_if_not_withdrawn(
    repos, slack, monkeypatch, abandon_request, abandon_withdraw
):
    _abandon_in_flight(monkeypatch)
    abandon_request.side_effect = TimeoutError("read timed out")
    abandon_withdraw.side_effect = RuntimeError("github down")
    monkeypatch.setattr(bot.concourse, "trigger_job", AsyncMock())

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "nothing abandoned" in said
    assert "abandon request for 2026.9.9.1 may still be pending" in said


async def test_abandon_refuses_while_an_abandon_build_is_running(
    repos, slack, monkeypatch, abandon_request, abandon_withdraw
):
    """That build needs its request; a second command could withdraw it."""
    cancel = AsyncMock(return_value=[])
    _abandon_in_flight(monkeypatch, cancel)
    running = AsyncMock(return_value="http://ci/builds/7")
    monkeypatch.setattr(bot.concourse, "active_build_url", running)
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    running.assert_awaited_once_with("my-app-pipeline", "abandon-my-app-release")
    assert "already running: http://ci/builds/7" in slack.said
    cancel.assert_not_awaited()
    abandon_request.assert_not_awaited()
    abandon_withdraw.assert_not_awaited()
    trigger.assert_not_awaited()


async def test_abandon_refuses_when_the_running_build_lookup_fails(
    repos, slack, monkeypatch, abandon_request
):
    cancel = AsyncMock(return_value=[])
    _abandon_in_flight(monkeypatch, cancel)
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(side_effect=RuntimeError("boom"))
    )
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert "Could not check whether an abandon build" in slack.said
    cancel.assert_not_awaited()
    abandon_request.assert_not_awaited()
    trigger.assert_not_awaited()


async def test_abandon_keeps_the_request_of_a_build_its_failed_trigger_created(
    repos, slack, monkeypatch, abandon_withdraw, release_build_watch
):
    """A trigger can time out after Concourse created the build."""
    _abandon_in_flight(monkeypatch)
    newest = AsyncMock(side_effect=[8, 9])
    monkeypatch.setattr(bot.concourse, "newest_build_id", newest)
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=TimeoutError("slow"))
    )

    await bot._cmd_abandon(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "UDANA"}
    )

    created = bot.concourse.build_url(9)
    abandon_withdraw.assert_not_awaited()
    assert "Release abandon triggered for `my-app`" in slack.said
    assert f"Build: {created}" in slack.said
    newest.assert_awaited_with("my-app-pipeline", "abandon-my-app-release")
    release_build_watch.assert_called_once_with(
        "my-app",
        repos["my-app"],
        created,
        requester="UDANA",
        abandon_version="2026.9.9.1",
    )


async def test_abandon_watches_a_build_its_failed_trigger_created_that_finished(
    repos, slack, monkeypatch, abandon_withdraw, release_build_watch
):
    """It can delete the release and fail to retire its issue before the error.

    The job is idle again by then, so only a build newer than the one seen
    before the trigger shows it ran. The watch reports its failure.
    """
    _abandon_in_flight(monkeypatch)
    monkeypatch.setattr(bot.concourse, "newest_build_id", AsyncMock(side_effect=[8, 9]))
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=TimeoutError("slow"))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    bot.concourse.active_build_url.assert_awaited_once()
    abandon_withdraw.assert_not_awaited()
    assert "Failed to trigger" not in slack.said
    release_build_watch.assert_called_once()
    assert release_build_watch.call_args.args[2] == bot.concourse.build_url(9)


async def test_abandon_withdraws_when_its_failed_trigger_created_no_build(
    repos, slack, monkeypatch, abandon_withdraw, release_build_watch
):
    """An older build, however recent, is not one this trigger created."""
    _abandon_in_flight(monkeypatch)
    monkeypatch.setattr(bot.concourse, "newest_build_id", AsyncMock(side_effect=[8, 8]))
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=TimeoutError("slow"))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    abandon_withdraw.assert_awaited_once_with(repos["my-app"].repo, "2026.9.9.1")
    release_build_watch.assert_not_called()
    assert "Failed to trigger release abandon" in slack.said


async def test_abandon_refuses_when_it_cannot_read_the_newest_abandon_build(
    repos, slack, monkeypatch, abandon_request
):
    """Without it, a failed trigger could not tell whether it created a build."""
    cancel = AsyncMock(return_value=[])
    _abandon_in_flight(monkeypatch, cancel)
    monkeypatch.setattr(
        bot.concourse, "newest_build_id", AsyncMock(side_effect=RuntimeError("boom"))
    )
    trigger = AsyncMock()
    monkeypatch.setattr(bot.concourse, "trigger_job", trigger)

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert "Could not read `my-app`'s abandon builds" in slack.said
    cancel.assert_not_awaited()
    abandon_request.assert_not_awaited()
    trigger.assert_not_awaited()


async def test_abandon_keeps_the_request_when_it_cannot_tell_a_build_started(
    repos, slack, monkeypatch, abandon_withdraw, release_build_watch
):
    _abandon_in_flight(monkeypatch)
    monkeypatch.setattr(
        bot.concourse,
        "newest_build_id",
        AsyncMock(side_effect=[8, RuntimeError("concourse down")]),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=TimeoutError("slow"))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    abandon_withdraw.assert_not_awaited()
    release_build_watch.assert_not_called()
    said = slack.said
    assert "Failed to trigger release abandon" in said
    assert "request for 2026.9.9.1 is still pending" in said
    assert "/jobs/abandon-my-app-release" in said


async def test_abandon_reports_cancelled_hotfixes_when_the_trigger_fails(
    repos, slack, monkeypatch
):
    """A failed trigger must not hide that hotfix requests were already cancelled."""
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[_SHA])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=RuntimeError("boom"))
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "Cancelled the pending hotfix of `aaaaaaa`" in said
    assert "Failed to trigger release abandon" in said


async def test_abandon_cancels_nothing_when_it_cannot_read_release_state(
    repos, slack, monkeypatch
):
    """Deleting requests and then reporting "nothing abandoned" would hide it."""
    cancel = AsyncMock()
    monkeypatch.setattr(bot.github, "cancel_hotfix_requests", cancel)
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(side_effect=RuntimeError("github down")),
    )

    await bot._cmd_abandon(repos, slack.ack, slack.respond, _command("my-app"), {})

    cancel.assert_not_awaited()
    assert "Nothing abandoned" in slack.said


async def test_concurrent_hotfixes_for_one_app_cannot_both_be_requested(
    repos, slack, hotfix_api
):
    """Without the per-app lock both read "nothing pending" before either writes."""
    pending: list[str] = []

    async def _request(_repo, sha):
        await asyncio.sleep(0)  # where a racing command could slip in
        pending.append(sha)

    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40
    hotfix_api.pending_hotfix_requests.side_effect = lambda _repo: list(pending)
    hotfix_api.request_hotfix.side_effect = _request

    await asyncio.gather(
        bot._cmd_hotfix(
            repos, slack.ack, slack.respond, _command("my-app aaaaaaa"), {}
        ),
        bot._cmd_hotfix(
            repos, slack.ack, slack.respond, _command("my-app bbbbbbb"), {}
        ),
    )

    assert pending == ["a" * 40]
    assert "`aaaaaaa` is already pending" in slack.said


_THIRD_SHA = "c" * 40


async def test_hotfix_requests_every_commit_then_checks_then_triggers(
    repos, slack, hotfix_api
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40

    await bot._cmd_hotfix(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app aaaaaaa bbbbbbb"),
        {"user_id": "UDANA"},
    )

    assert hotfix_api.calls == [
        ("request", "mitodl/my-app", _SHA),
        ("request", "mitodl/my-app", _OTHER_SHA),
        ("check", "my-app-pipeline", "my-app-release"),
        ("trigger", "my-app-pipeline", "build-my-app-release-image"),
    ]
    assert "Hotfix of `aaaaaaa`, `bbbbbbb` triggered" in slack.said
    assert "plus those commits" in slack.said


@pytest.mark.usefixtures("hotfix_api")
async def test_hotfix_of_one_commit_still_says_that_commit(repos, slack):
    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa"), {}
    )

    assert "plus that commit." in slack.said


async def test_hotfix_takes_commas_and_counts_a_commit_typed_twice_once(
    repos, slack, hotfix_api
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40

    await bot._cmd_hotfix(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app AAAAAAA, bbbbbbb aaaaaaa"),
        {},
    )

    requests = [c for c in hotfix_api.calls if c[0] == "request"]
    assert requests == [
        ("request", "mitodl/my-app", _SHA),
        ("request", "mitodl/my-app", _OTHER_SHA),
    ]


async def test_hotfix_requests_nothing_when_one_commit_cannot_be_found(
    repos, slack, hotfix_api
):
    """A typo in the third hash must not leave two requests for a release to cut."""

    async def _resolve(_repo, ref):
        if ref == "ccccccc":
            msg = "404"
            raise RuntimeError(msg)
        return ref[0] * 40

    hotfix_api.resolve_commit.side_effect = _resolve

    await bot._cmd_hotfix(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app aaaaaaa bbbbbbb ccccccc"),
        {},
    )

    assert "Could not find commit `ccccccc` in `mitodl/my-app`." in slack.said
    assert "Nothing was requested." in slack.said
    assert hotfix_api.calls == []
    hotfix_api.in_flight_release.assert_not_awaited()


async def test_hotfix_names_every_commit_it_cannot_find(repos, slack, hotfix_api):
    hotfix_api.resolve_commit.side_effect = RuntimeError("404")

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    assert "`aaaaaaa`, `bbbbbbb`" in slack.said


async def test_hotfix_withdraws_what_it_requested_when_a_request_fails(
    repos, slack, hotfix_api, monkeypatch
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40

    async def _request(repo, sha):
        if sha == _OTHER_SHA:
            msg = "422"
            raise RuntimeError(msg)
        hotfix_api.calls.append(("request", repo, sha))

    hotfix_api.request_hotfix.side_effect = _request
    cancel = AsyncMock(return_value=[_SHA])
    monkeypatch.setattr(bot.github, "cancel_hotfix_requests", cancel)

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    # The failed one too: GitHub can create a tag and still fail the response.
    cancel.assert_awaited_once_with("mitodl/my-app", [_SHA, _OTHER_SHA])
    assert "Failed to request a hotfix of `bbbbbbb`. Nothing was requested." in (
        slack.said
    )
    assert not [c for c in hotfix_api.calls if c[0] in ("check", "trigger")]


async def test_a_single_failed_request_keeps_its_message(
    repos, slack, hotfix_api, monkeypatch
):
    hotfix_api.request_hotfix.side_effect = RuntimeError("timeout")
    cancel = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.github, "cancel_hotfix_requests", cancel)

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa"), {}
    )

    cancel.assert_awaited_once_with("mitodl/my-app", [_SHA])
    assert slack.said == "❌ Failed to request a hotfix of `aaaaaaa`."


async def test_a_single_failed_request_that_cannot_be_withdrawn_says_abandon(
    repos, slack, hotfix_api, monkeypatch
):
    hotfix_api.request_hotfix.side_effect = RuntimeError("timeout")
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(side_effect=RuntimeError("x"))
    )

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa"), {}
    )

    assert "If it was created anyway, `/doof abandon my-app` cancels it." in (
        slack.said
    )


def test_retry_commands_name_commits_that_share_seven_digits_in_full():
    """The same seven digits twice would ask for one commit, not two."""
    first, second = "abcdef1" + "0" * 33, "abcdef1" + "1" * 33

    assert bot._hotfix_command("my-app", [first, second]) == (
        f"/doof hotfix my-app {first} {second}"
    )
    assert bot._short_shas([first, second]) == f"`{first}`, `{second}`"
    assert bot._hotfix_command("my-app", [_SHA, _OTHER_SHA]) == (
        "/doof hotfix my-app aaaaaaa bbbbbbb"
    )


async def test_hotfix_says_so_when_it_cannot_withdraw_a_partial_request(
    repos, slack, hotfix_api, monkeypatch
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40

    async def _request(_repo, sha):
        if sha == _OTHER_SHA:
            msg = "422"
            raise RuntimeError(msg)

    hotfix_api.request_hotfix.side_effect = _request
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(side_effect=RuntimeError("x"))
    )

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    assert "The 1 already requested could not be withdrawn" in slack.said
    assert "`/doof abandon my-app` cancels them" in slack.said


async def test_hotfix_reuses_requests_that_are_part_of_this_one(
    repos, slack, hotfix_api
):
    """Re-running after a failed trigger names every commit, some already tagged."""
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40
    hotfix_api.pending_hotfix_requests.return_value = [_SHA]

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    assert [c for c in hotfix_api.calls if c[0] == "request"] == [
        ("request", "mitodl/my-app", _OTHER_SHA)
    ]


async def test_hotfix_refuses_a_pending_request_that_is_not_part_of_it(
    repos, slack, hotfix_api
):
    """Every pending request is cut as one hotfix, so a stranger would ride along."""
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40
    hotfix_api.pending_hotfix_requests.return_value = [_SHA, _THIRD_SHA]

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    assert "A hotfix of `ccccccc` is already pending" in slack.said
    assert hotfix_api.calls == []


async def test_hotfix_refuses_more_commits_than_the_cap(repos, slack, hotfix_api):
    shas = " ".join(f"{n:07x}" for n in range(bot._MAX_HOTFIX_COMMITS + 1))

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command(f"my-app {shas}"), {}
    )

    assert "at most 10 commits and 11 were given" in slack.said
    assert "/doof release my-app" in slack.said
    hotfix_api.resolve_commit.assert_not_awaited()
    assert hotfix_api.calls == []


async def test_hotfix_names_every_argument_that_is_not_a_sha(repos, slack, hotfix_api):
    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa main HEAD"), {}
    )

    assert slack.said.startswith("`main`, `head` are not commit SHAs.")
    assert hotfix_api.calls == []


async def test_hotfix_trigger_failure_retry_names_every_commit(
    repos, slack, hotfix_api
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40
    hotfix_api.trigger_job.side_effect = RuntimeError("boom")

    await bot._cmd_hotfix(
        repos, slack.ack, slack.respond, _command("my-app aaaaaaa bbbbbbb"), {}
    )

    assert "`/doof hotfix my-app aaaaaaa bbbbbbb` retries" in slack.said


async def test_hotfix_watches_its_build_with_every_commit(
    repos, slack, hotfix_api, release_build_watch
):
    hotfix_api.resolve_commit.side_effect = lambda _repo, ref: ref[0] * 40

    await bot._cmd_hotfix(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app aaaaaaa bbbbbbb"),
        {"user_id": "UDANA"},
    )

    release_build_watch.assert_called_once_with(
        "my-app",
        repos["my-app"],
        "http://build/1",
        requester="UDANA",
        hotfix_shas=[_SHA, _OTHER_SHA],
    )


async def test_release_refuses_while_a_hotfix_of_several_commits_is_pending(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "pending_hotfix_requests",
        AsyncMock(return_value=[_SHA, _OTHER_SHA]),
    )

    await bot._release(slack.respond, "my-app", repos["my-app"], {})

    assert "A hotfix of `aaaaaaa`, `bbbbbbb` is pending" in slack.said
    assert "`/doof hotfix my-app aaaaaaa bbbbbbb` continues it" in slack.said


async def test_preview_reports_a_pending_hotfix_of_several_commits(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "pending_hotfix_requests",
        AsyncMock(return_value=[_SHA, _OTHER_SHA]),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert "a hotfix of `aaaaaaa`, `bbbbbbb` is pending" in slack.said
    assert "plus those commits" in slack.said
    assert "/doof hotfix my-app aaaaaaa bbbbbbb" in slack.said


async def test_a_failed_hotfix_build_of_several_commits_says_to_name_them_all(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "failed")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    text = (await _watch(repos, hotfix_shas=[_SHA, _OTHER_SHA])).call_args.kwargs[
        "text"
    ]

    assert "hotfix build of `aaaaaaa`, `bbbbbbb` failed" in text
    assert "To try again: `/doof hotfix my-app aaaaaaa bbbbbbb`" in text
    assert "A failed cut spends every request, so retrying names every commit." in text


# ---------------------------------------------------------------------------
# the promote button's own message
# ---------------------------------------------------------------------------


_PROMOTE_TS = "1700000000.000100"


@pytest.fixture(autouse=True)
def _clear_promoting():
    """Reset the claim set; one leaking between tests makes the next click a no-op."""
    bot._promoting.clear()
    yield
    bot._promoting.clear()


def _promote_body(app_name="my-app", version="2026.9.5.1", user="U1"):
    """Build a block_actions payload shaped like the one Slack sends for the button."""
    return {
        "actions": [{"value": f"{app_name}:{version}"}],
        "user": {"id": user},
        "channel": {"id": "C123"},
        "message": {
            "ts": _PROMOTE_TS,
            "blocks": bot._ready_to_promote_blocks(app_name, version, "http://issue/1"),
        },
    }


@pytest.fixture(autouse=True)
def _slack_display_name(monkeypatch):
    """Promote comments name the Slack user; the mock clients have no real users."""
    monkeypatch.setattr(
        bot.slack_users, "display_name", AsyncMock(return_value="Test User")
    )


@pytest.fixture
def promote_api(monkeypatch):
    """Stub the GitHub and Concourse calls behind a successful promotion."""
    api = MagicMock()
    api.open_release_issues = AsyncMock(
        return_value=[
            {"number": 7, "body": "## Release 2026.9.5.1", "url": "http://issue/1"}
        ]
    )
    api.close_release_issue = AsyncMock()
    api.check_resource = AsyncMock()
    monkeypatch.setattr(bot.github, "open_release_issues", api.open_release_issues)
    monkeypatch.setattr(bot.github, "close_release_issue", api.close_release_issue)
    monkeypatch.setattr(bot.concourse, "check_resource", api.check_resource)
    return api


@pytest.mark.usefixtures("promote_api")
async def test_promote_button_is_removed_once_the_promotion_lands(repos):
    """The clicked message loses its button so it cannot be clicked again."""
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    edit = client.chat_update.call_args.kwargs
    assert edit["channel"] == "C123"
    assert edit["ts"] == _PROMOTE_TS
    # Everything but the button survives (the release summary and issue
    # link), with the status appended -- not merely "no actions block",
    # which an empty blocks list would also satisfy.
    kept = [
        b for b in _promote_body()["message"]["blocks"] if b.get("type") != "actions"
    ]
    assert edit["blocks"][:-1] == kept
    assert edit["blocks"][-1]["type"] == "context"
    assert "<@U1> approved this for Production" in edit["text"]
    # The edit is silent, so the channel post is what actually notifies.
    assert "approved `my-app`" in str(say.call_args.args[0])


async def test_promote_button_is_left_alone_when_the_promotion_fails(
    repos, promote_api
):
    """A retryable failure keeps the message -- and its button -- intact.

    A crash mid-callback freezes this message forever (nothing stores its ts),
    so the button may only disappear on a terminal outcome; anything else must
    leave it clickable for the retry. The claim is released for the same
    reason.
    """
    promote_api.close_release_issue.side_effect = RuntimeError("GitHub is down")
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    client.chat_update.assert_not_awaited()
    assert "Failed to promote" in str(say.call_args.args[0])
    assert bot._promoting == set()


async def test_promote_button_resolves_a_message_stranded_by_a_restart(
    repos, promote_api
):
    """An already-closed issue settles the stale button instead of erroring.

    This is the repair path for a bot that died after closing the issue and
    before editing the message: the next click removes the button and settles
    the message instead of reporting a lookup failure.
    """
    promote_api.open_release_issues.return_value = []
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    edit = client.chat_update.call_args.kwargs
    assert [b for b in edit["blocks"] if b.get("type") == "actions"] == []
    assert "No open release issue remains" in edit["text"]
    promote_api.close_release_issue.assert_not_awaited()
    # The channel post is the only notifying message, so it must be the
    # neutral explanation, not the old lookup-failure warning.
    posted = str(say.call_args.args[0])
    assert "Could not find" not in posted
    assert "has no open release issue" in posted


@pytest.mark.usefixtures("promote_api")
async def test_promote_button_names_the_person_who_clicked_it(repos, promote_api):
    """GitHub shows a Slack <@U…> as raw text, so the comment names the clicker."""
    client = AsyncMock()

    await bot._handle_promote_button(
        repos, AsyncMock(), _promote_body(user="UCLICKER"), AsyncMock(), client
    )

    bot.slack_users.display_name.assert_awaited_once_with(client, "UCLICKER")
    comment = promote_api.close_release_issue.call_args.kwargs["comment"]
    assert comment == "Promoted to Production by Test User via Slack button."


async def test_a_second_click_cannot_promote_the_same_release_twice(repos, promote_api):
    """Two concurrent clicks must not both close the issue."""
    closes = []

    async def _close(_repo, number, comment):  # noqa: ARG001
        await asyncio.sleep(0)  # where the second click would slip in
        closes.append(number)

    promote_api.close_release_issue.side_effect = _close
    client = AsyncMock()
    say = AsyncMock()

    await asyncio.gather(
        bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client),
        bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client),
    )

    assert closes == [7]
    assert any(
        "already being promoted" in str(call.args[0])
        for call in say.call_args_list
        if call.args
    )


async def _wait_on_held_app_lock(promotion, lookup) -> None:
    """Run *promotion* while `my-app`'s lock is held; it must wait for it."""
    lock = bot._app_lock("my-app")
    await lock.acquire()
    task = asyncio.create_task(promotion)
    for _ in range(5):
        await asyncio.sleep(0)
    lookup.assert_not_awaited()
    lock.release()
    await task
    lookup.assert_awaited()


async def test_promote_button_waits_for_another_release_command(repos, promote_api):
    """An abandon in between could retire the issue the click is closing."""
    await _wait_on_held_app_lock(
        bot._handle_promote_button(
            repos, AsyncMock(), _promote_body(), AsyncMock(), AsyncMock()
        ),
        promote_api.open_release_issues,
    )
    promote_api.close_release_issue.assert_awaited_once()


async def test_promote_command_waits_for_another_release_command(
    repos, slack, promote_api
):
    _titled(promote_api)
    await _wait_on_held_app_lock(
        bot._cmd_promote(
            repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
        ),
        promote_api.open_release_issues,
    )
    promote_api.close_release_issue.assert_awaited_once()


def _titled(promote_api):
    """Give the stub issue the title the command path reports."""
    issue = {**promote_api.open_release_issues.return_value[0], "title": "Release"}
    promote_api.open_release_issues.return_value = [issue]


async def test_promote_command_refuses_while_an_abandon_build_runs(
    repos, slack, promote_api, monkeypatch
):
    """The abandon releases the lock once queued; its build retires the issue."""
    running = AsyncMock(return_value="http://ci/builds/7")
    monkeypatch.setattr(bot.concourse, "active_build_url", running)

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )

    running.assert_awaited_once_with("my-app-pipeline", "abandon-my-app-release")
    assert "an abandon build is running: http://ci/builds/7" in slack.said
    promote_api.open_release_issues.assert_not_awaited()
    promote_api.close_release_issue.assert_not_awaited()


async def test_promote_command_refuses_when_the_abandon_check_fails(
    repos, slack, promote_api, monkeypatch
):
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(side_effect=RuntimeError("down"))
    )

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )

    assert "could not check whether an abandon build is running" in slack.said
    promote_api.close_release_issue.assert_not_awaited()


async def test_promote_button_refuses_while_an_abandon_build_runs(
    repos, promote_api, monkeypatch
):
    """Not terminal, so the button stays for once the abandon build is done."""
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(return_value="http://ci/builds/7")
    )
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    assert "an abandon build is running" in str(say.call_args.args[0])
    promote_api.close_release_issue.assert_not_awaited()
    client.chat_update.assert_not_awaited()


async def test_promote_button_refuses_when_the_abandon_check_fails(
    repos, promote_api, monkeypatch
):
    monkeypatch.setattr(
        bot.concourse, "active_build_url", AsyncMock(side_effect=RuntimeError("down"))
    )
    say = AsyncMock()

    await bot._handle_promote_button(
        repos, AsyncMock(), _promote_body(), say, AsyncMock()
    )

    assert "could not check whether an abandon build" in str(say.call_args.args[0])
    promote_api.close_release_issue.assert_not_awaited()


def _record_lock_at_nudge(monkeypatch) -> list[bool]:
    """Record whether `my-app`'s lock is held when the gate is nudged."""
    held: list[bool] = []

    async def nudge(_app_name, _cfg):
        held.append(bot._app_lock("my-app").locked())
        return "Deploying."

    monkeypatch.setattr(bot, "_nudge_release_gate", nudge)
    return held


async def test_promote_command_releases_the_lock_before_the_nudge(
    repos, slack, promote_api, monkeypatch
):
    """The nudge can take its full timeout; the next command need not wait."""
    _titled(promote_api)
    held = _record_lock_at_nudge(monkeypatch)

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )

    promote_api.close_release_issue.assert_awaited_once()
    assert held == [False]


async def test_promote_button_releases_the_lock_before_the_nudge(
    repos, promote_api, monkeypatch
):
    held = _record_lock_at_nudge(monkeypatch)

    await bot._handle_promote_button(
        repos, AsyncMock(), _promote_body(), AsyncMock(), AsyncMock()
    )

    promote_api.close_release_issue.assert_awaited_once()
    assert held == [False]


async def test_a_broken_message_edit_does_not_stop_the_promotion(repos, promote_api):
    """Slack refusing the edit is cosmetic; the deploy must still go out."""
    client = AsyncMock()
    client.chat_update.side_effect = RuntimeError("Slack is down")
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    promote_api.close_release_issue.assert_awaited_once()
    promote_api.check_resource.assert_awaited_once_with(
        "my-app-pipeline", "my-app-release-gate"
    )
    assert "approved `my-app`" in str(say.call_args.args[0])


# ---------------------------------------------------------------------------
# release notes, preview truncation, promote confirmation and deploy link
# ---------------------------------------------------------------------------


async def test_release_notes_link_prs_and_name_authors(repos, slack, monkeypatch):
    """Notes link each PR by full URL and say who wrote it, like preview does."""
    monkeypatch.setattr(
        bot.github,
        "commits_since_last_tag",
        AsyncMock(
            return_value={
                "commits": [
                    {
                        "sha": "abc12345678",  # pragma: allowlist secret
                        "message": "feat: consent decisions (#91)\n\nbody",
                        "author": "Dana",
                        "url": "https://github.com/mitodl/my-app/commit/abc1234",
                    },
                    {
                        "sha": "def45678901",  # pragma: allowlist secret
                        "message": "chore: direct push",
                        "author": "Lee",
                        "url": "https://github.com/mitodl/my-app/commit/def4567",
                    },
                ],
                "omitted": 0,
            }
        ),
    )

    await bot._cmd_release_notes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    said = slack.said
    assert (
        "• <https://github.com/mitodl/my-app/pull/91|#91> feat: consent decisions"
        " — Dana"
    ) in said
    # The PR number is the link now, so the subject's own "(#91)" is dropped.
    assert "(#91)" not in said
    assert (
        "• <https://github.com/mitodl/my-app/commit/def4567|def45678>"
        " chore: direct push — Lee"
    ) in said
    assert "not shown" not in said


async def test_release_notes_say_when_the_list_is_truncated(repos, slack, monkeypatch):
    monkeypatch.setattr(
        bot.github,
        "commits_since_last_tag",
        AsyncMock(
            return_value={
                "commits": [
                    {"sha": "a" * 40, "message": "fix: a", "author": "Dana"},
                ],
                "omitted": 23,
            }
        ),
    )

    await bot._cmd_release_notes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert "and 23 newer commit(s) not shown" in slack.said


async def test_release_notes_escape_slack_control_characters(repos, slack, monkeypatch):
    """A `<` in a subject must not open a Slack link or mention."""
    monkeypatch.setattr(
        bot.github,
        "commits_since_last_tag",
        AsyncMock(
            return_value={
                "commits": [
                    {
                        "sha": "a" * 40,
                        "message": "fix: pin foo <2 & bar>1 (#7)",
                        "author": "Dana",
                    },
                ],
                "omitted": 0,
            }
        ),
    )

    await bot._cmd_release_notes(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert "fix: pin foo &lt;2 &amp; bar&gt;1 — Dana" in slack.said


async def test_preview_does_not_present_a_truncated_list_as_the_whole_release(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github,
        "release_preview",
        AsyncMock(
            return_value={
                "version": "2026.8.12.1",
                "since": None,
                "commits": [{"sha": "a" * 40, "message": "fix: a", "author": "Dana"}],
                "omitted": None,
                "in_flight": None,
            }
        ),
    )

    await bot._cmd_preview(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "At least 1 commit(s) since the start of history" in said
    assert "Only the most recent commits are shown" in said


def test_promote_button_asks_for_confirmation():
    """One stray click must not ship to Production."""
    blocks = bot._ready_to_promote_blocks("my-app", "2026.9.5.1", "http://issue/1")
    button = blocks[1]["elements"][0]
    confirm = button["confirm"]
    assert confirm["text"]["type"] == "plain_text"
    assert "my-app 2026.9.5.1" in confirm["text"]["text"]
    assert confirm["confirm"]["text"] == "Promote"
    assert confirm["deny"]["text"] == "Cancel"
    # Slack's documented maximums for the confirmation dialog object.
    assert len(confirm["title"]["text"]) <= 100
    assert len(confirm["text"]["text"]) <= 300
    assert len(confirm["confirm"]["text"]) <= 30
    assert len(confirm["deny"]["text"]) <= 30


_JOB = (
    f"{bot.concourse.CONCOURSE_URL}/teams/{bot.concourse.CONCOURSE_TEAM}"
    "/pipelines/my-app-pipeline/jobs/deploy-ol-application-my-app-production"
)


@pytest.mark.usefixtures("promote_api")
async def test_promote_button_links_the_production_deploy_job(repos):
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    assert _JOB in str(say.call_args.args[0])
    assert _JOB in client.chat_update.call_args.kwargs["text"]


async def test_promote_command_links_the_production_deploy_job(
    repos, slack, promote_api
):
    promote_api.open_release_issues.return_value = [
        {"number": 7, "title": "Release my-app 2026.9.5.1", "body": ""}
    ]

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )

    assert _JOB in slack.said
    assert "approved" in slack.said


@pytest.mark.parametrize("check_fails", [False, True])
async def test_promote_never_claims_a_deploy_started(
    repos, slack, promote_api, check_fails
):
    """Closing the issue approves; only a gate check that records it deploys.

    mitxonline 2026.10.28.1: Slack said "Production deploy triggered", the
    forced check found nothing, and the hourly check that did find the close an
    hour later was refused.
    """
    promote_api.open_release_issues.return_value = [
        {"number": 7, "title": "Release my-app 2026.9.5.1", "body": ""}
    ]
    if check_fails:
        promote_api.check_resource.side_effect = RuntimeError("Concourse is down")

    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )

    said = slack.said
    assert "approved" in said
    assert "triggered" not in said
    assert "deploy started" not in said
    assert ("(within 5m)" in said) is check_fails
    assert ("could not confirm that Concourse checked" in said) is check_fails
    assert (
        "Promotion to production will start automatically within 5 minutes." in said
    ) is not check_fails


async def test_promote_button_reports_success_when_the_gate_check_fails(
    repos, promote_api
):
    """The issue is closed, so the approval stands; the gate checks itself."""
    promote_api.check_resource.side_effect = RuntimeError("Concourse is down")
    client = AsyncMock()
    say = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    posted = str(say.call_args.args[0])
    assert "approved `my-app` `2026.9.5.1` for Production" in posted
    assert "could not confirm that Concourse checked it sooner" in posted
    # A terminal outcome: the button goes.
    edit = client.chat_update.call_args.kwargs
    assert [b for b in edit["blocks"] if b.get("type") == "actions"] == []


async def test_promote_does_not_wait_on_a_hung_gate_check(
    repos, slack, promote_api, monkeypatch
):
    """A check that hangs must not hold the reply; the gate checks itself."""
    promote_api.open_release_issues.return_value = [
        {"number": 7, "title": "Release my-app 2026.9.5.1", "body": ""}
    ]
    monkeypatch.setattr(bot, "_GATE_NUDGE_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args):
        await asyncio.sleep(3600)

    promote_api.check_resource.side_effect = _hang

    await asyncio.wait_for(
        bot._cmd_promote(
            repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
        ),
        timeout=5,
    )

    assert "could not confirm that Concourse checked" in slack.said


async def test_promote_asks_for_one_gate_check_and_reads_no_versions(
    repos, promote_api
):
    """No Concourse version-history read: the acknowledgement is asynchronous."""
    await bot._handle_promote_button(
        repos, AsyncMock(), _promote_body(), AsyncMock(), AsyncMock()
    )

    promote_api.check_resource.assert_awaited_once_with(
        "my-app-pipeline", "my-app-release-gate"
    )
    assert not hasattr(bot.concourse, "has_version")
    promote_api.close_release_issue.assert_awaited_once()


# ---------------------------------------------------------------------------
# release state labels: refusals and release-status
# ---------------------------------------------------------------------------


def _refused_issue(number=7, title="Release my-app 2026.9.5.1", labels=None):
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/mitodl/my-app/issues/{number}",
        "body": "## Release 2026.9.5.1\n",
        "labels": labels
        if labels is not None
        else ["ops:release", "ops:consumed", "ops:refused"],
        "updated_at": datetime.now(tz=UTC),
    }


@pytest.fixture
def refusals(monkeypatch):
    """Stub the refused-issue lookup and capture what is posted."""
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.github, "refused_release_issues", lookup)
    monkeypatch.setattr(
        bot.slack_channels, "resolve", AsyncMock(side_effect=lambda _c, ch: ch)
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()
    return lookup, app


@pytest.mark.parametrize(
    "title",
    [
        "Release my-app 2026.9.5.1",
        "Release my-app infrastructure @ 2026.9.5.1",
        "Release my-app",
    ],
)
async def test_a_refusal_is_announced_once(repos, refusals, title):
    lookup, app = refusals
    state = bot.ReleaseProgressState()
    # The first poll seeds: a refusal already there when the bot starts is old.
    assert await bot._announce_refusals(app, repos, state)
    lookup.return_value = [_refused_issue(title=title)]

    assert await bot._announce_refusals(app, repos, state)
    assert await bot._announce_refusals(app, repos, state)

    app.client.chat_postMessage.assert_awaited_once()
    text = app.client.chat_postMessage.call_args.kwargs["text"]
    assert "`my-app` 2026.9.5.1 was not deployed" in text
    assert "|#7>" in text
    assert "/jobs/deploy-ol-application-my-app-production" in text


async def test_an_old_refusal_present_at_startup_is_not_announced(
    repos, refusals, monkeypatch
):
    """Like deployments: seeding is cheaper than repeating old news on restart."""
    lookup, app = refusals
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC))
    old = _refused_issue()
    old["updated_at"] = datetime.now(tz=UTC) - timedelta(hours=2)
    lookup.return_value = [old]
    state = bot.ReleaseProgressState()

    await bot._announce_refusals(app, repos, state)
    await bot._announce_refusals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_a_refusal_during_a_restart_is_announced(repos, refusals, monkeypatch):
    """A deploy of the bot is the likeliest restart; a refusal in it is news."""
    lookup, app = refusals
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC))
    recent = _refused_issue()
    recent["updated_at"] = datetime.now(tz=UTC) - timedelta(minutes=3)
    lookup.return_value = [recent]
    state = bot.ReleaseProgressState()

    await bot._announce_refusals(app, repos, state)
    await bot._announce_refusals(app, repos, state)

    app.client.chat_postMessage.assert_awaited_once()


async def test_an_abandoned_refusal_is_not_announced(repos, refusals):
    lookup, app = refusals
    state = bot.ReleaseProgressState()
    await bot._announce_refusals(app, repos, state)
    lookup.return_value = [
        _refused_issue(labels=["ops:consumed", "ops:refused", "ops:abandoned"])
    ]

    await bot._announce_refusals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_another_apps_refusal_in_a_shared_repo_is_not_announced(repos, refusals):
    lookup, app = refusals
    state = bot.ReleaseProgressState()
    await bot._announce_refusals(app, repos, state)
    lookup.return_value = [_refused_issue(title="Release my-app-nextjs 2026.9.5.1")]

    await bot._announce_refusals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_a_failed_refusal_post_is_retried(repos, refusals):
    lookup, app = refusals
    state = bot.ReleaseProgressState()
    await bot._announce_refusals(app, repos, state)
    lookup.return_value = [_refused_issue()]
    app.client.chat_postMessage.side_effect = [RuntimeError("Slack is down"), None]

    assert not await bot._announce_refusals(app, repos, state)
    assert await bot._announce_refusals(app, repos, state)

    assert app.client.chat_postMessage.await_count == 2


async def test_a_failed_refusal_lookup_is_reported_not_raised(repos, refusals):
    lookup, app = refusals
    lookup.side_effect = RuntimeError("GitHub is down")

    assert not await bot._announce_refusals(app, repos, bot.ReleaseProgressState())


# ---------------------------------------------------------------------------
# closed release issues Production never took
# ---------------------------------------------------------------------------


def _closed_issue(
    number=7,
    title="Release my-app 2026.9.5.1",
    labels=None,
    closed_ago=timedelta(minutes=50),
):
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/mitodl/my-app/issues/{number}",
        "labels": labels if labels is not None else ["ops:release"],
        "closed_at": datetime.now(tz=UTC) - closed_ago,
    }


@pytest.fixture
def stranded(monkeypatch):
    """Stub the closed-issue and deployment lookups and capture what is posted."""
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.github, "closed_release_issues", lookup)
    report = AsyncMock(return_value=False)
    monkeypatch.setattr(bot.github, "deployment_created_since", report)
    monkeypatch.setattr(
        bot.slack_channels, "resolve", AsyncMock(side_effect=lambda _c, ch: ch)
    )
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()
    return lookup, report, app


async def _seeded(app, repos, lookup):
    """Return state past the first poll, which seeds and posts nothing old."""
    state = bot.ReleaseProgressState()
    assert await bot._announce_stranded_approvals(app, repos, state)
    lookup.return_value = []
    return state


async def test_a_stranded_tag_release_links_the_jobs_its_pipeline_defines(
    tag_repos, stranded
):
    """A tag-only pipeline has deploy-<app>-rc and promote-<app>-production."""
    lookup, _report, app = stranded
    state = await _seeded(app, tag_repos, lookup)
    lookup.return_value = [_closed_issue(title="Release my-theme 2026.9.5.1")]

    assert await bot._announce_stranded_approvals(app, tag_repos, state)

    text = app.client.chat_postMessage.call_args.kwargs["text"]
    assert "/jobs/deploy-my-theme-rc" in text
    assert "/jobs/promote-my-theme-production" in text
    assert "deploy-ol-application" not in text


@pytest.mark.parametrize(
    "title",
    [
        "Release my-app 2026.9.5.1",
        "Release my-app infrastructure @ 2026.9.5.1",
    ],
)
async def test_an_unconsumed_closed_issue_is_announced_once(repos, stranded, title):
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue(title=title)]

    assert await bot._announce_stranded_approvals(app, repos, state)
    assert await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_awaited_once()
    text = app.client.chat_postMessage.call_args.kwargs["text"]
    assert "|#7>" in text
    assert "was closed 50 minutes ago" in text
    assert "/jobs/deploy-ol-application-my-app-qa" in text
    assert "/jobs/deploy-ol-application-my-app-production" in text


async def test_a_recently_closed_issue_is_not_announced_yet(repos, stranded):
    """The gate check and a queued QA job can take most of the wait."""
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue(closed_ago=timedelta(minutes=20))]

    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


@pytest.mark.parametrize(
    "labels",
    [
        ["ops:release", "ops:consumed"],
        ["ops:release", "ops:consumed", "ops:refused"],
        ["ops:release", "ops:abandoned"],
        ["release", "abandoned"],
    ],
)
async def test_a_taken_or_retired_issue_is_not_announced(repos, stranded, labels):
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue(labels=labels)]

    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_a_production_deployment_after_the_close_counts_as_taken(repos, stranded):
    """The consumed label is best-effort; the Deployment says Production ran."""
    lookup, deployment_created_since, app = stranded
    state = await _seeded(app, repos, lookup)
    deployment_created_since.return_value = True
    issue = _closed_issue()
    lookup.return_value = [issue]

    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()
    deployment_created_since.assert_awaited_once_with(
        "mitodl/my-app", "Production", "2026.9.5.1", issue["closed_at"]
    )


@pytest.mark.parametrize(
    ("title", "version"),
    [
        ("Release my-app 2026.9.5.1", "2026.9.5.1"),
        ("Release my-app infrastructure @ 2026.9.5.1", "2026.9.5.1"),
    ],
)
async def test_the_deployment_lookup_uses_the_issues_version(
    repos, stranded, title, version
):
    lookup, deployment_created_since, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue(title=title)]

    await bot._announce_stranded_approvals(app, repos, state)

    assert deployment_created_since.await_args.args[2] == version
    app.client.chat_postMessage.assert_awaited_once()


async def test_a_shared_repo_relies_on_the_label_alone(repos, stranded):
    """Two apps in one repository record Deployments under the same versions."""
    lookup, deployment_created_since, app = stranded
    shared = dict(
        repos,
        **{
            "my-app-nextjs": bot_config.AppConfig(
                pipeline="my-app-nextjs-pipeline",
                repo="mitodl/my-app",
                branch="main",
                channel="C123",
                release_workflow=True,
            )
        },
    )
    state = await _seeded(app, shared, lookup)
    deployment_created_since.return_value = True
    lookup.return_value = [_closed_issue()]

    await bot._announce_stranded_approvals(app, shared, state)

    deployment_created_since.assert_not_awaited()
    app.client.chat_postMessage.assert_awaited_once()
    assert "`my-app`" in app.client.chat_postMessage.call_args.kwargs["text"]


async def test_an_issue_already_due_at_startup_is_not_announced(
    repos, stranded, monkeypatch
):
    lookup, _report, app = stranded
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC))
    lookup.return_value = [_closed_issue(closed_ago=timedelta(hours=3))]
    state = bot.ReleaseProgressState()

    await bot._announce_stranded_approvals(app, repos, state)
    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_an_issue_that_fell_due_during_a_restart_is_announced(
    repos, stranded, monkeypatch
):
    lookup, _report, app = stranded
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC))
    lookup.return_value = [_closed_issue(closed_ago=timedelta(minutes=50))]
    state = bot.ReleaseProgressState()

    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_awaited_once()


@pytest.mark.parametrize(
    "issue",
    [
        _closed_issue(title="Release my-app-nextjs 2026.9.5.1"),
        _closed_issue(title="[CONSUMED #22]Release my-app"),
        _closed_issue(closed_ago=timedelta(days=2)),
        dict(_closed_issue(), closed_at=None),
    ],
)
async def test_issues_that_are_not_live_approvals_are_ignored(repos, stranded, issue):
    """Another app's issue, a title-consumed one, one too old, or not closed."""
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [issue]

    await bot._announce_stranded_approvals(app, repos, state)

    app.client.chat_postMessage.assert_not_awaited()


async def test_a_failed_unconsumed_post_is_retried(repos, stranded):
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue()]
    app.client.chat_postMessage.side_effect = [RuntimeError("Slack is down"), None]

    assert not await bot._announce_stranded_approvals(app, repos, state)
    assert await bot._announce_stranded_approvals(app, repos, state)

    assert app.client.chat_postMessage.await_count == 2


@pytest.mark.parametrize(
    "failing", ["closed_release_issues", "deployment_created_since"]
)
async def test_a_failed_lookup_is_reported_not_raised(
    repos, stranded, monkeypatch, failing
):
    lookup, _report, app = stranded
    state = await _seeded(app, repos, lookup)
    lookup.return_value = [_closed_issue()]
    monkeypatch.setattr(
        bot.github, failing, AsyncMock(side_effect=RuntimeError("GitHub is down"))
    )

    assert not await bot._announce_stranded_approvals(app, repos, state)
    app.client.chat_postMessage.assert_not_awaited()


@pytest.mark.parametrize(
    ("labels", "shown", "hidden"),
    [
        (["ops:release"], "", "·"),
        (["release", "promote-ready"], "· ready to promote", "refused"),
        (["ops:release", "ops:promote-ready"], "· ready to promote", "refused"),
    ],
)
async def test_release_status_shows_the_issue_label_state(  # noqa: PLR0913
    repos, slack, monkeypatch, labels, shown, hidden
):
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(
            return_value=[
                {
                    "number": 1,
                    "title": "Release my-app 2026.9.5.1",
                    "url": "https://github.com/mitodl/my-app/issues/1",
                    "body": "## Release 2026.9.5.1\n- [x] **A** (#1) by a\n",
                    "labels": labels,
                }
            ]
        ),
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    await bot._cmd_release_status(
        repos, slack.ack, slack.respond, _command("my-app"), {}
    )

    assert shown in slack.said
    assert hidden not in slack.said


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["ops:consumed", "ops:refused"], " · ⛔ refused by Production"),
        (["ops:consumed", "ops:refused", "abandoned"], " · abandoned"),
        (["release", "ops:consumed"], " · taken by Production"),
        (["ops:release"], ""),
        ([], ""),
    ],
)
def test_release_state_suffix_follows_label_precedence(labels, expected):
    assert bot._release_state_suffix({"labels": labels}) == expected


# ---------------------------------------------------------------------------
# usage errors: a missing or mistyped app
# ---------------------------------------------------------------------------

# Every subcommand that requires an app. release-status and version take an
# optional one, so they are not here.
_PER_APP_COMMANDS = {
    "release": bot._cmd_release,
    "hotfix": bot._cmd_hotfix,
    "preview": bot._cmd_preview,
    "release-notes": bot._cmd_release_notes,
    "wait-for-checkboxes": bot._cmd_wait_for_checkboxes,
    "promote": bot._cmd_promote,
    "abandon": bot._cmd_abandon,
    "unblock": bot._cmd_unblock,
}


def test_every_subcommand_that_needs_an_app_is_covered():
    needs_app = {
        name for name, (arguments, _) in bot._SYNTAX.items() if "<app>" in arguments
    }
    assert needs_app == set(_PER_APP_COMMANDS)
    for name, handler in _PER_APP_COMMANDS.items():
        assert bot._SUBCOMMANDS[name] is handler


@pytest.mark.parametrize("subcommand", sorted(_PER_APP_COMMANDS))
async def test_a_command_without_an_app_shows_its_usage(subcommand, mixed_repos, slack):
    """It used to reply "Unknown app ``", naming no app and no syntax."""
    await _PER_APP_COMMANDS[subcommand](
        mixed_repos, slack.ack, slack.respond, _command(""), {}
    )

    said = slack.said
    assert said.startswith(f"`/doof {subcommand}` needs an app.")
    assert "Unknown app" not in said
    assert f"Usage: `{bot._syntax(subcommand)}`" in said
    # The example names an app the bot can drive, never a legacy one.
    assert f"e.g. `/doof {subcommand} my-app" in said
    assert "Apps: my-app\n" in said
    assert "Still on the legacy pipeline, released by Doof: legacy-app" in said


@pytest.mark.parametrize("subcommand", sorted(_PER_APP_COMMANDS))
async def test_a_mistyped_app_is_unknown_and_shows_usage(subcommand, repos, slack):
    await _PER_APP_COMMANDS[subcommand](
        repos, slack.ack, slack.respond, _command("my-ap"), {}
    )

    assert slack.said.startswith("Unknown app `my-ap`.")
    assert f"Usage: `{bot._syntax(subcommand)}`" in slack.said
    assert f"e.g. `/doof {subcommand} my-app" in slack.said


async def test_an_unknown_app_name_is_escaped(repos, slack):
    await bot._cmd_release(repos, slack.ack, slack.respond, _command("<!here>"), {})

    assert "Unknown app `&lt;!here&gt;`." in slack.said
    assert "<!here>" not in slack.said


async def test_usage_has_no_example_when_no_app_is_migrated(slack):
    legacy_only = {
        "legacy-app": bot_config.AppConfig(
            pipeline="legacy-app-pipeline", repo="mitodl/legacy-app", branch="main"
        )
    }
    await bot._cmd_release(legacy_only, slack.ack, slack.respond, _command(""), {})

    assert "Usage: `/doof release <app>`\n" in slack.said
    assert "e.g." not in slack.said
    assert "Apps: none yet" in slack.said


@pytest.mark.parametrize("text", ["release", "release nope", "release legacy-app"])
async def test_a_refused_command_replies_only_to_whoever_ran_it(
    text, mixed_repos, slack
):
    """/doof posts release state to the channel; a mistyped command is not that."""
    await bot._cmd_doof(mixed_repos, slack.ack, slack.respond, _command(text), {})

    assert slack.respond.call_args.kwargs["response_type"] == "ephemeral"


# ---------------------------------------------------------------------------
# who ran a command
# ---------------------------------------------------------------------------


async def test_a_command_announces_who_ran_it_before_doing_the_work(
    repos, slack, monkeypatch
):
    """Release state goes to the channel; whose release it is has to go too."""
    monkeypatch.setattr(
        bot.github,
        "release_preview",
        AsyncMock(
            return_value={
                "version": "2026.8.12.1",
                "since": "2026.8.3.1",
                "commits": [],
                "omitted": 0,
                "in_flight": None,
            }
        ),
    )

    await bot._cmd_doof(
        repos,
        slack.ack,
        slack.respond,
        _command("preview my-app"),
        {"user_id": "UDANA"},
    )

    announcement, *rest = slack.respond.call_args_list
    assert announcement.args[0] == "<@UDANA> requested `/doof preview my-app`"
    assert announcement.kwargs["response_type"] == "in_channel"
    # The announcement is an extra message, not a replacement for the answer.
    assert any("2026.8.12.1" in str(call.args[0]) for call in rest if call.args)


@pytest.mark.parametrize("text", ["help", "uptime", "nonsense"])
async def test_a_privately_answered_command_announces_nobody(text, repos, slack):
    """Only the person who ran these sees the reply, so naming them is noise."""
    await bot._cmd_doof(
        repos, slack.ack, slack.respond, _command(text), {"user_id": "UDANA"}
    )

    assert "requested" not in slack.said


async def test_a_refused_command_still_says_who_ran_it(mixed_repos, slack):
    """The announcement is posted before a handler can decide to refuse."""
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        _command("release legacy-app"),
        {"user_id": "UDANA"},
    )

    first = slack.respond.call_args_list[0]
    assert first.args[0] == "<@UDANA> requested `/doof release legacy-app`"
    # ...and the refusal itself still goes back only to them.
    assert slack.respond.call_args.kwargs["response_type"] == "ephemeral"


async def test_whoever_ran_a_command_can_come_from_the_slash_payload(
    mixed_repos, slack
):
    """Bolt fills `context`, but the raw payload names the user too."""
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        dict(_command("release nope"), user_id="UPAYLOAD"),
        {},
    )

    assert slack.respond.call_args_list[0].args[0].startswith("<@UPAYLOAD> requested")


async def test_nothing_is_announced_when_nothing_names_the_runner(mixed_repos, slack):
    """Half an announcement -- `<@> requested` -- is worse than none."""
    await bot._cmd_doof(
        mixed_repos, slack.ack, slack.respond, _command("release nope"), {}
    )

    assert "requested" not in slack.said


async def test_the_echoed_command_cannot_break_out_of_its_code_span(mixed_repos, slack):
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        _command("release `<!here>`"),
        {"user_id": "UDANA"},
    )

    announced = slack.respond.call_args_list[0].args[0]
    assert announced == "<@UDANA> requested `/doof release '&lt;!here&gt;'`"
    assert "<!here>" not in announced


async def test_the_announcement_names_the_command_slack_dispatched(mixed_repos, slack):
    """The echo follows the payload, so a renamed command stays accurate."""
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        {"command": "/doofenshmirtz", "text": "release nope"},
        {"user_id": "UDANA"},
    )

    assert (
        slack.respond.call_args_list[0].args[0]
        == "<@UDANA> requested `/doofenshmirtz release nope`"
    )


async def test_a_failed_announcement_does_not_take_the_command_down(slack):
    """Saying who ran a command is not worth losing the command over."""
    slack.respond.side_effect = RuntimeError("response_url unreachable")
    ack = bot._announcing(slack.ack, slack.respond, "<@UDANA> requested `/doof uptime`")

    await ack()

    slack.ack.assert_awaited_once()


async def test_a_very_long_command_is_cut_down_to_one_line(mixed_repos, slack):
    """It is announced before anything validates it, so anyone can type anything."""
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        _command("release " + "x" * 500),
        {"user_id": "UDANA"},
    )

    announced = slack.respond.call_args_list[0].args[0]
    assert announced.endswith("…`")
    assert len(announced) < 2 * bot._ECHO_LIMIT


async def test_cutting_the_echo_short_cannot_split_an_escape(mixed_repos, slack):
    await bot._cmd_doof(
        mixed_repos,
        slack.ack,
        slack.respond,
        _command("release " + "&" * 300),
        {"user_id": "UDANA"},
    )

    announced = slack.respond.call_args_list[0].args[0]
    assert "&amp;" in announced
    assert "&" not in announced.replace("&amp;", "")


async def test_acknowledging_twice_announces_once(slack):
    """A handler that acks again must not post the line a second time."""
    ack = bot._announcing(slack.ack, slack.respond, "<@UDANA> requested `/doof uptime`")

    await ack()
    await ack()

    assert slack.ack.await_count == 2
    assert slack.respond.await_count == 1


async def test_the_promote_button_reports_an_unknown_app_without_usage():
    """Its app comes from the bot's own message, so usage would mislead."""
    _, error = bot._resolve_app({}, "gone-app")

    assert error.startswith("Unknown app `gone-app`.")
    assert "Usage" not in error


# ---------------------------------------------------------------------------
# /doof help, /doof version, /doof uptime
# ---------------------------------------------------------------------------


async def test_help_is_a_subcommand_not_only_a_parse_failure(mixed_repos, slack):
    await bot._cmd_doof(mixed_repos, slack.ack, slack.respond, _command("help"), {})

    said = slack.said
    # The apps too, so <app> is not guesswork -- and a legacy one is flagged.
    assert "Apps: my-app" in said
    assert "Still on the legacy pipeline, released by Doof: legacy-app" in said
    for subcommand in ("release", "version", "uptime", "help"):
        assert f"/doof {subcommand}" in said
    # Every subcommand the dispatcher accepts is listed in the usage text.
    for subcommand in bot._SUBCOMMANDS:
        assert f"/doof {subcommand}" in bot._USAGE


@pytest.mark.parametrize("text", ["", "relase my-app"])
async def test_bare_or_unknown_doof_replies_exactly_as_help(text, mixed_repos, slack):
    await bot._cmd_doof(mixed_repos, slack.ack, slack.respond, _command("help"), {})
    help_acks = slack.ack.call_args_list
    help_calls = slack.respond.call_args_list
    slack.ack.reset_mock()
    slack.respond.reset_mock()

    await bot._cmd_doof(mixed_repos, slack.ack, slack.respond, _command(text), {})

    assert slack.ack.call_args_list == help_acks
    assert slack.respond.call_args_list == help_calls


def _live_deployment(version, sha, environment, url="", age=timedelta(hours=5)):
    return {
        "id": 1,
        "version": version,
        "sha": sha,
        "environment": environment,
        "deployed_at": datetime.now(tz=UTC) - age,
        "url": url,
    }


def _report(success=None, newer=None):
    return {"success": success, "newer": newer}


async def test_version_reports_production_and_rc(repos, slack, monkeypatch):
    reports = {
        "Production": _report(
            _live_deployment(
                "2026.10.8.1", "a" * 40, "Production", url="https://ci/builds/27"
            )
        ),
        "RC": _report(
            _live_deployment("2026.10.9.1", "b" * 40, "RC", age=timedelta(minutes=3))
        ),
    }

    async def _deployment_report(repo, environment):
        assert repo == "mitodl/my-app"
        return reports[environment]

    monkeypatch.setattr(bot.github, "deployment_report", _deployment_report)

    await bot._cmd_version(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert (
        "• Production: <https://ci/builds/27|2026.10.8.1> · "
        f"<https://github.com/mitodl/my-app/commit/{'a' * 40}|aaaaaaa> · "
        "deployed 5h ago"
    ) in said
    # No build link recorded: the version is shown bare.
    assert "• RC: 2026.10.9.1 · " in said
    assert "deployed 3m ago" in said
    assert said.index("Production") < said.index("RC")
    assert "newer" not in said


async def test_version_names_a_newer_deployment_that_did_not_succeed(
    repos, slack, monkeypatch
):
    """A job that deployed and then failed leaves RC running something newer."""
    newer = {
        "version": "2026.10.9.1",
        "sha": "c" * 40,
        "created_at": datetime.now(tz=UTC) - timedelta(minutes=20),
        "state": "failure",
    }

    async def _deployment_report(_repo, environment):
        if environment == "RC":
            return _report(_live_deployment("2026.10.8.1", "a" * 40, "RC"), newer)
        return _report(newer=dict(newer, state="no status"))

    monkeypatch.setattr(bot.github, "deployment_report", _deployment_report)

    await bot._cmd_version(repos, slack.ack, slack.respond, _command("my-app"), {})

    said = slack.said
    assert "• RC: 2026.10.8.1 · " in said
    assert (
        "↳ newer: 2026.10.9.1 · "
        f"<https://github.com/mitodl/my-app/commit/{'c' * 40}|ccccccc> started 20m"
        " ago, not successful (failure)"
    ) in said
    # Even with no success in the scanned window, the attempt is reported.
    assert "• Production: no successful deployment recorded" in said
    assert "not successful (no status)" in said


async def test_version_without_an_app_covers_every_migrated_app(
    mixed_repos, slack, monkeypatch
):
    """Legacy apps record no Deployments; they are named, not queried."""
    seen = []

    async def _deployment_report(repo, _environment):
        seen.append(repo)
        return _report()

    monkeypatch.setattr(bot.github, "deployment_report", _deployment_report)

    await bot._cmd_version(mixed_repos, slack.ack, slack.respond, _command(""), {})

    said = slack.said
    assert set(seen) == {"mitodl/my-app"}
    assert "*my-app*" in said
    assert "no successful deployment recorded" in said
    assert "Not shown -- the legacy pipeline records no deployments: legacy-app" in said


async def test_version_reports_one_environment_failing_without_hiding_the_other(
    repos, slack, monkeypatch
):
    async def _deployment_report(_repo, environment):
        if environment == "RC":
            msg = "GitHub is down"
            raise RuntimeError(msg)
        return _report(_live_deployment("2026.10.8.1", "a" * 40, "Production"))

    monkeypatch.setattr(bot.github, "deployment_report", _deployment_report)

    await bot._cmd_version(repos, slack.ack, slack.respond, _command("my-app"), {})

    assert "• Production: 2026.10.8.1" in slack.said
    assert "• RC: ⚠️ could not read its deployments" in slack.said


async def test_version_refuses_a_legacy_app(mixed_repos, slack, monkeypatch):
    report = AsyncMock()
    monkeypatch.setattr(bot.github, "deployment_report", report)

    await bot._cmd_version(
        mixed_repos, slack.ack, slack.respond, _command("legacy-app"), {}
    )

    report.assert_not_awaited()
    assert "legacy" in slack.said


async def test_help_and_uptime_reply_privately_release_state_does_not(
    repos, slack, monkeypatch
):
    monkeypatch.setattr(
        bot.github, "deployment_report", AsyncMock(return_value=_report())
    )
    for text in ("help", "uptime", "version my-app"):
        slack.respond.reset_mock()
        await bot._cmd_doof(repos, slack.ack, slack.respond, _command(text), {})
        kwargs = slack.respond.call_args.kwargs
        if text == "version my-app":
            assert kwargs.get("response_type") == "in_channel"
        else:
            assert "response_type" not in kwargs


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (timedelta(0), "0s"),
        (timedelta(seconds=42), "42s"),
        (timedelta(minutes=5, seconds=2), "5m 2s"),
        (timedelta(hours=2, minutes=5, seconds=9), "2h 5m"),
        (timedelta(days=3, hours=4, minutes=1), "3d 4h"),
        (timedelta(days=1, minutes=7), "1d 7m"),
        (timedelta(seconds=-5), "0s"),
    ],
)
def test_format_elapsed(elapsed, expected):
    assert bot._format_elapsed(elapsed) == expected


@pytest.fixture
def _clean_heartbeats():
    bot._poll_heartbeats.clear()
    yield
    bot._poll_heartbeats.clear()


@pytest.mark.usefixtures("_clean_heartbeats")
async def test_uptime_reports_process_age_and_each_poller(repos, slack, monkeypatch):
    now = datetime.now(tz=UTC)
    monkeypatch.setattr(bot, "_started_at", now - timedelta(days=2, hours=3))
    monkeypatch.setenv("HOSTNAME", "release-bot-production-abc")
    bot._poll_heartbeats["ready-to-promote"] = (now - timedelta(seconds=30), True)
    bot._poll_heartbeats["release-progress"] = (now - timedelta(minutes=1), False)

    await bot._cmd_uptime(repos, slack.ack, slack.respond, _command(""), {})

    said = slack.said
    assert "Up 2d 3h" in said
    assert "`release-bot-production-abc`" in said
    assert "ready-to-promote poller: last pass 30s ago" in said
    assert "release-progress poller: last pass 1m" in said
    assert "some of its calls failed; see the bot's logs" in said
    assert "overdue" not in said


@pytest.mark.usefixtures("_clean_heartbeats")
async def test_uptime_flags_a_wedged_poller(repos, slack, monkeypatch):
    """A loop stuck inside an await stops beating; say so."""
    # Freshly started, so the poller that has not beaten yet is not overdue.
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC))
    stale = datetime.now(tz=UTC) - timedelta(
        seconds=bot._READY_TO_PROMOTE_POLL_SECONDS * bot._POLL_OVERDUE_INTERVALS + 60
    )
    bot._poll_heartbeats["ready-to-promote"] = (stale, True)

    await bot._cmd_uptime(repos, slack.ack, slack.respond, _command(""), {})

    said = slack.said
    assert "ready-to-promote poller: last pass" in said
    assert "overdue (runs every 2m)" in said
    assert "release-progress poller: has not finished a pass yet" in said
    # Freshly started: not having finished a pass yet is not a fault.
    assert said.count("overdue") == 1


@pytest.mark.usefixtures("_clean_heartbeats")
async def test_uptime_flags_a_first_pass_that_never_finished(repos, slack, monkeypatch):
    """A first pass wedged inside an await never beats at all."""
    monkeypatch.setattr(bot, "_started_at", datetime.now(tz=UTC) - timedelta(days=3))

    await bot._cmd_uptime(repos, slack.ack, slack.respond, _command(""), {})

    said = slack.said
    assert "ready-to-promote poller: has not finished a pass yet ⚠️ overdue" in said
    assert "release-progress poller: has not finished a pass yet ⚠️ overdue" in said


@pytest.mark.usefixtures("_clean_heartbeats")
async def test_poll_loops_record_a_heartbeat_even_when_an_iteration_fails(
    repos, monkeypatch
):
    monkeypatch.setattr(
        bot, "_notify_ready_to_promote", AsyncMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(bot, "_announce_deployments", AsyncMock(return_value=True))
    monkeypatch.setattr(bot, "_announce_refusals", AsyncMock(return_value=True))
    monkeypatch.setattr(
        bot, "_announce_stranded_approvals", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(bot, "_nag_stuck_releases", AsyncMock(return_value=True))

    async def _stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.asyncio, "sleep", _stop)

    for loop in (bot._poll_ready_to_promote_loop, bot._poll_release_progress_loop):
        with pytest.raises(asyncio.CancelledError):
            await loop(MagicMock(), repos)

    assert bot._poll_heartbeats["ready-to-promote"][1] is False
    assert bot._poll_heartbeats["release-progress"][1] is True


@pytest.mark.usefixtures("_clean_heartbeats")
async def test_a_pass_whose_per_app_calls_all_failed_is_not_reported_healthy(
    repos, monkeypatch
):
    """Per-app failures are caught so one app cannot starve the rest.

    That is exactly why nothing raises when *every* call fails -- a revoked
    GitHub App key, GitHub down -- and the step's own result has to carry it.
    """
    monkeypatch.setattr(
        bot.github,
        "open_release_issues",
        AsyncMock(side_effect=RuntimeError("401 Bad credentials")),
    )
    monkeypatch.setattr(
        bot.github,
        "latest_successful_deployment",
        AsyncMock(side_effect=RuntimeError("401 Bad credentials")),
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(side_effect=RuntimeError("401 Bad credentials")),
    )

    async def _stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.asyncio, "sleep", _stop)

    for loop in (bot._poll_ready_to_promote_loop, bot._poll_release_progress_loop):
        with pytest.raises(asyncio.CancelledError):
            await loop(MagicMock(), repos)

    assert bot._poll_heartbeats["ready-to-promote"][1] is False
    assert bot._poll_heartbeats["release-progress"][1] is False


async def test_a_clean_pass_reports_success(repos, monkeypatch):
    monkeypatch.setattr(bot.github, "open_release_issues", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        bot.github, "latest_successful_deployment", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    state = bot.ReleaseProgressState()

    assert await bot._notify_ready_to_promote(MagicMock(), repos) is True
    assert await bot._announce_deployments(MagicMock(), repos, state) is True
    assert await bot._nag_stuck_releases(MagicMock(), repos, state) is True


class _FakeSlackError(Exception):
    """Stand-in for slack_sdk's SlackApiError, which isn't installed here."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"error": code}


class _FakeLookupClient:
    """Records email lookups so a test can prove none was needed."""

    def __init__(self):
        self.lookups: list[str] = []

    async def users_lookupByEmail(self, email):  # noqa: N802
        self.lookups.append(email)
        raise _FakeSlackError(_NOT_FOUND)


async def test_create_app_installs_the_slack_user_overrides(monkeypatch):
    """The boot wiring, not the resolver, is what makes the overrides real.

    Every slack_users test calls `configure_overrides` itself, so the resolver
    can be entirely correct while nothing in the running bot ever loads the
    list -- which is exactly how this shipped broken the first time. Drive
    `create_app()` and assert the environment reached the module.
    """
    # Fresh dicts that monkeypatch puts back, so this test cannot leak an
    # override or a cached mention into the rest of the suite.
    monkeypatch.setattr(slack_users, "_overrides", {})
    monkeypatch.setattr(slack_users, "_cache", {})
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv(
        "REPOS_CONFIG",
        '{"my-app": {"pipeline": "my-app-pipeline", "repo": "mitodl/my-app",'
        ' "branch": "main", "release_workflow": true}}',
    )
    monkeypatch.setenv("LIBRARIES_CONFIG", "{}")
    monkeypatch.setenv("UNPUBLISHABLE_LIBRARIES", "{}")
    monkeypatch.setenv("SLACK_USER_OVERRIDES", '{"octocat": "UTESTUSER1"}')

    bot.create_app()

    client = _FakeLookupClient()
    assert (
        await slack_users.mention(client, "octocat@users.noreply.github.com")
        == "<@UTESTUSER1>"
    )
    assert client.lookups == []


async def test_main_reports_unusable_overrides_at_boot(mixed_repos, monkeypatch):
    """A stale id in the list fails exactly like the bug the list fixes.

    Same reasoning as the channel check above: the report being correct proves
    nothing if `main()` never calls it.
    """
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    checked = AsyncMock(return_value=[])
    monkeypatch.setattr(bot, "create_app", lambda: (MagicMock(), mixed_repos))
    monkeypatch.setattr(bot, "_report_unreachable_channels", AsyncMock())
    monkeypatch.setattr(slack_users, "unusable_overrides", checked)

    async def _loop(_app, _repos):
        return

    monkeypatch.setattr(bot, "_poll_ready_to_promote_loop", _loop)
    monkeypatch.setattr(bot, "_poll_release_progress_loop", _loop)
    handler = MagicMock()
    handler.start_async = AsyncMock()
    monkeypatch.setattr(bot, "AsyncSocketModeHandler", MagicMock(return_value=handler))

    await bot.main()
    await asyncio.sleep(0)

    checked.assert_awaited_once()


# ---------------------------------------------------------------------------
# Job names from the registry (tag-only releases)
# ---------------------------------------------------------------------------


@pytest.fixture
def tag_repos():
    """Return a tag-only app, whose pipeline names its jobs differently."""
    return {
        "my-theme": bot_config.AppConfig(
            pipeline="my-theme-pipeline",
            repo="mitodl/my-theme",
            branch="main",
            channel="C789",
            release_workflow=True,
            release_job="cut-my-theme-release",
            qa_job="deploy-my-theme-rc",
            production_job="promote-my-theme-production",
            abandon_job="abandon-my-theme-release",
        )
    }


def test_job_names_default_to_the_k8s_pipeline(repos):
    cfg = repos["my-app"]
    assert bot_config.job_name("my-app", cfg, "release_job") == (
        "build-my-app-release-image"
    )
    assert bot_config.job_name("my-app", cfg, "qa_job") == (
        "deploy-ol-application-my-app-qa"
    )
    assert bot_config.job_name("my-app", cfg, "production_job") == (
        "deploy-ol-application-my-app-production"
    )
    assert bot_config.job_name("my-app", cfg, "abandon_job") == "abandon-my-app-release"


async def test_release_triggers_the_configured_release_job(
    tag_repos, slack, monkeypatch
):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )

    await bot._cmd_release(
        tag_repos, slack.ack, slack.respond, _command("my-theme"), {}
    )

    assert calls == [("trigger", "my-theme-pipeline", "cut-my-theme-release")]
    bot.concourse.active_build_url.assert_awaited_once_with(
        "my-theme-pipeline", "cut-my-theme-release"
    )


async def test_abandon_triggers_the_configured_abandon_job(
    tag_repos, slack, monkeypatch
):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        bot.github, "cancel_hotfix_requests", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(return_value=_in_flight("2026.9.9.1", timedelta(days=1))),
    )
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(side_effect=_record_trigger(calls))
    )

    await bot._cmd_abandon(
        tag_repos, slack.ack, slack.respond, _command("my-theme"), {}
    )

    assert calls == [("trigger", "my-theme-pipeline", "abandon-my-theme-release")]


def test_production_link_names_the_configured_production_job(tag_repos):
    url = bot._production_job_url("my-theme", tag_repos["my-theme"])
    assert url.endswith("/pipelines/my-theme-pipeline/jobs/promote-my-theme-production")


# ---------------------------------------------------------------------------
# Reporting a release build that does not succeed
# ---------------------------------------------------------------------------

_BUILD_URL = "https://cicd.example/builds/42"


def _slack_unreachable() -> AsyncMock:
    """Return a `respond` that raises, as Bolt's does when Slack is unreachable."""
    return AsyncMock(side_effect=OSError("Slack is unreachable"))


async def test_release_watches_its_build_even_if_the_reply_fails(
    repos, slack, monkeypatch, release_build_watch
):
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(return_value=_BUILD_URL)
    )

    with pytest.raises(OSError, match="unreachable"):
        await bot._cmd_release(
            repos,
            slack.ack,
            _slack_unreachable(),
            _command("my-app"),
            {"user_id": "UDANA"},
        )

    release_build_watch.assert_called_once_with(
        "my-app", repos["my-app"], _BUILD_URL, requester="UDANA"
    )


@pytest.mark.usefixtures("hotfix_api")
async def test_hotfix_watches_its_build_even_if_the_reply_fails(
    repos, slack, release_build_watch
):
    with pytest.raises(OSError, match="unreachable"):
        await bot._cmd_hotfix(
            repos,
            slack.ack,
            _slack_unreachable(),
            _command("my-app aaaaaaa"),
            {"user_id": "UDANA"},
        )

    release_build_watch.assert_called_once_with(
        "my-app",
        repos["my-app"],
        "http://build/1",
        requester="UDANA",
        hotfix_shas=[_SHA],
    )


def test_a_build_watch_runs_in_the_background(repos, monkeypatch):
    started: list[object] = []

    def _capture(coro):
        started.append(coro.cr_code.co_name)
        coro.close()

    monkeypatch.setattr(bot.asyncio, "create_task", _capture)

    _start_release_build_watch("my-app", repos["my-app"], _BUILD_URL, requester=None)

    assert started == ["_watch_release_build"]


def _build_statuses(monkeypatch, *statuses):
    """Make the build report *statuses* in turn, raising any exception given."""
    queue = list(statuses)

    async def _status(build_id):
        assert build_id == 42
        status = queue.pop(0)
        if isinstance(status, Exception):
            raise status
        return status

    monkeypatch.setattr(bot.concourse, "build_status", _status)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())


async def _watch(repos, hotfix_shas=None, *, abandon_version=None):
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()
    await bot._watch_release_build(
        app,
        "my-app",
        repos["my-app"],
        _BUILD_URL,
        "C123",
        requester="UDANA",
        hotfix_shas=hotfix_shas,
        abandon_version=abandon_version,
    )
    return app.client.chat_postMessage


_ABANDONED_ISSUE_URL = "https://github.com/mitodl/my-app/issues/170"


def _abandon_issue(state: str, labels: list[str]) -> dict[str, object]:
    return {
        "number": 170,
        "url": _ABANDONED_ISSUE_URL,
        "title": "Release my-app 2026.8.3.1",
        "body": "## Release 2026.8.3.1",
        "labels": labels,
        "state": state,
    }


_NEWER_IN_FLIGHT = {
    "version": "2026.8.4.1",
    "branch": "releases/2026.8.4.1",
    "url": "https://github.com/mitodl/my-app/tree/releases/2026.8.4.1",
}


async def _watch_failed_abandon(
    repos, monkeypatch, *, in_flight, issue=None, target_in_flight=None
):
    """Fail an abandon build of 2026.8.3.1 and return the posted text.

    *target_in_flight* defaults to whether *in_flight* is that release.
    """
    if target_in_flight is None:
        target_in_flight = bool(in_flight) and in_flight["version"] == "2026.8.3.1"
    _build_statuses(monkeypatch, "started", "failed")
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=in_flight)
    )
    monkeypatch.setattr(
        bot.github, "release_branch_exists", AsyncMock(return_value=target_in_flight)
    )
    lookup = AsyncMock(return_value=issue)
    monkeypatch.setattr(bot.github, "release_issue_for_version", lookup)
    post = await _watch(repos, abandon_version="2026.8.3.1")
    return post.call_args.kwargs["text"], lookup


async def test_a_failed_abandon_build_says_the_release_is_still_in_flight(
    repos, monkeypatch
):
    text, lookup = await _watch_failed_abandon(repos, monkeypatch, in_flight=_IN_FLIGHT)

    assert text.splitlines()[0] == (
        f"❌ <@UDANA> `my-app` abandon build of 2026.8.3.1 failed: {_BUILD_URL}"
    )
    assert "still in flight, so nothing was abandoned" in text
    assert "To try again: `/doof abandon my-app`" in text
    assert "supersede" not in text
    lookup.assert_not_called()


async def test_a_failed_abandon_never_suggests_cancelling_a_newer_release(
    repos, monkeypatch
):
    """`/doof abandon` cancels the newest release, which is not the target."""
    text, _ = await _watch_failed_abandon(
        repos, monkeypatch, in_flight=_NEWER_IN_FLIGHT, target_in_flight=True
    )

    assert "2026.8.3.1 is still in flight, so nothing was abandoned" in text
    assert "would cancel that one, not 2026.8.3.1" in text
    assert "To try again" not in text


async def test_a_newer_release_does_not_hide_the_targets_open_issue(repos, monkeypatch):
    """The build deleted the target, its issue put failed, then B was cut."""
    text, lookup = await _watch_failed_abandon(
        repos,
        monkeypatch,
        in_flight=_NEWER_IN_FLIGHT,
        issue=_abandon_issue("open", ["ops:release"]),
    )

    lookup.assert_awaited_once_with("mitodl/my-app", "2026.8.3.1")
    assert f"<{_ABANDONED_ISSUE_URL}|#170> is still open" in text
    assert "label it `ops:abandoned` and close it" in text
    assert "2026.8.4.1" in text
    assert "did not touch it" in text
    assert "/doof abandon" not in text


async def test_an_abandoned_issue_left_open_is_reported_as_open(repos, monkeypatch):
    """Labelled but not closed: nothing ships, but nobody closes it either."""
    text, _ = await _watch_failed_abandon(
        repos,
        monkeypatch,
        in_flight=None,
        issue=_abandon_issue("open", ["ops:release", "ops:abandoned"]),
    )

    assert "labelled `ops:abandoned` but still open: close it" in text
    assert "nothing left to do" not in text


async def test_an_abandon_that_failed_after_deleting_names_the_open_issue(
    repos, monkeypatch
):
    """The release put succeeded and the issue put did not.

    The branch and tag are gone, the issue is open and unlabelled, and closing
    it would start a Production deploy of a release that no longer exists.
    """
    text, lookup = await _watch_failed_abandon(
        repos,
        monkeypatch,
        in_flight=None,
        issue=_abandon_issue("open", ["ops:release"]),
    )

    lookup.assert_awaited_once_with("mitodl/my-app", "2026.8.3.1")
    assert f"<{_ABANDONED_ISSUE_URL}|#170> is still open" in text
    assert "label it `ops:abandoned` and close it" in text
    assert "finished or abandoned another way" not in text


async def test_an_abandon_that_failed_after_retiring_the_issue_needs_nothing(
    repos, monkeypatch
):
    text, _ = await _watch_failed_abandon(
        repos,
        monkeypatch,
        in_flight=None,
        issue=_abandon_issue("closed", ["ops:release", "ops:abandoned"]),
    )

    assert "nothing left to do" in text
    assert "label it" not in text


@pytest.mark.parametrize(
    "issue",
    [None, _abandon_issue("closed", ["ops:release", "ops:consumed"])],
    ids=["no issue", "consumed"],
)
async def test_a_failed_abandon_of_a_release_gone_another_way_says_so(
    repos, monkeypatch, issue
):
    text, _ = await _watch_failed_abandon(
        repos, monkeypatch, in_flight=None, issue=issue
    )

    assert "finished or abandoned another way" in text
    assert "label it" not in text
    assert "/doof release" not in text


async def test_a_failed_abandon_that_cannot_check_in_flight_never_suggests_a_retry(
    repos, monkeypatch
):
    """`/doof abandon` cancels the newest release, which may not be the target."""
    _build_statuses(monkeypatch, "failed")
    monkeypatch.setattr(
        bot.github,
        "release_branch_exists",
        AsyncMock(side_effect=RuntimeError("api down")),
    )
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    post = await _watch(repos, abandon_version="2026.8.3.1")
    text = post.call_args.kwargs["text"]

    assert "abandon build of 2026.8.3.1 failed" in text
    assert "`/doof release-status my-app`" in text
    assert "`/doof abandon my-app`" not in text
    assert "label it `ops:abandoned` and close it" in text


async def test_a_failed_abandon_whose_issue_cannot_be_read_says_to_check_it(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "errored")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    monkeypatch.setattr(
        bot.github, "release_branch_exists", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        bot.github,
        "release_issue_for_version",
        AsyncMock(side_effect=RuntimeError("api down")),
    )

    post = await _watch(repos, abandon_version="2026.8.3.1")
    text = post.call_args.kwargs["text"]

    assert "abandon build of 2026.8.3.1 errored" in text
    assert "could not be checked" in text
    assert "label it `ops:abandoned` and close it" in text


async def test_a_successful_abandon_build_posts_nothing(repos, monkeypatch):
    _build_statuses(monkeypatch, "pending", "succeeded")

    (await _watch(repos, abandon_version="2026.8.3.1")).assert_not_awaited()


async def test_a_failed_release_build_says_how_to_supersede_what_it_cut(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "pending", "started", "failed")
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_IN_FLIGHT)
    )

    post = await _watch(repos)

    post.assert_awaited_once()
    assert post.call_args.kwargs["channel"] == "C123"
    text = post.call_args.kwargs["text"]
    assert text.splitlines()[0] == (
        f"❌ <@UDANA> `my-app` release build failed: {_BUILD_URL}"
    )
    assert "`/doof release my-app supersede 2026.8.3.1`" in text
    assert "`/doof abandon my-app`" in text
    assert "Concourse" not in text


async def test_a_release_build_that_failed_before_the_cut_says_release_again(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "errored")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    text = (await _watch(repos)).call_args.kwargs["text"]

    assert "release build errored" in text
    assert "To try again: `/doof release my-app`" in text
    assert "supersede" not in text


async def test_a_failed_hotfix_build_says_abandon_then_hotfix_again(repos, monkeypatch):
    """Superseding would cut the tracked branch, not the hotfix."""
    _build_statuses(monkeypatch, "aborted")
    monkeypatch.setattr(
        bot.github, "in_flight_release", AsyncMock(return_value=_IN_FLIGHT)
    )

    text = (await _watch(repos, hotfix_shas=[_SHA])).call_args.kwargs["text"]

    assert "hotfix build of `aaaaaaa` was aborted" in text
    assert (
        "`/doof abandon my-app`, and once that build finishes, "
        "`/doof hotfix my-app aaaaaaa`"
    ) in text
    assert "supersede" not in text


async def test_a_hotfix_build_that_failed_before_the_cut_says_hotfix_again(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "failed")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    text = (await _watch(repos, hotfix_shas=[_SHA])).call_args.kwargs["text"]

    assert "To try again: `/doof hotfix my-app aaaaaaa`" in text
    assert "/doof release" not in text


async def test_a_successful_release_build_posts_nothing(repos, monkeypatch):
    _build_statuses(monkeypatch, "started", "succeeded")

    post = await _watch(repos)

    post.assert_not_awaited()


async def test_a_build_watch_survives_a_failed_status_poll(repos, monkeypatch):
    _build_statuses(monkeypatch, RuntimeError("Concourse is down"), "failed")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))

    post = await _watch(repos)

    post.assert_awaited_once()


async def test_a_failure_report_that_slack_rejects_is_retried(repos, monkeypatch):
    _build_statuses(monkeypatch, "failed", "failed")
    monkeypatch.setattr(bot.github, "in_flight_release", AsyncMock(return_value=None))
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock(side_effect=[RuntimeError("Slack"), None])

    await bot._watch_release_build(
        app, "my-app", repos["my-app"], _BUILD_URL, "C123", requester=None
    )

    assert app.client.chat_postMessage.await_count == 2


async def test_a_failure_report_survives_not_knowing_what_is_in_flight(
    repos, monkeypatch
):
    _build_statuses(monkeypatch, "failed")
    monkeypatch.setattr(
        bot.github,
        "in_flight_release",
        AsyncMock(side_effect=RuntimeError("GitHub is down")),
    )

    text = (await _watch(repos)).call_args.kwargs["text"]

    assert "release build failed" in text
    assert "To try again: `/doof release my-app`, which says if" in text


# ---------------------------------------------------------------------------
# promote refuses an unchecked checklist, unless overridden
# ---------------------------------------------------------------------------

_UNCHECKED_BODY = (
    "## Release 2026.9.5.1\n\n"
    "- [x] **A** (#1) by alice@example.com\n"
    "- [ ] **B** (#2) by bob@example.com\n"
)


@pytest.fixture
def checklist_api(monkeypatch):
    """Stub the calls behind `/doof promote`, with one box left unchecked."""
    api = MagicMock()
    api.open_release_issues = AsyncMock(
        return_value=[
            {
                "number": 7,
                "title": "Release my-app",
                "url": "http://issue/7",
                "body": _UNCHECKED_BODY,
                "labels": ["ops:release"],
            }
        ]
    )
    api.close_release_issue = AsyncMock()
    api.override_and_close = AsyncMock()
    for name in ("open_release_issues", "close_release_issue", "override_and_close"):
        monkeypatch.setattr(bot.github, name, getattr(api, name))
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        slack_users, "format_authors", AsyncMock(return_value="<@UBOB>")
    )
    monkeypatch.setattr(bot.slack_channels, "resolve", AsyncMock(return_value="C123"))
    app = MagicMock()
    app.client = AsyncMock()
    monkeypatch.setattr(bot, "_slack_app", app)
    api.slack_client = app.client
    return api


async def test_promote_refuses_unchecked_boxes_and_names_who(
    repos, slack, checklist_api
):
    """Production would refuse the close, so the bot refuses it first."""
    await bot._cmd_promote(repos, slack.ack, slack.respond, _command("my-app"), _ctx())

    checklist_api.close_release_issue.assert_not_awaited()
    checklist_api.override_and_close.assert_not_awaited()
    assert "1 box(es)" in slack.said
    assert "waiting on <@UBOB>" in slack.said
    assert "/doof promote my-app override <reason>" in slack.said


async def test_promote_override_closes_with_the_label_and_records_why(
    repos, slack, checklist_api
):
    """The override closes through the path that labels first, never a bare close."""
    command = dict(
        _command("my-app override prod is down @mitodl/everyone"),
        channel_id="CELSEWHERE",
    )

    await bot._cmd_promote(repos, slack.ack, slack.respond, command, _ctx())

    checklist_api.close_release_issue.assert_not_awaited()
    repo, number, comment = checklist_api.override_and_close.call_args.args
    assert (repo, number) == ("mitodl/my-app", 7)
    # GitHub shows a Slack <@U…> as raw text, so the comment names the person.
    bot.slack_users.display_name.assert_awaited_once_with(ANY, "U1")
    assert "Promoted to Production by Test User" in comment
    assert "<@" not in comment
    # In an indented code block, so the @mention notifies nobody on GitHub.
    assert "\n\n    prod is down @mitodl/everyone\n" in comment
    assert "- [ ] **B** (#2) by bob@example.com" in comment
    assert "skipping the checklist" in slack.said
    # Run from another channel, so the app's channel hears about it too.
    post = checklist_api.slack_client.chat_postMessage.call_args.kwargs
    assert post["channel"] == "C123"
    assert "prod is down" in post["text"]


async def test_promote_override_that_fails_announces_nothing(
    repos, slack, checklist_api
):
    """A label that did not stick must not read as a release on its way."""
    checklist_api.override_and_close.side_effect = RuntimeError("did not stick")
    command = dict(_command("my-app override hotfix"), channel_id="CELSEWHERE")

    await bot._cmd_promote(repos, slack.ack, slack.respond, command, _ctx())

    assert "Failed to promote" in slack.said
    assert "skipping the checklist" not in slack.said
    checklist_api.slack_client.chat_postMessage.assert_not_awaited()


async def test_promote_override_is_not_posted_twice_in_the_apps_channel(
    repos, slack, checklist_api
):
    command = dict(_command("my-app override hotfix"), channel_id="C123")

    await bot._cmd_promote(repos, slack.ack, slack.respond, command, _ctx())

    checklist_api.override_and_close.assert_awaited_once()
    checklist_api.slack_client.chat_postMessage.assert_not_awaited()


@pytest.mark.parametrize("text", ["my-app override", "my-app now", "my-app overide x"])
async def test_promote_refuses_a_malformed_override(repos, slack, checklist_api, text):
    """An override needs the word and a reason; anything else is a typo."""
    await bot._cmd_promote(repos, slack.ack, slack.respond, _command(text), _ctx())

    checklist_api.close_release_issue.assert_not_awaited()
    assert "Usage: `/doof promote <app> [override <reason>]`" in slack.said


async def test_promote_passes_an_issue_with_no_checklist(repos, slack, checklist_api):
    """An infrastructure-only release has no boxes to check."""
    checklist_api.open_release_issues.return_value[0]["body"] = "## Release x\n"

    await bot._cmd_promote(repos, slack.ack, slack.respond, _command("my-app"), _ctx())

    checklist_api.close_release_issue.assert_awaited_once()
    checklist_api.override_and_close.assert_not_awaited()


async def test_promote_button_rechecks_the_checklist_on_click(repos, checklist_api):
    """A box unchecked after the button was posted makes the click a refusal."""
    say = AsyncMock()
    client = AsyncMock()

    await bot._handle_promote_button(repos, AsyncMock(), _promote_body(), say, client)

    checklist_api.close_release_issue.assert_not_awaited()
    # Left clickable: checking the box and clicking again is the retry.
    client.chat_update.assert_not_awaited()
    assert "1 box(es)" in str(say.call_args.args[0])


def _ctx():
    return {"user_id": "U1"}


def _stuck_result(now: datetime | None = None):
    # A test that pins bot._now must pass the same instant, or the reported
    # age drifts with the wall clock.
    assigned_at = (now or datetime.now(tz=UTC)) - timedelta(9)
    pr = bot.security_fix_owners.FixPR("mitodl/repo", 4, "fix", "https://x/4", ("al",))
    return bot.security_fix_owners.RepoResult(
        "mitodl/repo",
        follow_ups=[bot.security_fix_owners.FollowUp(pr, assigned_at)],
    )


async def test_security_follow_ups_are_only_logged_in_a_dry_run(monkeypatch, caplog):
    post = MagicMock()
    monkeypatch.setattr(bot.security_fix_owners, "post_discussion_comment", post)
    settings = bot.security_fix_owners.Settings()

    with caplog.at_level("INFO"):
        ok = await bot._post_security_follow_ups([_stuck_result()], settings)

    assert ok is True
    post.assert_not_called()
    assert "repo#4" in caplog.text


async def test_security_follow_ups_comment_once_on_todays_standup(monkeypatch):
    post = MagicMock(return_value="https://github.com/mitodl/hq/discussions/1#c")
    monkeypatch.setattr(bot.security_fix_owners, "post_discussion_comment", post)
    now = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
    monkeypatch.setattr(bot, "_now", lambda: now)
    settings = bot.security_fix_owners.Settings(post=True)

    assert await bot._post_security_follow_ups([_stuck_result(now)], settings) is True

    ((text, day, passed),) = [c.args for c in post.call_args_list]
    assert "**al** (1)" in text
    assert "(no backup), assigned 9 days ago" in text
    assert "@al" not in text
    # 14:30 UTC is 09:30 in New York: that day's standup post.
    assert day == date(2026, 12, 15)
    assert passed is settings


async def test_security_follow_ups_post_nothing_when_nothing_is_stuck(monkeypatch):
    post = MagicMock()
    monkeypatch.setattr(bot.security_fix_owners, "post_discussion_comment", post)
    settings = bot.security_fix_owners.Settings(post=True)
    results = [bot.security_fix_owners.RepoResult("mitodl/repo")]

    assert await bot._post_security_follow_ups(results, settings) is True
    post.assert_not_called()


@pytest.mark.usefixtures("health")
async def test_security_fix_owners_pass_is_unhealthy_when_a_post_fails(monkeypatch):
    monkeypatch.setattr(
        bot.security_fix_owners,
        "post_discussion_comment",
        MagicMock(side_effect=LookupError("no Check-ins discussion")),
    )
    monkeypatch.setattr(
        bot.security_fix_owners, "run_sync", lambda *_: [_stuck_result()]
    )
    settings = bot.security_fix_owners.Settings(post=True)

    assert await bot._run_security_fix_owners(["mitodl/repo"], settings) is False


@pytest.mark.usefixtures("health")
async def test_security_fix_owners_pass_is_unhealthy_when_alerts_fail(monkeypatch):
    result = bot.security_fix_owners.RepoResult(
        "mitodl/repo", follow_up_error="alerts: 403"
    )
    monkeypatch.setattr(bot.security_fix_owners, "run_sync", lambda *_: [result])
    settings = bot.security_fix_owners.Settings()

    assert await bot._run_security_fix_owners(["mitodl/repo"], settings) is False


@pytest.fixture
def health(monkeypatch):
    """Pin the day to a Monday and record health checks instead of reading GitHub."""
    monday = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(bot, "_now", lambda: monday)
    calls = []

    def run_sync(repos, stale_days):
        calls.append((list(repos), stale_days))
        return [
            bot.renovate_health.HealthResult("mitodl/a", ["no Dependency Dashboard"])
        ]

    monkeypatch.setattr(bot.renovate_health, "run_sync", run_sync)
    return calls


async def test_renovate_health_runs_only_on_its_weekday(health):
    settings = bot.security_fix_owners.Settings(health_weekday=3)  # Thursday

    assert await bot._run_renovate_health(["mitodl/a"], settings) is True
    assert health == []


async def test_renovate_health_logs_in_a_dry_run(health, caplog):
    # The standup comment's switch doesn't turn on the health post.
    settings = bot.security_fix_owners.Settings(post=True)

    with caplog.at_level("INFO"):
        assert await bot._run_renovate_health(["mitodl/a"], settings) is True

    assert health == [(["mitodl/a"], 8)]
    assert "Renovate health (not posted): • a: no Dependency Dashboard" in caplog.text


@pytest.mark.usefixtures("health")
async def test_renovate_health_posts_and_reports_unreadable_repos(monkeypatch):
    client = MagicMock()
    client.chat_postMessage = AsyncMock()
    monkeypatch.setattr(bot, "_slack_app", MagicMock(client=client))
    resolve = AsyncMock(return_value="C9")
    monkeypatch.setattr(bot.slack_channels, "resolve", resolve)
    monkeypatch.setattr(
        bot.renovate_health,
        "run_sync",
        lambda *_: [bot.renovate_health.HealthResult("mitodl/a", error="403")],
    )
    settings = bot.security_fix_owners.Settings(health_post=True)

    assert await bot._run_renovate_health(["mitodl/a"], settings) is False
    (call,) = client.chat_postMessage.await_args_list
    assert "couldn't check it (403)" in call.kwargs["text"]
    resolve.assert_awaited_once_with(ANY, "devops-warnings")


# ---------------------------------------------------------------------------
# release blocks
# ---------------------------------------------------------------------------


def _friday(monkeypatch):
    monkeypatch.setattr(bot.blocks, "today", lambda: date(2026, 12, 11))


def _block_issue(*, unchecked=False):
    box = "- [ ] item" if unchecked else "- [x] item"
    return {
        "number": 7,
        "title": "Release my-app",
        "url": "http://issue/7",
        "body": f"## Release 2026.9.5.1\n{box}",
    }


@pytest.fixture
def promotable(monkeypatch):
    """Provide an open, fully checked release issue, recording the close."""
    close = AsyncMock()
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_block_issue()])
    )
    monkeypatch.setattr(bot.github, "close_release_issue", close)
    monkeypatch.setattr(bot, "_nudge_release_gate", AsyncMock(return_value="ok"))
    return close


async def test_block_and_unblock(repos, slack, release_block_store):
    ctx = {"user_id": "U1"}
    await bot._cmd_block(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app until 2026-12-20 waiting on other app"),
        ctx,
    )
    assert "my-app" in release_block_store
    assert "waiting on other app" in slack.said
    assert "2026-12-20" in slack.said
    await bot._cmd_unblock(repos, slack.ack, slack.respond, _command("my-app"), ctx)
    assert release_block_store == {}


async def test_block_rejects_bad_date_and_unknown_app(
    repos, slack, release_block_store
):
    await bot._cmd_block(
        repos, slack.ack, slack.respond, _command("my-app until soon"), {}
    )
    await bot._cmd_block(repos, slack.ack, slack.respond, _command("nope"), {})
    await bot._cmd_block(
        repos, slack.ack, slack.respond, _command("my-app until 2020-01-01"), {}
    )
    assert release_block_store == {}


async def test_block_lists_blocks_and_friday(repos, slack, monkeypatch):
    await bot._cmd_block(repos, slack.ack, slack.respond, _command("my-app why"), {})
    _friday(monkeypatch)
    slack.respond.reset_mock()
    await bot._cmd_block(repos, slack.ack, slack.respond, _command(""), {})
    assert "my-app" in slack.said
    assert "All apps" in slack.said


async def test_promote_refused_when_blocked(repos, slack, promotable):
    await bot._cmd_block(repos, slack.ack, slack.respond, _command("my-app hold"), {})
    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )
    assert "blocked" in slack.said
    promotable.assert_not_called()


async def test_promote_refused_on_friday_and_overridden(
    repos, slack, promotable, monkeypatch
):
    _friday(monkeypatch)
    ctx = {"user_id": "U1"}
    await bot._cmd_promote(repos, slack.ack, slack.respond, _command("my-app"), ctx)
    promotable.assert_not_called()
    await bot._cmd_promote(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app override-block nope"),
        ctx,
    )
    promotable.assert_not_called()
    await bot._cmd_promote(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app override-block I'm sure"),
        ctx,
    )
    promotable.assert_awaited_once()
    assert "release block" in promotable.await_args.kwargs["comment"]


async def test_expired_block_does_not_block(repos, slack, promotable):
    await bot._cmd_block(
        repos, slack.ack, slack.respond, _command("my-app until 2026-12-09"), {}
    )
    bot.blocks.today = lambda: date(2026, 12, 10)
    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )
    promotable.assert_awaited_once()


async def test_release_still_starts_when_blocked(repos, slack, monkeypatch):
    monkeypatch.setattr(bot.concourse, "check_resource", AsyncMock())
    monkeypatch.setattr(
        bot.concourse, "trigger_job", AsyncMock(return_value="http://build/1")
    )
    monkeypatch.setattr(
        bot, "_guard_release_start", AsyncMock(return_value=(True, None))
    )
    await bot._cmd_block(repos, slack.ack, slack.respond, _command("my-app hold"), {})
    slack.respond.reset_mock()
    await bot._cmd_release(repos, slack.ack, slack.respond, _command("my-app"), {})
    assert "Release triggered" in slack.said
    assert "blocked" in slack.said


async def test_button_opens_modal_when_blocked(repos, promotable):
    await bot._cmd_block(repos, AsyncMock(), AsyncMock(), _command("my-app hold"), {})
    client, say = AsyncMock(), AsyncMock()
    body = dict(_promote_body(), trigger_id="T1")
    await bot._handle_promote_button(repos, AsyncMock(), body, say, client)
    client.views_open.assert_awaited_once()
    assert client.views_open.await_args.kwargs["view"]["callback_id"] == (
        "promote_block_override"
    )
    promotable.assert_not_called()


def _view(phrase, body=None):
    meta = json_dumps_meta(body or _promote_body())
    return {
        "private_metadata": meta,
        "state": {"values": {"override_phrase": {"phrase": {"value": phrase}}}},
    }


def json_dumps_meta(body):
    return json.dumps(
        {
            "value": body["actions"][0]["value"],
            "channel": "C123",
            "ts": _PROMOTE_TS,
            "blocks": [],
        }
    )


async def test_modal_wrong_phrase_errors(repos, promotable):
    ack = AsyncMock()
    await bot._handle_block_override(
        repos, ack, {"user": {"id": "U1"}}, AsyncMock(), _view("sure")
    )
    assert ack.await_args is not None
    assert ack.await_args.kwargs["response_action"] == "errors"
    promotable.assert_not_called()


async def test_modal_right_phrase_promotes(repos, promotable, release_block_store):
    await bot._cmd_block(repos, AsyncMock(), AsyncMock(), _command("my-app hold"), {})
    shown = bot.blocks.decode("my-app", release_block_store["my-app"])
    view = _view("i\u2019m SURE")
    meta = json.loads(view["private_metadata"])
    meta["block"] = bot.blocks.fingerprint(shown)
    view["private_metadata"] = json.dumps(meta)
    ack, client = AsyncMock(), AsyncMock()
    await bot._handle_block_override(repos, ack, {"user": {"id": "U1"}}, client, view)
    promotable.assert_awaited_once()
    client.chat_postMessage.assert_awaited()


@pytest.mark.parametrize("record", ["", "not json", "[1]", '{"until": 5}'])
async def test_an_unreadable_block_record_still_blocks(
    repos, slack, promotable, release_block_store, record
):
    release_block_store["my-app"] = record
    await bot._cmd_promote(
        repos, slack.ack, slack.respond, _command("my-app"), {"user_id": "U1"}
    )
    assert "could not be read" in slack.said
    promotable.assert_not_called()


async def test_an_unreadable_block_record_cannot_be_overridden(
    repos, slack, promotable, release_block_store
):
    release_block_store["my-app"] = "not json"
    await bot._cmd_promote(
        repos,
        slack.ack,
        slack.respond,
        _command("my-app override-block I'm sure"),
        {"user_id": "U1"},
    )
    assert "could not be read" in slack.said
    assert "/doof unblock my-app" in slack.said
    promotable.assert_not_called()


async def test_button_opens_the_modal_before_other_github_calls(repos, monkeypatch):
    await bot._cmd_block(repos, AsyncMock(), AsyncMock(), _command("my-app hold"), {})
    issues = AsyncMock()
    monkeypatch.setattr(bot.github, "open_release_issues", issues)
    client = AsyncMock()
    await bot._handle_promote_button(
        repos, AsyncMock(), dict(_promote_body(), trigger_id="T1"), AsyncMock(), client
    )
    client.views_open.assert_awaited_once()
    issues.assert_not_called()


async def test_block_modal_metadata_stays_small(repos):
    await bot._cmd_block(repos, AsyncMock(), AsyncMock(), _command("my-app hold"), {})
    body = _promote_body()
    body["message"]["blocks"][0]["text"]["text"] = "x" * 20000
    body["trigger_id"] = "T1"
    client = AsyncMock()
    await bot._handle_promote_button(repos, AsyncMock(), body, AsyncMock(), client)
    view = client.views_open.await_args.kwargs["view"]
    assert len(view["private_metadata"]) < 3000


async def test_modal_submit_refuses_a_block_replaced_since_it_was_shown(
    repos, promotable
):
    await bot._cmd_block(repos, AsyncMock(), AsyncMock(), _command("my-app first"), {})
    client = AsyncMock()
    await bot._handle_promote_button(
        repos, AsyncMock(), dict(_promote_body(), trigger_id="T1"), AsyncMock(), client
    )
    view = client.views_open.await_args.kwargs["view"]
    await bot._cmd_block(
        repos, AsyncMock(), AsyncMock(), _command("my-app until 2026-12-20"), {}
    )
    submitted = {
        "private_metadata": view["private_metadata"],
        "state": {"values": {"override_phrase": {"phrase": {"value": "I'm sure"}}}},
    }
    await bot._handle_block_override(
        repos, AsyncMock(), {"user": {"id": "U1"}}, client, submitted
    )
    promotable.assert_not_called()
    assert "changed while you were confirming" in str(
        client.chat_postMessage.await_args.kwargs["text"]
    )


async def test_block_posts_a_message_and_stores_only_its_link(
    repos, monkeypatch, release_block_store
):
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock(return_value={"ts": "1.2"})
    link = "https://mit.slack.com/archives/C123/p12"
    app.client.chat_getPermalink = AsyncMock(return_value={"permalink": link})
    monkeypatch.setattr(bot, "_slack_app", app)
    comments = AsyncMock()
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_block_issue()])
    )
    respond = AsyncMock()
    await bot._cmd_block(
        repos,
        AsyncMock(),
        respond,
        dict(_command("my-app until 2026-12-20 secret reason"), channel_id="C123"),
        {"user_id": "U1"},
    )
    # The reason is in the Slack message, and nowhere that is stored or public.
    assert app.client.chat_postMessage.await_args is not None
    assert "secret reason" in app.client.chat_postMessage.await_args.kwargs["text"]
    assert "secret reason" not in release_block_store["my-app"]
    assert "U1" not in release_block_store["my-app"]
    assert json.loads(release_block_store["my-app"])["link"] == link
    respond.assert_not_called()
    assert comments.await_args is not None
    posted = comments.await_args.args[2]
    assert link in posted
    assert "2026-12-20" in posted
    assert "secret reason" not in posted


async def test_a_release_ready_while_blocked_gets_a_block_comment(
    repos, monkeypatch, release_block_store
):
    link = "https://mit.slack.com/archives/C123/p12"
    release_block_store["my-app"] = json.dumps({"until": "2026-12-20", "link": link})
    comments = AsyncMock()
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    await bot._note_block_on_issue("my-app", repos["my-app"], _block_issue())
    comments.assert_awaited_once()
    assert comments.await_args is not None
    assert link in comments.await_args.args[2]


async def test_a_release_ready_while_unblocked_gets_no_comment(repos, monkeypatch):
    comments = AsyncMock()
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    await bot._note_block_on_issue("my-app", repos["my-app"], _block_issue())
    comments.assert_not_called()


async def test_block_modal_metadata_stays_small_for_a_long_unicode_reason(repos):
    await bot._cmd_block(
        repos, AsyncMock(), AsyncMock(), _command("my-app " + "漢" * 500), {}
    )
    body = _promote_body()
    body["trigger_id"] = "T1"
    client = AsyncMock()
    await bot._handle_promote_button(repos, AsyncMock(), body, AsyncMock(), client)
    view = client.views_open.await_args.kwargs["view"]
    assert len(view["private_metadata"]) < 3000


async def test_modal_submit_refuses_a_replacement_block_with_the_same_date(
    repos, promotable
):
    cmd = "my-app until 2026-12-20 "
    await bot._cmd_block(
        repos, AsyncMock(), AsyncMock(), _command(cmd + "first reason"), {}
    )
    client = AsyncMock()
    await bot._handle_promote_button(
        repos, AsyncMock(), dict(_promote_body(), trigger_id="T1"), AsyncMock(), client
    )
    view = client.views_open.await_args.kwargs["view"]
    await bot._cmd_block(
        repos, AsyncMock(), AsyncMock(), _command(cmd + "second reason"), {}
    )
    submitted = {
        "private_metadata": view["private_metadata"],
        "state": {"values": {"override_phrase": {"phrase": {"value": "I'm sure"}}}},
    }
    await bot._handle_block_override(
        repos, AsyncMock(), {"user": {"id": "U1"}}, client, submitted
    )
    promotable.assert_not_called()
    assert "changed while you were confirming" in str(
        client.chat_postMessage.await_args.kwargs["text"]
    )


@pytest.mark.parametrize("change", ["unblock", "replace"])
async def test_the_link_is_not_saved_over_a_block_changed_meanwhile(
    repos, monkeypatch, release_block_store, change
):
    link = "https://mit.slack.com/archives/C123/p12"
    comments = AsyncMock()
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_block_issue()])
    )

    async def post(_channel, _text):
        # What lands while the Slack request is in flight.
        if change == "unblock":
            release_block_store.pop("my-app")
        else:
            release_block_store["my-app"] = json.dumps(
                {"until": None, "link": "", "token": "ab" * 8}
            )
        return link

    monkeypatch.setattr(bot, "_post_with_permalink", post)
    await bot._cmd_block(
        repos,
        AsyncMock(),
        AsyncMock(),
        dict(_command("my-app hold"), channel_id="C"),
        {},
    )
    if change == "unblock":
        assert release_block_store == {}
    else:
        assert json.loads(release_block_store["my-app"])["link"] == ""
    comments.assert_not_called()


async def test_one_failing_block_comment_does_not_stop_the_rest(repos, monkeypatch):
    issues = [dict(_block_issue(), number=n) for n in (7, 8)]
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=issues)
    )
    comments = AsyncMock(side_effect=[RuntimeError("boom"), None])
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    block = bot.blocks.Block("my-app", "", None, "", "manual", "ab" * 8)
    await bot._comment_block_on_release_issues("my-app", repos["my-app"], block)
    assert [c.args[1] for c in comments.await_args_list] == [7, 8]


def _ready_issue():
    return {
        "number": 1,
        "title": "Release my-app",
        "url": "https://github.com/mitodl/my-app/issues/1",
        "body": "## Release 2026.9.1.1\n\n- [x] **A** (#1) by alice@example.com",
        "labels": ["release"],
    }


@pytest.mark.parametrize(("label_fails", "commented"), [(False, True), (True, False)])
async def test_the_block_comment_waits_for_the_ready_label(
    repos, monkeypatch, release_block_store, label_fails, commented
):
    release_block_store["my-app"] = json.dumps(
        {"until": None, "link": "", "token": "ab" * 8}
    )
    monkeypatch.setattr(
        bot.github, "open_release_issues", AsyncMock(return_value=[_ready_issue()])
    )
    monkeypatch.setattr(
        bot.github,
        "add_issue_label",
        AsyncMock(side_effect=RuntimeError("boom") if label_fails else None),
    )
    comments = AsyncMock()
    monkeypatch.setattr(bot.github, "comment_on_issue", comments)
    app = MagicMock()
    app.client.chat_postMessage = AsyncMock()

    await bot._notify_ready_to_promote(app, repos)

    assert bool(comments.await_count) is commented
