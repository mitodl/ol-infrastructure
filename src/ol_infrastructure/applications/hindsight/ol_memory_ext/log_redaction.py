"""Keep recall queries out of the Hindsight API's logs.

Every recall logs the first 50 characters of its query at INFO, twice: once as it
starts and once at the head of the per-recall timing summary
(``engine/memory_engine.py`` in hindsight-api 1.3.1 and 1.3.2). A learner-facing
bot searches with the learner's own words, so without this they would reach the
pod logs. The filter replaces the query preview and keeps the recall id, tags
and timings. It also covers the line reflect logs as it starts, but not the
query and answer previews reflect logs later (``engine/reflect/agent.py``) or
its timeout warning: the validator refuses reflect, so none of those run.

The patterns match the engine's format strings. When an upgrade changes the
text after a header the filter knows, it drops everything after that header and
logs a warning, so the line loses its timings but never shows the query. An
upgrade that changes the headers themselves stops the redaction with no
warning, so check them on every upgrade.

It uses only the standard library, so the tests import it without Hindsight.
"""

import logging
import re

# The logger engine/memory_engine.py writes through (logging.getLogger(__name__)).
ENGINE_LOGGER = "hindsight_api.engine.memory_engine"

REDACTED = "(query redacted by ol_memory_ext)"

log = logging.getLogger(__name__)

# The engine's id: the bank id's first 8 characters (which may hold "]"), a
# millisecond counter and 6 hex digits.
_ID = r"[^\n]{0,8}-\d+-[0-9a-f]{6}"
_START_HEADER = (
    rf"\[(?:RECALL|REFLECT) {_ID}\] Starting (?:recall|agentic reflect) for query: "
)
# The summary is a buffer of lines joined after a leading newline.
_SUMMARY_HEADER = rf"\n\[RECALL {_ID}\] Query: '"

# Every pattern is anchored at the start of the message, where the engine writes
# the header, so header-like text inside a query or a tag is never taken for it.
_HEADER = re.compile(rf"\A(?:{_START_HEADER}|{_SUMMARY_HEADER})")
# The start line: the header, the preview and "...", then ", tags=..." when the
# recall has tags. The match runs to the last "..." that only the optional tags
# follow, so a query that itself contains "..." or ", tags=" is still covered.
_STARTING = re.compile(rf"\A({_START_HEADER}).*\.\.\.(?=(?:, tags=.*)?\Z)", re.S)
# The summary's first line: the header, the preview, then "...' (budget=" and the
# budget. Timing lines follow it in the same message.
_SUMMARY = re.compile(rf"\A({_SUMMARY_HEADER}).*(\.\.\.' \(budget=)", re.S)


class RecallQueryRedactor(logging.Filter):
    """Remove the query preview from the engine's recall and reflect messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite a recall or reflect record without its query; keep all records.

        :param record: the log record.
        :returns: True, always: the record is changed, never dropped.
        :rtype: bool
        """
        message = record.getMessage()
        header = _HEADER.match(message)
        if header is None:
            return True
        if header.group().startswith("\n"):
            redacted, found = _SUMMARY.subn(rf"\g<1>{REDACTED}\g<2>", message)
        else:
            redacted, found = _STARTING.subn(rf"\g<1>{REDACTED}", message)
        if not found:
            # Never the message: it holds the query.
            log.warning(
                "A Hindsight recall line no longer matches ol_memory_ext's pattern,"
                " so everything after its header was dropped. Update log_redaction"
                " for this Hindsight version."
            )
            redacted = header.group() + REDACTED
        record.msg = redacted
        record.args = None
        return True


def install() -> None:
    """Attach the filter to the engine logger once, however often this is imported."""
    logger = logging.getLogger(ENGINE_LOGGER)
    if not any(isinstance(f, RecallQueryRedactor) for f in logger.filters):
        logger.addFilter(RecallQueryRedactor())
