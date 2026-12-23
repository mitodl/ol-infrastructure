"""The Fernet re-encrypt Job must leave every value readable by the new key alone.

The old key is dropped once the Job succeeds, so a value it missed, or one it
could not read and did not report, would be lost.
"""

import base64
import importlib
import sys
import types
from collections.abc import Iterator
from unittest import mock

import pytest
from cryptography.fernet import Fernet, InvalidToken

NEW, OLD, UNKNOWN = (
    base64.urlsafe_b64encode(bytes([n]) * 32).decode() for n in (1, 2, 3)
)


def _value(key: str, plaintext: str) -> str:
    return f"fernet:{Fernet(key).encrypt(plaintext.encode()).decode()}"


@pytest.fixture
def reencrypt_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    # The script runs in the OpenMetadata ingestion image, which ships
    # psycopg2; this repo's environment does not.
    fake_psycopg2 = types.ModuleType("psycopg2")
    fake_psycopg2.sql = types.SimpleNamespace()  # ty: ignore[missing-attribute]  # stub module
    monkeypatch.setitem(sys.modules, "psycopg2", fake_psycopg2)
    module_name = (
        "ol_infrastructure.applications.open_metadata.scripts.om_fernet_reencrypt"
    )
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    yield importlib.import_module(module_name)
    # Drop the copy imported against the fake psycopg2.
    sys.modules.pop(module_name, None)


def test_every_token_in_a_value_moves_to_the_new_key(reencrypt_module):
    text = f'{{"a": "{_value(OLD, "one")}", "b": "plain", "c": "{_value(OLD, "two")}"}}'
    keys = reencrypt_module.parse_keys(f"{NEW},{OLD}")

    new_text, moved, unreadable = reencrypt_module.reencrypt(text, keys)

    assert (moved, unreadable) == (2, 0)
    assert '"b": "plain"' in new_text
    tokens = reencrypt_module.TOKEN_PATTERN.findall(new_text)
    assert [Fernet(NEW).decrypt(token) for token in tokens] == [b"one", b"two"]
    with pytest.raises(InvalidToken):
        Fernet(OLD).decrypt(tokens[0])


def test_a_value_already_on_the_new_key_is_left_alone(reencrypt_module):
    text = _value(NEW, "done")
    keys = reencrypt_module.parse_keys(f"{NEW},{OLD}")
    assert reencrypt_module.reencrypt(text, keys) == (text, 0, 0)


def test_a_value_no_key_reads_is_kept_and_counted(reencrypt_module):
    text = _value(UNKNOWN, "lost")
    keys = reencrypt_module.parse_keys(f"{NEW},{OLD}")
    assert reencrypt_module.reencrypt(text, keys) == (text, 0, 1)


def test_dropping_the_old_key_too_early_is_reported(reencrypt_module):
    keys = reencrypt_module.parse_keys(NEW)
    _, moved, unreadable = reencrypt_module.reencrypt(_value(OLD, "left"), keys)
    assert (moved, unreadable) == (0, 1)


@pytest.mark.parametrize("strip_padding", [True, False])
def test_keys_are_read_in_either_base64_alphabet(reencrypt_module, strip_padding):
    raw = b"\xfb\xff" * 16
    standard = base64.b64encode(raw).decode()
    assert "+" in standard or "/" in standard
    key = reencrypt_module.parse_keys(
        standard.rstrip("=") if strip_padding else standard
    )
    token = Fernet(base64.urlsafe_b64encode(raw)).encrypt(b"x")
    assert key[0].decrypt(token) == b"x"


def _run_passes(module, monkeypatch, passes):
    """Run reencrypt_all over two columns whose results are scripted per pass."""
    results = iter([result for scan in passes for result in scan])
    calls = []

    def _fake_column(_connection, table, *_args):
        calls.append(table)
        return next(results)

    monkeypatch.setattr(module, "_reencrypt_column", _fake_column)
    try:
        module.reencrypt_all(None, [("a", "json", "jsonb"), ("b", "json", "jsonb")], [])
    finally:
        monkeypatch.undo()
    return calls


def test_every_column_is_rescanned_until_a_pass_moves_nothing(
    reencrypt_module, monkeypatch
):
    clean = (0, 0, 0)
    # The value copied into "a" while "b" was moving is found by the second pass.
    passes = [[clean, (1, 0, 0)], [(1, 0, 0), clean], [clean, clean]]
    assert _run_passes(reencrypt_module, monkeypatch, passes) == ["a", "b"] * 3


@pytest.mark.parametrize(
    ("scan", "message"),
    [
        ([(0, 0, 0), (0, 1, 0)], "still moving"),
        ([(0, 0, 0), (0, 0, 1)], "not readable"),
    ],
)
def test_an_unfinished_run_fails(reencrypt_module, monkeypatch, scan, message):
    with pytest.raises(RuntimeError, match=message):
        _run_passes(reencrypt_module, monkeypatch, [scan] * reencrypt_module.MAX_PASSES)


@pytest.mark.parametrize("columns", [[], [("other", "json", "jsonb")]])
def test_a_schema_without_openmetadatas_tables_fails(reencrypt_module, columns):
    connection = mock.MagicMock()
    connection.cursor.return_value.__enter__.return_value.fetchall.return_value = (
        columns
    )
    with pytest.raises(RuntimeError, match="nothing was checked"):
        reencrypt_module.columns_to_scan(connection)
