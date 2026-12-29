"""Tests for the Vault provider stack transformation in ol_infrastructure.lib.vault."""

from types import SimpleNamespace
from unittest.mock import Mock

import pulumi
import pulumi_vault
import pytest

from ol_infrastructure.lib import vault as vault_lib


@pytest.fixture
def stack_vault_provider(monkeypatch):
    """Stand in for the stack's own Vault provider without reading SOPS secrets."""
    provider = Mock(spec=pulumi_vault.Provider)
    monkeypatch.setattr(vault_lib, "get_vault_provider", lambda *_, **__: provider)
    return provider


def _transform(type_, provider=None):
    args = SimpleNamespace(
        type_=type_, props={}, opts=pulumi.ResourceOptions(provider=provider)
    )
    return vault_lib.set_vault_provider(
        "https://vault-qa.odl.mit.edu", "operations.qa", args
    )


def test_vault_resource_gets_stack_provider(stack_vault_provider):
    """A Vault resource with no provider of its own is sent to the stack's Vault"""
    result = _transform("vault:generic/secret:Secret")
    assert result.opts.provider is stack_vault_provider


@pytest.mark.usefixtures("stack_vault_provider")
def test_vault_resource_keeps_own_vault_provider():
    """A Vault resource given another environment's Vault provider keeps it"""
    other_vault = Mock(spec=pulumi_vault.Provider)
    result = _transform("vault:generic/secret:Secret", provider=other_vault)
    assert result.opts.provider is other_vault


@pytest.mark.usefixtures("stack_vault_provider")
def test_non_vault_resource_untouched():
    """Resources of other providers are left alone"""
    result = _transform("aws:s3/bucket:Bucket")
    assert result.opts.provider is None


def _render(statements):
    return [s.substitute(app_name="mitxonline").strip() for s in statements]


def test_redacted_role_grants_only_allowlisted_columns():
    """Each table gets one quoted column grant on the credential user"""
    role = vault_lib.postgres_redacted_role_statements(
        {
            "courses_courserun": ["id", "courseware_id"],
            "courses_course": ["id", "title"],
        }
    )["mcp_redacted"]
    create = _render(role["create"])
    grants = [s for s in create if s.startswith("GRANT SELECT")]
    assert grants == [
        'GRANT SELECT ("id", "title") ON public."courses_course" TO "{{name}}";',
        'GRANT SELECT ("id", "courseware_id") ON public."courses_courserun" '
        'TO "{{name}}";',
    ]
    assert 'GRANT USAGE ON SCHEMA public TO "{{name}}";' in create
    assert "CONNECTION LIMIT 3" in create[0]
    assert "IN ROLE" not in create[0]
    assert 'ALTER ROLE "{{name}}" SET default_transaction_read_only = on;' in create
    assert "ALTER ROLE \"{{name}}\" SET statement_timeout = '30s';" in create
    assert (
        "ALTER ROLE \"{{name}}\" SET idle_in_transaction_session_timeout = '60s';"
        in create
    )
    assert not any("ALL TABLES" in s for s in create)


def test_redacted_role_revocation_drops_owned_then_user():
    """Revocation joins the user's role, then drops its privileges and the user"""
    role = vault_lib.postgres_redacted_role_statements({"users_user": ["id"]})
    assert _render(role["mcp_redacted"]["revoke"]) == [
        'GRANT "{{name}}" TO CURRENT_USER;',
        'DROP OWNED BY "{{name}}";',
        'DROP USER "{{name}}";',
    ]


def test_redacted_role_merges_with_default_roles():
    """The result merges with postgres_role_statements without clobbering a role"""
    merged = {
        **vault_lib.postgres_role_statements,
        **vault_lib.postgres_redacted_role_statements({"users_user": ["id"]}),
    }
    assert set(merged) == {"admin", "app", "readonly", "mcp_redacted"}


def test_redacted_role_rejects_empty_allowlist():
    """An empty allowlist would issue a credential that can read nothing"""
    with pytest.raises(ValueError, match="at least one table"):
        vault_lib.postgres_redacted_role_statements({})


def test_redacted_role_rejects_table_without_columns():
    """A table with no columns is a mistake, not a grant"""
    with pytest.raises(ValueError, match="no columns"):
        vault_lib.postgres_redacted_role_statements({"users_user": []})


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ('users_user"; DROP TABLE x; --', "id"),
        ("users_user", 'id") ON public.x TO "y'),
        ("Users", "id"),
        ("users_user", "$name"),
        ("public.users_user", "id"),
        ("users_user", ""),
        ("u" * 64, "id"),
    ],
)
def test_redacted_role_rejects_unsafe_identifiers(table, column):
    """Identifiers that could inject SQL or Template placeholders are refused"""
    with pytest.raises(ValueError, match="Invalid Postgres identifier"):
        vault_lib.postgres_redacted_role_statements({table: [column]})
