"""Keep note content out of the Hindsight API's retain error log.

When a retain fails with an unexpected error, the API logs the failure with a
preview of each item: its first 100 characters, unredacted, plus its context and
timestamp (``api/http.py`` in hindsight-api 1.3.0, the handler of
``POST /v1/default/banks/{bank_id}/memories``). The note contract's trigger
turns a retain that loses a race into exactly such an error, so without this a
learner's note text would reach the logs. The filter drops the input section
from that one message and keeps the error and traceback.

It uses only the standard library, so the tests import it without Hindsight.
"""

import logging
import re

# The logger api/http.py writes through (logging.getLogger(__name__)).
API_LOGGER = "hindsight_api.api.http"

# "Error in /v1/default/banks/<bank>/memories (retain): <error>\n\n
#  Input (<n> items):\n  [0] content='...', context=..., timestamp=...\n...\n\n
#  Traceback:\n..."
_INPUT_SECTION = re.compile(
    r"\n\nInput \(\d+ items?\):\n.*?(?=\n\nTraceback:|\Z)", re.S
)
_REDACTED = "\n\nInput: (redacted by ol_memory_ext)"


class RetainInputRedactor(logging.Filter):
    """Remove the item preview from the API's retain error message."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite a retain error record without its input section; keep all records.

        :param record: the log record.
        :returns: True, always: the record is changed, never dropped.
        :rtype: bool
        """
        message = record.getMessage()
        if "Input (" not in message:
            return True
        redacted = _INPUT_SECTION.sub(_REDACTED, message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def install() -> None:
    """Attach the filter to the API logger once, however often this is imported."""
    logger = logging.getLogger(API_LOGGER)
    if not any(isinstance(f, RetainInputRedactor) for f in logger.filters):
        logger.addFilter(RetainInputRedactor())
