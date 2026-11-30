"""The filter that keeps note content out of the Hindsight API's retain error log."""

import importlib.util
import logging
from pathlib import Path
from types import ModuleType

import pytest

# The package imports Hindsight, which runs only in its image; the filter's
# module uses only the standard library, so it is loaded on its own.
MODULE_PATH = (
    Path(__file__).parents[4]
    / "src/ol_infrastructure/applications/hindsight/ol_memory_ext/log_redaction.py"
)


@pytest.fixture
def log_redaction() -> ModuleType:
    spec = importlib.util.spec_from_file_location("log_redaction", MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The message api/http.py logs for a failed retain, in hindsight-api 1.3.0's shape.
RETAIN_ERROR = (
    "Error in /v1/default/banks/u-0b7e/memories (retain): note learn-ai.x holds a"
    " later event\n\n"
    "Input (2 items):\n"
    "  [0] content='The learner said their email is a@b.c and they live at...',"
    " context=None, timestamp=2026-11-30T12:00:00+00:00\n"
    "  [1] content='Second note text', context=None, timestamp=None\n\n"
    "Traceback:\nTraceback (most recent call last):\n  File ...\n"
)


def test_the_retain_error_keeps_its_error_and_traceback_but_not_the_input(
    log_redaction: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger(log_redaction.API_LOGGER)
    log_redaction.install()
    try:
        with caplog.at_level(logging.ERROR, logger=log_redaction.API_LOGGER):
            logger.error(RETAIN_ERROR)
    finally:
        for f in list(logger.filters):
            logger.removeFilter(f)

    [message] = caplog.messages
    assert "learner said" not in message
    assert "Second note text" not in message
    assert "holds a later event" in message
    assert "Input: (redacted by ol_memory_ext)" in message
    assert "Traceback (most recent call last)" in message


def test_other_messages_pass_unchanged(log_redaction: ModuleType) -> None:
    record = logging.LogRecord(
        log_redaction.API_LOGGER,
        logging.INFO,
        __file__,
        1,
        "retained %s items",
        (3,),
        None,
    )
    assert log_redaction.RetainInputRedactor().filter(record)
    assert record.getMessage() == "retained 3 items"


def test_install_adds_the_filter_once(log_redaction: ModuleType) -> None:
    logger = logging.getLogger(log_redaction.API_LOGGER)
    try:
        log_redaction.install()
        log_redaction.install()
        assert (
            sum(
                isinstance(f, log_redaction.RetainInputRedactor) for f in logger.filters
            )
            == 1
        )
    finally:
        for f in list(logger.filters):
            logger.removeFilter(f)
