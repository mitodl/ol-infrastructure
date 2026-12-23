"""Vault Kubernetes auth roles name the service accounts that may log in."""

import ast
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[3] / "src" / "ol_infrastructure"
SERVICE_ACCOUNT_ARGUMENTS = {
    "bound_service_account_names",
    "vault_sync_service_account_names",
}


def test_no_role_accepts_every_service_account():
    """A wildcard lets a token from any pod in the namespace read the app's secrets."""
    bindings = [
        (f"{path.relative_to(SOURCE_ROOT)}:{node.value.lineno}", node.value)
        for path in SOURCE_ROOT.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.keyword) and node.arg in SERVICE_ACCOUNT_ARGUMENTS
    ]
    wildcards = [
        location
        for location, value in bindings
        if any(
            isinstance(child, ast.Constant) and child.value == "*"
            for child in ast.walk(value)
        )
    ]

    assert bindings
    assert wildcards == []
