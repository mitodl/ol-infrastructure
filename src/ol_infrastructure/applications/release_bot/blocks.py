"""Release blocks: times when a release must not be promoted to production.

A block never stops a release from starting, only from being finished. There
are two kinds: a manual block set per app with `/doof block`, and an automatic
one on the last workday of the week (Friday), which covers every app.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import slack_text

# The phrase typed to promote past a block.
OVERRIDE_PHRASE = "I'm sure"

log = logging.getLogger(__name__)
_TIMEZONE = ZoneInfo("America/New_York")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_RE = re.compile(r"^[0-9a-f]{0,32}$")
# A tag in a public repo is writable by anyone with push access, so only a
# plain Slack URL is ever rendered from one.
_SLACK_LINK_RE = re.compile(r"^https://[A-Za-z0-9.-]+\.slack\.com/[A-Za-z0-9/_?=&.-]+$")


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


@dataclass(frozen=True)
class Block:
    """Why an app cannot be promoted right now.

    Only `until` and `link` are stored (in a public repo's tag), so the stored
    block carries no free-form reason or user id; `reason` is held in memory
    to word the Slack reply that sets the block. `link` is the Slack message
    that does hold the details, which Slack's own access control gates.
    """

    app: str
    reason: str
    until: date | None
    link: str
    source: Literal["manual", "weekday"]
    # Random and opaque, fresh for every `/doof block`: tells one block from
    # its replacement even when the date and link match.
    token: str = ""

    def describe_plain(self) -> str:
        """Render the block for GitHub: the date and the Slack link, no reason."""
        if self.source == "weekday":
            return self.describe()
        text = f"until {self.until.isoformat()}" if self.until else "no end date"
        if self.link:
            text += f"; details: {self.link}"
        return text

    def describe(self) -> str:
        """Render the block as a short Slack line, with the reason escaped."""
        if self.source == "weekday":
            return "no releases are finished on the days of the automatic block"
        parts = []
        if self.reason:
            parts.append(slack_text.escape(self.reason))
        if self.until:
            parts.append(f"until {self.until.isoformat()}")
        if self.link:
            parts.append(f"<{self.link}|details>")
        return ", ".join(parts) or "no details given"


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


def new_token() -> str:
    """Return a fresh opaque ID for a newly set block."""
    return secrets.token_hex(8)


def encode(block: Block) -> str:
    """Serialize a manual block for storage."""
    return json.dumps(
        {
            "until": block.until.isoformat() if block.until else None,
            "link": block.link,
            "token": block.token,
        }
    )


def fingerprint(block: Block) -> str:
    """Identify a block with a fixed-length digest, so a replaced one is told apart.

    Fixed length because it travels in Slack's 3000-character private_metadata.
    """
    digest = hashlib.sha256(f"{block.source}:{encode(block)}".encode()).hexdigest()
    return digest[:16]


def decode(app: str, message: str) -> Block | None:
    """Deserialize a stored manual block, or None if it cannot be read."""
    try:
        data: Any = json.loads(message)
        raw_until = data["until"]
        until = None
        # Only an explicit null is an indefinite block; a date that cannot be
        # read makes the whole record unreadable rather than open-ended.
        if raw_until is not None:
            if not isinstance(raw_until, str):
                return None
            until = parse_until(raw_until)
            if until is None:
                return None
        return Block(
            app,
            "",
            until,
            link if _SLACK_LINK_RE.match(link := str(data.get("link", ""))) else "",
            "manual",
            token if _TOKEN_RE.match(token := str(data.get("token", ""))) else "",
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def is_override(text: str) -> bool:
    """Whether *text* is the phrase that overrides a block."""
    typed = " ".join(text.replace("\u2019", "'").split())
    return typed.casefold() == OVERRIDE_PHRASE.casefold()
