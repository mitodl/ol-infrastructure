"""The filter that keeps recall queries out of the Hindsight API's logs."""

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
REDACTED = "(query redacted by ol_memory_ext)"
TAGS = ", tags=['app:learn-ai', 'x...y'] (any)"
# Ids in the engine's shape: the bank id's first 8 characters, a millisecond
# counter and 6 hex digits.
RECALL_ID = "learner--12345-a1b2c3"
REFLECT_ID = "learner--12346-d4e5f6"


def engine_messages(query: str, tags: str = "") -> list[str]:
    """Return the engine's recall and reflect messages for a query, in
    hindsight-api 1.3.x's shape. The engine formats them itself (f-strings), so
    the record carries no args.
    """
    preview = query[:50]
    return [
        f"[RECALL {RECALL_ID}] Starting recall for query: {preview}...{tags}",
        "\n"
        + "\n".join(
            [
                f"[RECALL {RECALL_ID}] Query: '{preview}...' (budget=mid,"
                f" max_tokens=4096{tags})",
                "  [1] Generate query embedding + temporal window: 0.012s",
                "  [1.5] Store-answered recall: 3 results in 0.040s",
            ]
        ),
        f"[REFLECT {REFLECT_ID}] Starting agentic reflect for query:"
        f" {preview}...{tags}",
    ]


@pytest.fixture
def log_redaction() -> ModuleType:
    spec = importlib.util.spec_from_file_location("log_redaction", MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def filtered(log_redaction: ModuleType, message: str) -> str:
    record = logging.LogRecord(
        log_redaction.ENGINE_LOGGER, logging.INFO, __file__, 1, message, None, None
    )
    assert log_redaction.RecallQueryRedactor().filter(record)
    return record.getMessage()


# Each query carries SECRET past one of the markers the patterns stop at, so a
# match that ended at the first marker, or that did not cross a newline, would
# leave SECRET in the message. The last two put SECRET ahead of the other
# message's header, which a pattern matched anywhere but the start would take
# for the real one.
@pytest.mark.parametrize(
    "query",
    [
        "SECRET",
        "x..., tags=SECRET",
        "x...' (budget=SECRET",
        "x...",
        "line one\nSECRET",
        "] Query: 'SECRET",
        "] Starting recall for query: SECRET",
        "SECRET] Starting recall for query: x",
        "SECRET] Query: 'x",
    ],
)
@pytest.mark.parametrize("tags", ["", TAGS, ", tags=['a..., tags=b'] (any)"])
def test_no_recall_or_reflect_message_keeps_the_query(
    log_redaction: ModuleType, query: str, tags: str
) -> None:
    for message in engine_messages(query, tags):
        redacted = filtered(log_redaction, message)
        assert "SECRET" not in redacted
        assert REDACTED in redacted


def test_recall_ids_tags_and_timings_are_kept(
    log_redaction: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger(log_redaction.ENGINE_LOGGER)
    log_redaction.install()
    try:
        with caplog.at_level(logging.INFO, logger=log_redaction.ENGINE_LOGGER):
            for message in engine_messages("how much time each weekday?", TAGS):
                logger.info(message)
    finally:
        for f in list(logger.filters):
            logger.removeFilter(f)

    assert caplog.messages == [
        f"[RECALL {RECALL_ID}] Starting recall for query: {REDACTED}{TAGS}",
        f"\n[RECALL {RECALL_ID}] Query: '{REDACTED}...' (budget=mid,"
        f" max_tokens=4096{TAGS})\n"
        "  [1] Generate query embedding + temporal window: 0.012s\n"
        "  [1.5] Store-answered recall: 3 results in 0.040s",
        f"[REFLECT {REFLECT_ID}] Starting agentic reflect for query: {REDACTED}{TAGS}",
    ]


@pytest.mark.parametrize(
    ("message", "kept"),
    [
        (
            f"[RECALL {RECALL_ID}] Starting recall for query: SECRET",
            f"[RECALL {RECALL_ID}] Starting recall for query: ",
        ),
        (
            f"\n[RECALL {RECALL_ID}] Query: 'SECRET' (budget=mid)\n  [1] SECRET",
            f"\n[RECALL {RECALL_ID}] Query: '",
        ),
    ],
)
def test_a_changed_format_is_redacted_whole_and_reported(
    log_redaction: ModuleType,
    caplog: pytest.LogCaptureFixture,
    message: str,
    kept: str,
) -> None:
    """A header the filter knows over a body it does not (an upgrade changed the
    format) loses everything after the header, and the filter says so.
    """
    with caplog.at_level(logging.WARNING):
        redacted = filtered(log_redaction, message)
    assert redacted == kept + REDACTED
    assert any(
        r.levelno == logging.WARNING and "SECRET" not in r.getMessage()
        for r in caplog.records
    )


def test_other_messages_pass_unchanged(log_redaction: ModuleType) -> None:
    record = logging.LogRecord(
        log_redaction.ENGINE_LOGGER,
        logging.INFO,
        __file__,
        1,
        "retained %s items",
        (3,),
        None,
    )
    assert log_redaction.RecallQueryRedactor().filter(record)
    assert record.getMessage() == "retained 3 items"


def test_install_adds_the_filter_once(log_redaction: ModuleType) -> None:
    logger = logging.getLogger(log_redaction.ENGINE_LOGGER)
    try:
        log_redaction.install()
        log_redaction.install()
        assert (
            sum(
                isinstance(f, log_redaction.RecallQueryRedactor) for f in logger.filters
            )
            == 1
        )
    finally:
        for f in list(logger.filters):
            logger.removeFilter(f)
