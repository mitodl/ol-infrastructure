"""Release blocks: times when a release must not be promoted to production.

A block never stops a release from starting, only from being finished. There
are two kinds: a manual block set per app with `/doof block`, and an automatic
one on the last workday of the week (Friday), which covers every app.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

# The phrase typed to promote past a block.
OVERRIDE_PHRASE = "I'm sure"

log = logging.getLogger(__name__)
_TIMEZONE = ZoneInfo(os.environ.get("RELEASE_BLOCK_TIMEZONE", "America/New_York"))
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _blocked_weekdays() -> frozenset[int]:
    """Weekdays (Monday is 0) with an automatic block; Friday unless configured.

    `BLOCK_WEEKDAYS` is a comma-separated list of 0-6. `none`, `off`, `-1` or
    an empty value turns the automatic block off entirely; manual blocks are
    unaffected.
    """
    raw = os.environ.get("BLOCK_WEEKDAYS", "4").strip().lower()
    if raw in {"", "none", "off", "-1"}:
        return frozenset()
    parts = [part.strip() for part in raw.split(",")]
    if not all(part and part in set("0123456") for part in parts):
        # Failing open would leave the operator believing a block is on.
        log.warning("Ignoring invalid BLOCK_WEEKDAYS %r; blocking Friday", raw)
        return frozenset({4})
    return frozenset(int(part) for part in parts)


def _slack_escape(text: str) -> str:
    """Escape what Slack mrkdwn treats as control syntax, so a reason cannot ping."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass(frozen=True)
class Block:
    """Why an app cannot be promoted right now."""

    app: str
    reason: str
    until: date | None
    set_by: str
    source: Literal["manual", "weekday"]

    def describe_plain(self) -> str:
        """Render the block for GitHub: the reason in a code span, so it cannot ping."""
        if self.source == "weekday":
            return self.describe()
        reason = self.reason.replace("`", "'").replace("\n", " ")
        text = f"`{reason}`" if reason else "no reason given"
        if self.until:
            text += f", until {self.until.isoformat()}"
        return text

    def describe(self) -> str:
        """Render the block as a short Slack line, with the reason escaped."""
        if self.source == "weekday":
            return "no releases are finished on the last workday of the week"
        text = _slack_escape(self.reason) or "no reason given"
        if self.until:
            text += f", until {self.until.isoformat()}"
        if self.set_by:
            text += f" (set by <@{self.set_by}>)"
        return text


def today() -> date:
    """Return today's date in the bot's timezone."""
    return datetime.now(tz=UTC).astimezone(_TIMEZONE).date()


def parse_until(text: str) -> date | None:
    """Parse a YYYY-MM-DD date, or return None if *text* is not one."""
    if not _ISO_DATE_RE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def parse_block_args(text: str) -> tuple[str, date | None, str] | str:
    """Parse `<app> [until <YYYY-MM-DD>] [reason...]`.

    Returns (app, until, reason), or an error message.
    """
    parts = text.split(None, 1)
    if not parts:
        return "missing app"
    app, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    until = None
    words = rest.split(None, 2)
    if words and words[0].lower() == "until":
        if len(words) < 2:  # noqa: PLR2004
            return "`until` needs a date (YYYY-MM-DD)"
        until = parse_until(words[1])
        if until is None:
            return f"`{words[1]}` is not a YYYY-MM-DD date"
        rest = words[2] if len(words) > 2 else ""  # noqa: PLR2004
    return app, until, rest.strip()


def weekday_block(app: str, on: date) -> Block | None:
    """Return the automatic block that applies to *app* on *on*, if any."""
    if on.weekday() in _blocked_weekdays():
        return Block(app, "", None, "", "weekday")
    return None


def is_expired(block: Block, on: date) -> bool:
    """Whether a manual block's `until` date has passed (it lifts after that day)."""
    return block.until is not None and on > block.until


def active_block(app: str, manual: Block | None, on: date) -> Block | None:
    """Return the block in force for *app* on *on*; a manual one wins."""
    if manual is not None and not is_expired(manual, on):
        return manual
    return weekday_block(app, on)


def encode(block: Block) -> str:
    """Serialize a manual block for storage."""
    return json.dumps(
        {
            "reason": block.reason,
            "until": block.until.isoformat() if block.until else None,
            "set_by": block.set_by,
        }
    )


def decode(app: str, message: str) -> Block | None:
    """Deserialize a stored manual block, or None if it cannot be read."""
    try:
        data: Any = json.loads(message)
        until = parse_until(data["until"]) if data.get("until") else None
        return Block(
            app,
            str(data.get("reason", "")),
            until,
            str(data.get("set_by", "")),
            "manual",
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def is_override(text: str) -> bool:
    """Whether *text* is the phrase that overrides a block."""
    typed = " ".join(text.replace("\u2019", "'").split())
    return typed.casefold() == OVERRIDE_PHRASE.casefold()
