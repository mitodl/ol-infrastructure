"""Keep recall queries out of the Hindsight API's logs.

Every recall logs the first 50 characters of its query at INFO, twice: once as it
starts and once at the head of the per-recall timing summary
(``engine/memory_engine.py`` in hindsight-api 1.3.1 and 1.3.2). A learner-facing
bot searches with the learner's own words, so without this they would reach the
pod logs. The filter replaces the query preview and keeps the recall id, tags
and timings. It also covers the line reflect logs as it starts, but not the
query and answer previews reflect logs later (``engine/reflect/agent.py``) or
its timeout warning: the validator refuses reflect, so none of those run.

The patterns match the engine's format strings, so a Hindsight upgrade that
changes them silently stops the redaction. Check them on every upgrade.

It uses only the standard library, so the tests import it without Hindsight.
"""

import logging
import re

# The logger engine/memory_engine.py writes through (logging.getLogger(__name__)).
ENGINE_LOGGER = "hindsight_api.engine.memory_engine"

REDACTED = "(query redacted by ol_memory_ext)"

# The start line: the recall id, "Starting recall for query: ", the preview and
# "...", then ", tags=..." when the recall has tags. The match runs to the last
# "..." that only the optional tags follow, so a query that itself contains "..."
# or ", tags=" is still covered.
_STARTING = re.compile(
    r"(\] Starting (?:recall|agentic reflect) for query: ).*\.\.\.(?=(?:, tags=.*)?\Z)",
    re.S,
)
# The summary's first line: the recall id, "Query: '", the preview, then
# "...' (budget=" and the budget. Timing lines follow it in the same message.
_SUMMARY = re.compile(r"(\] Query: ').*(\.\.\.' \(budget=)", re.S)


class RecallQueryRedactor(logging.Filter):
    """Remove the query preview from the engine's recall and reflect messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite a recall or reflect record without its query; keep all records.

        :param record: the log record.
        :returns: True, always: the record is changed, never dropped.
        :rtype: bool
        """
        message = record.getMessage()
        if " for query: " not in message and "] Query: '" not in message:
            return True
        redacted = _STARTING.sub(rf"\g<1>{REDACTED}", message)
        redacted = _SUMMARY.sub(rf"\g<1>{REDACTED}\g<2>", redacted)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def install() -> None:
    """Attach the filter to the engine logger once, however often this is imported."""
    logger = logging.getLogger(ENGINE_LOGGER)
    if not any(isinstance(f, RecallQueryRedactor) for f in logger.filters):
        logger.addFilter(RecallQueryRedactor())
