"""StarRocks GRANTs and REVOKEs that scope governance roles to data lake layers.

Every Iceberg catalog over the lake, Glue or Gravitino, renders its governance
role grants here from ``data_lake_access``, the mapping Gravitino's own grants
are built from. The layer-scoped roles read the lake only through the Gravitino
catalog, where dbt also applies each model's grants. The Glue catalogs answer
every user with the FE's IRSA role, so any grant to those roles there would be
a way around Gravitino's per-user enforcement; they keep only the catalog-wide
roles. The Glue catalogs can't go altogether: a Vault-issued machine user
carries no Keycloak token, and a write through the Gravitino catalog commits
as its bootstrap principal.

StarRocks GRANTs are additive, so narrowing the mapping does nothing to a role
that already holds a grant. ``layer_scoped_revokes_sql`` revokes everything a
layer-scoped role may not hold on the Gravitino catalog, and
``glue_catalog_revokes_sql`` everything it holds on a Glue catalog. StarRocks
4.1.7 has no REVOKE IF EXISTS and
fails a REVOKE of a privilege the role does not hold, so those statements run
through ``revoke_step``, which tolerates exactly that error.

A per-database grant on an external catalog stores the database name without
resolving it, so none of this needs the catalog to be reachable, and a grant
naming a layer database that does not exist yet takes effect once it does.
"""

from ol_infrastructure.lib.data_lake_access import (
    CATALOG_WIDE_WRITE_ROLES,
    DATA_LAKE_LAYERS,
    GOVERNANCE_LAYER_ACCESS,
    GOVERNANCE_TABLE_ACCESS,
    RETIRED_TABLE_ACCESS,
    layer_database,
)

# What StarRocks 4.1.7 says when a REVOKE names a privilege the role lacks, e.g.
# "ERROR 1064 (HY000) at line 3: There is no such grant defined on ALL TABLES IN
# ALL DATABASES".
NO_SUCH_GRANT_ERROR = "There is no such grant defined on"


def _in_catalog(catalog: str, statements: list[str]) -> list[str]:
    return [f"SET CATALOG {catalog};", *statements, "SET CATALOG default_catalog;"]


def layer_scoped_grants_sql(catalog: str, env_suffix: str) -> str:
    """Render SELECT on each layer and single table a governance role may read.

    SELECT only, whatever ``data_lake_access`` says: no layer-scoped role is
    given ``write`` today, and a write through the Gravitino catalog would
    commit as its bootstrap credential rather than the user. A role the mapping
    gives no layer and no table gets no USAGE either.

    A table grant on an external catalog stores the table's name without
    resolving it (StarRocks ``TablePEntryObject.getTableUUID``), so it survives
    dbt re-creating the table and can name one that does not exist yet.

    :param catalog: The StarRocks catalog name.
    :param env_suffix: The environment suffix of the lake the catalog reads,
        e.g. ``qa``.

    :returns: The statements, switching back to default_catalog after each role.
    :rtype: str
    """
    statements: list[str] = []
    for role, layers in GOVERNANCE_LAYER_ACCESS.items():
        table_layers = GOVERNANCE_TABLE_ACCESS.get(role, {})
        if not layers and not table_layers:
            continue
        statements.append(f"GRANT USAGE ON CATALOG {catalog} TO ROLE {role};")
        statements.extend(
            _in_catalog(
                catalog,
                [
                    *(
                        "GRANT SELECT ON ALL TABLES IN DATABASE "
                        f"{layer_database(env_suffix, layer)} TO ROLE {role};"
                        for layer in layers
                    ),
                    *(
                        "GRANT SELECT ON TABLE "
                        f"{layer_database(env_suffix, layer)}.{table} TO ROLE {role};"
                        for layer, tables in table_layers.items()
                        for table in tables
                    ),
                ],
            )
        )
    return "\n".join(statements)


def catalog_wide_grants_sql(catalog: str) -> str:
    """Render SELECT on the whole catalog for the catalog-wide roles.

    :param catalog: The StarRocks catalog name.

    :returns: The statements, switching back to default_catalog after each role.
    :rtype: str
    """
    statements: list[str] = []
    for role in CATALOG_WIDE_WRITE_ROLES:
        statements.append(f"GRANT USAGE ON CATALOG {catalog} TO ROLE {role};")
        statements.extend(
            _in_catalog(
                catalog,
                [f"GRANT SELECT ON ALL TABLES IN ALL DATABASES TO ROLE {role};"],
            )
        )
    return "\n".join(statements)


def governance_grants_sql(catalog: str, env_suffix: str) -> str:
    """Render SELECT grants for every governance role on the Gravitino catalog.

    The catalog-wide roles read the whole catalog and the rest read their
    layers. A read-only Glue catalog grants only ``catalog_wide_grants_sql``.

    SELECT-only does not hold for roles that also hold the built-in
    ``db_admin`` (ol_platform_admin, ol_data_engineer): it carries every
    privilege on every catalog, external ones included, and cannot be revoked
    per catalog. A write by one of them through the Gravitino catalog is
    planned, writes data files with the BE's own S3 access, and then fails at
    commit because the bootstrap principal holds no Gravitino grants, leaving
    orphan files. Both roles already write through the Glue catalog, so this is
    no new data access. db_admin also lets them DROP the Gravitino catalog,
    which drops every grant on it and is not re-created until a trigger
    changes, or ALTER its URI or token endpoint, which redirects the credential
    and every user's token.

    :param catalog: The StarRocks catalog name.
    :param env_suffix: The environment suffix of the lake the catalog reads,
        e.g. ``qa``.

    :returns: The statements, switching back to default_catalog after each role.
    :rtype: str
    """
    return "\n".join(
        [catalog_wide_grants_sql(catalog), layer_scoped_grants_sql(catalog, env_suffix)]
    )


def layer_scoped_revokes_sql(catalog: str, env_suffix: str) -> str:
    """Render REVOKEs of the grants a layer-scoped role may not hold.

    That is SELECT on all databases, which the Glue catalogs granted every
    governance role before they were scoped and which also covers every
    developer's dbt schemas; SELECT on each layer the mapping does not give the
    role; SELECT on each table in ``RETIRED_TABLE_ACCESS``; and USAGE on the
    catalog for a role given no layer and no table. Most of these name a grant
    the role does not hold, so run them with ``revoke_step``. A REVOKE on a
    whole layer leaves a single-table grant in it alone, since StarRocks
    revokes only the exact object named.

    Only roles and layers in today's mapping are covered. A role taken out of
    ``GOVERNANCE_LAYER_ACCESS``, a table deleted from ``GOVERNANCE_TABLE_ACCESS``
    rather than moved to ``RETIRED_TABLE_ACCESS``, a layer taken out of
    ``DATA_LAKE_LAYERS``, or a role moved there from
    ``CATALOG_WIDE_WRITE_ROLES`` (which also holds ALL and db_admin) keeps what
    it held and needs a manual REVOKE.

    :param catalog: The StarRocks catalog name.
    :param env_suffix: The environment suffix of the lake the catalog reads,
        e.g. ``qa``.

    :returns: The statements, switching back to default_catalog after each role.
    :rtype: str
    """
    # S608 reads "FROM ROLE" as a query. Every interpolation is a role name from
    # data_lake_access or a database layer_database validated.
    statements: list[str] = []
    for role, layers in GOVERNANCE_LAYER_ACCESS.items():
        statements.extend(
            _in_catalog(
                catalog,
                [
                    f"REVOKE SELECT ON ALL TABLES IN ALL DATABASES FROM ROLE {role};",  # noqa: S608
                    *(
                        "REVOKE SELECT ON ALL TABLES IN DATABASE "  # noqa: S608
                        f"{layer_database(env_suffix, layer)} FROM ROLE {role};"
                        for layer in DATA_LAKE_LAYERS
                        if layer not in layers
                    ),
                    *(
                        "REVOKE SELECT ON TABLE "  # noqa: S608
                        f"{layer_database(env_suffix, layer)}.{table}"
                        f" FROM ROLE {role};"
                        for layer, tables in RETIRED_TABLE_ACCESS.get(role, {}).items()
                        for table in tables
                    ),
                ],
            )
        )
        if not layers and role not in GOVERNANCE_TABLE_ACCESS:
            statements.append(f"REVOKE USAGE ON CATALOG {catalog} FROM ROLE {role};")
    return "\n".join(statements)


def glue_catalog_revokes_sql(catalog: str, env_suffix: str) -> str:
    """Render REVOKEs of every grant a layer-scoped role can hold on a Glue catalog.

    The layer-scoped roles read through the Gravitino catalog only, so on a Glue
    catalog they lose SELECT on all databases, on every layer, on every single
    table the mapping grants or has retired, and USAGE on the catalog. Most name
    a grant the role does not hold, so run them with ``revoke_step``.

    A table grant this mapping never named (e.g. a dbt per-model grant on the
    Glue catalog, or a table dropped from the mapping without moving it to
    ``RETIRED_TABLE_ACCESS``) is not covered, and still reads the table:
    StarRocks checks catalog USAGE for SET CATALOG, not for a fully qualified
    SELECT. Revoke one by hand. On 2026-12-08 neither QA nor production had any.

    :param catalog: The StarRocks catalog name.
    :param env_suffix: The environment suffix of the lake the catalog reads,
        e.g. ``qa``.

    :returns: The statements, switching back to default_catalog after each role.
    :rtype: str
    """
    # S608 reads "FROM ROLE" as a query; see layer_scoped_revokes_sql.
    statements: list[str] = []
    for role in GOVERNANCE_LAYER_ACCESS:
        table_layers = (
            GOVERNANCE_TABLE_ACCESS.get(role, {}),
            RETIRED_TABLE_ACCESS.get(role, {}),
        )
        statements.extend(
            _in_catalog(
                catalog,
                [
                    f"REVOKE SELECT ON ALL TABLES IN ALL DATABASES FROM ROLE {role};",  # noqa: S608
                    *(
                        "REVOKE SELECT ON ALL TABLES IN DATABASE "  # noqa: S608
                        f"{layer_database(env_suffix, layer)} FROM ROLE {role};"
                        for layer in DATA_LAKE_LAYERS
                    ),
                    *(
                        "REVOKE SELECT ON TABLE "  # noqa: S608
                        f"{layer_database(env_suffix, layer)}.{table}"
                        f" FROM ROLE {role};"
                        for tables_by_layer in table_layers
                        for layer, tables in tables_by_layer.items()
                        for table in tables
                    ),
                ],
            )
        )
        statements.append(f"REVOKE USAGE ON CATALOG {catalog} FROM ROLE {role};")
    return "\n".join(statements)


def revoke_step(mysql_client: str, sql_env_var: str) -> str:
    """Render a shell step that runs REVOKEs, failing only on unexpected errors.

    ``--force`` carries on past each failing statement and makes the client
    exit 0 whatever happened, so the step reads the errors itself and fails on
    any but ``NO_SUCH_GRANT_ERROR``, which includes not being able to connect.

    :param mysql_client: The client invocation, reading SQL from stdin.
    :param sql_env_var: The environment variable holding the REVOKEs.

    :returns: A brace group that exits non-zero on an unexpected error.
    :rtype: str
    """
    return (
        f"{{ _revoke_errors=$(printf '%s' \"${sql_env_var}\""
        f" | {mysql_client} --force 2>&1 >/dev/null"
        f" | grep '^ERROR' | grep -v '{NO_SUCH_GRANT_ERROR}');"
        ' [ -z "$_revoke_errors" ]'
        " || { printf '%s\\n' \"$_revoke_errors\" >&2; false; }; }"
    )
