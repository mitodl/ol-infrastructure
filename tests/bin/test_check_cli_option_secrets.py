"""Tests for the GitGuardian Generic CLI Secret look-alike hook.

Each reported case is assembled from pieces so that this file is not itself
reported, by the hook or by GitGuardian.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "bin" / "check-cli-option-secrets"

SECRET_FLAG = "--" + "secret"
PASSWORD_FLAG = "--" + "password"


def load_module():
    """Load the CLI directly; `bin/` is not a package and the file has no suffix."""
    loader = importlib.machinery.SourceFileLoader(
        "test_bin_check_cli_option_secrets", str(SCRIPT_PATH)
    )
    spec = importlib.util.spec_from_loader("test_bin_check_cli_option_secrets", loader)
    if spec is None or spec.loader is None:
        msg = f"Unable to load module from {SCRIPT_PATH}"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def hook():
    return load_module()


@pytest.mark.parametrize(
    ("line", "value"),
    [
        # The line behind incident 27605169: the boolean flag before the key.
        (
            f'pulumi config set {SECRET_FLAG} clickhouse:vault_admin_password "$(x)"',
            "clickhouse",
        ),
        # The detector's own documented example.
        (
            "aws secretsmanager create-secret --name a/b "
            f"{SECRET_FLAG} ImAsEcReTpAsSw0rD",
            "ImAsEcReTpAsSw0rD",
        ),
        (f"mysql {PASSWORD_FLAG}=hunter2go", "hunter2go"),
    ],
)
def test_reports_what_the_detector_reports(hook, line, value):
    assert hook.reported_values(line) == [value]


@pytest.mark.parametrize(
    "line",
    [
        # The fix: the flag after the key, the order `pulumi config set --help` gives.
        f'pulumi config set clickhouse:vault_admin_password {SECRET_FLAG} "$(x)"',
        f"pulumi config set starrocks:root_password {SECRET_FLAG}",
        # A value from a variable or substitution starts outside the value class.
        f'clickhouse-client {PASSWORD_FLAG} "${{CLICKHOUSE_PASSWORD}}"',
        f"vault login {PASSWORD_FLAG} $VAULT_PASSWORD",
        # A longer option name is a different option.
        "another_command --secret-sauce=ketchup",
        "docker login --password-stdin",
        # Values the detector's post-validators discard.
        f"cmd {PASSWORD_FLAG} my_placeholder",
        f"cmd {PASSWORD_FLAG} PASSWORD_HERE",
        f"cmd {SECRET_FLAG} 123456789",
        f"cmd {PASSWORD_FLAG} ./secrets/file",
        f"cmd {SECRET_FLAG} keyfile.json",
        f"cmd {SECRET_FLAG} aaaaaaaa",
    ],
)
def test_lets_through_what_the_detector_discards(hook, line):
    assert hook.reported_values(line) == []


def test_fails_and_names_the_line(hook, tmp_path, capsys):
    flagged = tmp_path / "runbook.md"
    flagged.write_text(f"ok\npulumi config set {SECRET_FLAG} starrocks:key\n")
    clean = tmp_path / "clean.md"
    clean.write_text(f"pulumi config set starrocks:key {SECRET_FLAG}\n")

    assert hook.check(clean, flagged) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"{flagged}:2: ")
    assert out.count("\n") == 1


def test_does_not_print_the_value(hook, tmp_path, capsys):
    flagged = tmp_path / "leak.sh"
    flagged.write_text(f"mysql {PASSWORD_FLAG}=hunter2go\n")

    assert hook.check(flagged) == 1
    assert "hunter2go" not in capsys.readouterr().out


def test_passes_clean_and_binary_files(hook, tmp_path):
    clean = tmp_path / "clean.md"
    clean.write_text(f"pulumi config set starrocks:key {SECRET_FLAG}\n")
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\xff\xfe\x00")

    assert hook.check(clean, binary) == 0
