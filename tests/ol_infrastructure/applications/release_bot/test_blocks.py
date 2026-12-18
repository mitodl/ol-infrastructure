import datetime as dt
import json

import blocks
import pytest


def test_parse_block_args():
    assert blocks.parse_block_args("app") == ("app", None, "")
    assert blocks.parse_block_args("app until 2026-12-20 why not") == (
        "app",
        dt.date(2026, 12, 20),
        "why not",
    )
    assert blocks.parse_block_args("app because") == ("app", None, "because")
    assert isinstance(blocks.parse_block_args("app until"), str)
    assert isinstance(blocks.parse_block_args("app until 2026-13-45"), str)
    assert isinstance(blocks.parse_block_args(""), str)


def test_weekday_block_only_on_friday():
    assert blocks.weekday_block("a", dt.date(2026, 12, 11)) is not None
    assert blocks.weekday_block("a", dt.date(2026, 12, 10)) is None


def test_manual_wins_and_expires():
    manual = blocks.Block("a", "r", dt.date(2026, 12, 10), "U1", "manual")
    friday = dt.date(2026, 12, 11)
    assert blocks.active_block("a", manual, dt.date(2026, 12, 10)) is manual
    assert blocks.active_block("a", manual, friday).source == "weekday"
    assert blocks.active_block("a", manual, dt.date(2026, 12, 14)) is None


def test_round_trip_and_garbage():
    block = blocks.Block(
        "a", "", dt.date(2026, 12, 10), "https://mit.slack.com/archives/C1/p1", "manual"
    )
    assert blocks.decode("a", blocks.encode(block)) == block
    assert blocks.decode("a", "not json") is None


def test_is_override():
    assert blocks.is_override("  i\u2019m  SURE ")
    assert not blocks.is_override("sure")


@pytest.mark.parametrize("value", ["none", "off", "-1", "", "NONE"])
def test_weekday_block_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv("BLOCK_WEEKDAYS", value)
    assert blocks.weekday_block("a", dt.date(2026, 12, 11)) is None


def test_weekdays_can_be_a_list(monkeypatch):
    monkeypatch.setenv("BLOCK_WEEKDAYS", "4,5")
    assert blocks.weekday_block("a", dt.date(2026, 12, 12)) is not None
    assert blocks.weekday_block("a", dt.date(2026, 12, 10)) is None


def test_reason_cannot_ping_or_link_in_slack():
    block = blocks.Block("a", "<!channel> <http://x|y> &", None, "U1", "manual")
    text = block.describe()
    assert "<!channel>" not in text
    assert "&lt;!channel&gt;" in text


def test_github_rendering_has_the_link_but_not_the_reason():
    link = "https://mit.slack.com/archives/C1/p2"
    block = blocks.Block("a", "secret reason", None, link, "manual")
    assert block.describe_plain() == f"no end date; details: {link}"


def test_stored_block_holds_only_the_date_link_and_token():
    link = "https://mit.slack.com/archives/C1/p2"
    block = blocks.Block(
        "a", "secret reason", dt.date(2026, 12, 20), link, "manual", "ab" * 8
    )
    assert json.loads(blocks.encode(block)) == {
        "until": "2026-12-20",
        "link": link,
        "token": "ab" * 8,
    }


@pytest.mark.parametrize(
    "link", ["javascript:x", "https://evil.example/x", "https://a.slack.com/x|y>"]
)
def test_only_a_slack_link_is_read_from_a_stored_block(link):
    stored = json.dumps({"until": None, "link": link})
    assert blocks.decode("a", stored).link == ""


@pytest.mark.parametrize("value", ["friday", "4;5", "7", "4,", "9"])
def test_invalid_weekdays_keep_the_friday_block(monkeypatch, value):
    monkeypatch.setenv("BLOCK_WEEKDAYS", value)
    assert blocks.weekday_block("a", dt.date(2026, 12, 11)) is not None


def test_blocks_with_the_same_date_and_link_have_different_fingerprints():
    link = "https://mit.slack.com/archives/C1/p1"
    first = blocks.Block("a", "x", dt.date(2026, 12, 20), link, "manual", "aa" * 8)
    second = blocks.Block("a", "y", dt.date(2026, 12, 20), link, "manual", "bb" * 8)
    assert blocks.fingerprint(first) != blocks.fingerprint(second)


def test_fingerprint_has_a_fixed_length():
    link = "https://mit.slack.com/archives/C1/p1"
    short = blocks.Block("a", "", None, "", "manual", blocks.new_token())
    long = blocks.Block(
        "a", "漢" * 500, dt.date(2026, 12, 20), link, "manual", "a" * 32
    )
    assert len(blocks.fingerprint(short)) == len(blocks.fingerprint(long)) == 16


def test_the_token_survives_storage_and_is_fresh_each_time():
    block = blocks.Block("a", "", None, "", "manual", blocks.new_token())
    assert blocks.decode("a", blocks.encode(block)).token == block.token
    assert blocks.new_token() != blocks.new_token()


def test_a_stored_token_that_is_not_hex_is_ignored():
    stored = json.dumps({"until": None, "link": "", "token": "<!channel>"})
    block = blocks.decode("a", stored)
    assert block is not None
    assert block.token == ""


@pytest.mark.parametrize(
    "until", ["2026-02-30", "soon", "", 5, True, ["2026-12-20"], {"d": 1}]
)
def test_a_stored_date_that_cannot_be_read_makes_the_record_unreadable(until):
    stored = json.dumps({"until": until, "link": "", "token": ""})
    assert blocks.decode("a", stored) is None


def test_a_record_without_an_until_key_is_unreadable():
    assert blocks.decode("a", json.dumps({"link": ""})) is None


def test_only_an_explicit_null_until_is_an_indefinite_block():
    stored = json.dumps({"until": None, "link": "", "token": ""})
    block = blocks.decode("a", stored)
    assert block is not None
    assert block.until is None
