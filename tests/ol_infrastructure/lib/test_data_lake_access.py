"""Superset and the lake engines grant a role the same single tables.

StarRocks and Gravitino render single-table grants from GOVERNANCE_TABLE_ACCESS.
Superset reads each role's allowed_datasets from ol_governance_roles.json, which
ol-superset roles sync turns into dataset permissions. The two are kept by hand,
so this holds them equal.
"""

import json
from pathlib import Path

import pytest

from ol_infrastructure.lib import data_lake_access
from ol_infrastructure.lib.data_lake_access import (
    CATALOG_WIDE_WRITE_ROLES,
    DATA_LAKE_LAYERS,
    GOVERNANCE_TABLE_ACCESS,
    SUPERSET_ONLY_DATASET_ROLES,
    LakeAccess,
    layer_database,
    validate_governance_access,
)

GOVERNANCE_ROLES_JSON = (
    Path(data_lake_access.__file__).parents[1]
    / "applications"
    / "superset"
    / "ol_governance_roles.json"
)


def _superset_allowed_datasets() -> dict[str, set[str]]:
    roles = json.loads(GOVERNANCE_ROLES_JSON.read_text())
    return {
        role["name"]: set(role["allowed_datasets"])
        for role in roles
        if role.get("allowed_datasets")
    }


def test_superset_allowed_datasets_match_table_access() -> None:
    expected = {
        role: {
            f"{layer_database('production', layer)}.{table}"
            for layer, tables in table_layers.items()
            for table in tables
        }
        for role, table_layers in GOVERNANCE_TABLE_ACCESS.items()
    }
    engine_backed = {
        role: datasets
        for role, datasets in _superset_allowed_datasets().items()
        if role not in SUPERSET_ONLY_DATASET_ROLES
    }
    assert engine_backed == expected


def test_superset_only_roles_are_dataset_scoped() -> None:
    # A schema-wide grant would hand them every dataset in the layer, most of
    # which no RLS policy narrows. require_rls makes ol-superset refuse a
    # listed dataset that no RLS filter for the role covers.
    roles = {
        role["name"]: role for role in json.loads(GOVERNANCE_ROLES_JSON.read_text())
    }
    for role in SUPERSET_ONLY_DATASET_ROLES:
        assert roles[role].get("allowed_schemas") == []
        assert roles[role].get("allowed_datasets")
        assert roles[role].get("require_rls") is True


@pytest.mark.parametrize(
    ("superset_only", "layer_access"),
    [
        (("ol_instructor",), {"ol_instructor": {"mart": LakeAccess.read}}),
        # Catalog-wide roles have no GOVERNANCE_LAYER_ACCESS entry; a typo'd
        # name has none either.
        (("ol_data_engineer",), {}),
        (("ol_instructr",), {}),
    ],
)
def test_superset_only_roles_with_lake_access_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    superset_only: tuple[str, ...],
    layer_access: dict[str, dict[str, LakeAccess]],
) -> None:
    monkeypatch.setattr(data_lake_access, "SUPERSET_ONLY_DATASET_ROLES", superset_only)
    monkeypatch.setitem(
        data_lake_access.GOVERNANCE_LAYER_ACCESS,
        "ol_instructor",
        layer_access.get("ol_instructor", {}),
    )
    with pytest.raises(ValueError, match="only through Superset RLS"):
        validate_governance_access()


def test_superset_allowed_schemas_are_lake_layers() -> None:
    # Any other schema hands a role a non-lake database's datasets, e.g.
    # `public` on the Superset Metadata DB.
    lake_schemas = {layer_database("production", layer) for layer in DATA_LAKE_LAYERS}
    roles = json.loads(GOVERNANCE_ROLES_JSON.read_text())
    stray = {
        role["name"]: sorted(set(role.get("allowed_schemas", [])) - lake_schemas)
        for role in roles
    }
    assert {role: schemas for role, schemas in stray.items() if schemas} == {}


@pytest.mark.parametrize(
    ("table_access", "message"),
    [
        ({"ol_platform_admin": {"mart": ("t",)}}, "not a layer-scoped role"),
        ({"ol_commerce_operations": {"gold": ("t",)}}, "unknown layers"),
        ({"ol_business_analyst": {"mart": ("t",)}}, "reads \\['mart'\\] whole"),
        ({"ol_commerce_operations": {"mart": ()}}, "empty or invalid"),
        ({"ol_commerce_operations": {"mart": ("t; DROP",)}}, "empty or invalid"),
        ({"ol_instructor": {"mart": ("t",)}}, "only through Superset RLS"),
    ],
)
def test_invalid_table_access_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    table_access: dict[str, dict[str, tuple[str, ...]]],
    message: str,
) -> None:
    monkeypatch.setattr(data_lake_access, "GOVERNANCE_TABLE_ACCESS", table_access)
    with pytest.raises(ValueError, match=message):
        validate_governance_access()


@pytest.mark.parametrize(
    ("retired", "message"),
    [
        (
            {"ol_commerce_operations": {"mart": ("marts__combined__orders",)}},
            "both granted and retired",
        ),
        ({"ol_platform_admin": {"mart": ("t",)}}, "not a layer-scoped role"),
        ({"ol_commerce_operations": {"gold": ("t",)}}, "unknown layers"),
        ({"ol_commerce_operations": {"mart": ("t; DROP",)}}, "empty or invalid"),
    ],
)
def test_invalid_retired_tables_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    retired: dict[str, dict[str, tuple[str, ...]]],
    message: str,
) -> None:
    monkeypatch.setattr(data_lake_access, "RETIRED_TABLE_ACCESS", retired)
    with pytest.raises(ValueError, match=message):
        validate_governance_access()


def test_no_role_reaches_the_superset_metadata_db() -> None:
    """Either global grant opens every database in SQL Lab, Superset's own included.

    ol-superset roles sync revokes a global grant a role's definition doesn't
    list, so keeping them out of this file keeps them off the live roles.
    """
    roles = json.loads(GOVERNANCE_ROLES_JSON.read_text())
    global_grants = {"all_database_access", "all_datasource_access"}
    assert {
        role["name"]: listed
        for role in roles
        if (
            listed := global_grants
            & {p["permission"]["name"] for p in role.get("permissions", [])}
        )
    } == {}
    assert [
        role["name"]
        for role in roles
        if "Superset Metadata DB" in role.get("allowed_databases", [])
    ] == []


def test_only_catalog_wide_roles_reach_starrocks_in_sql_lab() -> None:
    """Superset queries StarRocks as the Vault ``readonly`` user, not as the person.

    ``readonly`` reads every database in the lake catalog: raw, the IRx tables and
    every developer's dbt schemas. SQL Lab access to the database hands a role all
    of that, so only roles that already read the whole catalog on StarRocks may
    hold it. See "Superset keeps one service identity per database" in ADR 0012.
    """
    roles = json.loads(GOVERNANCE_ROLES_JSON.read_text())
    holders = {
        role["name"]
        for role in roles
        if "StarRocks - Lakehouse" in role.get("allowed_databases", [])
    }
    # An empty set means the database name no longer matches, which would pass
    # the subset check for every role.
    assert holders
    assert holders <= set(CATALOG_WIDE_WRITE_ROLES)
