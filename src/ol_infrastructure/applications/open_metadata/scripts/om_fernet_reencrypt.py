"""Re-encrypt every Fernet value in OpenMetadata's database with the primary key.

``FERNET_KEY`` is a comma-separated list. The server encrypts with the first key
and decrypts with any of them, so a key is replaced by putting the new one first,
running this, and then dropping the old one.

OpenMetadata's own ``openmetadata-ops.sh migrate-secrets`` rewrites service
connections, bot users, ingestion pipelines and automation workflows only. System
settings, alert destinations, workflow sinks, login sessions and the older
versions kept in ``entity_extension`` stay on the old key, so dropping it after
that command would make them unreadable. This looks at every text and JSON column
instead.

It is safe beside a running server that already has both keys. An update applies
only if the column still holds the text that was read, so a concurrent write is
kept. The server can also copy an old value into a table that was already scanned
(a new version row, for example), so passes over every column repeat until one
finds nothing left to move.

It exits non-zero while any value is not on the primary key, so the old key can be
dropped once it has succeeded. Binary columns are checked but not rewritten: a
value on another key there is reported as unreadable.
"""

import base64
import os
import re
import sys
from collections import Counter

import psycopg2
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from psycopg2 import sql

# A Fernet token is URL-safe base64 of a 0x80 version byte and a 64-bit timestamp
# whose high bytes are zero, so it always starts with gAAAA.
TOKEN_PATTERN = re.compile(r"fernet:(gAAAA[A-Za-z0-9_-]+=*)")
MAX_PASSES = 5
FETCH_BATCH_ROWS = 500
# OpenMetadata always has this table, and old versions of encrypted settings are in it.
EXPECTED_TABLE = "entity_extension"

# pg_catalog rather than information_schema, which leaves out tables this user
# cannot read. Here the SELECT on such a table fails instead.
_COLUMNS_SQL = """
SELECT c.relname, a.attname, t.typname
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
WHERE n.nspname = current_schema()
  AND c.relkind = 'r'
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND a.attgenerated = ''
  AND t.typname IN ('text', 'varchar', 'json', 'jsonb', 'bytea')
ORDER BY c.relname, a.attname
"""
_SELECT_BINARY_SQL = (
    "SELECT ctid::text, {column} FROM {table} "
    "WHERE position('fernet:'::bytea IN {column}) > 0"
)
_SELECT_SQL = (
    "SELECT ctid::text, {column}::text FROM {table} WHERE {column}::text LIKE %s"
)
_UPDATE_SQL = (
    "UPDATE {table} SET {column} = %s::{type} "
    "WHERE ctid = %s::tid AND {column}::text = %s"
)


def columns_to_scan(connection) -> list[tuple[str, str, str]]:
    """List every column that can hold a Fernet value.

    :returns: Table name, column name and type of each column.
    :rtype: list[tuple[str, str, str]]
    :raises RuntimeError: If OpenMetadata's tables are not in the current schema. A
        scan of nothing would otherwise report every value as moved.
    """
    with connection.cursor() as cursor:
        cursor.execute(_COLUMNS_SQL)
        columns = cursor.fetchall()
    connection.commit()
    if EXPECTED_TABLE not in {table for table, _, _ in columns}:
        msg = f"{EXPECTED_TABLE} is not in the current schema, so nothing was checked"
        raise RuntimeError(msg)
    return columns


def parse_keys(raw: str) -> list[Fernet]:
    """Build one Fernet per key, accepting the forms OpenMetadata does.

    :param raw: The comma-separated ``FERNET_KEY`` value. Keys may be in either
        base64 alphabet, with or without padding.
    :returns: The keys in order, primary first.
    :rtype: list[Fernet]
    """
    keys = []
    for part in raw.split(","):
        unpadded = part.strip().rstrip("=").replace("+", "-").replace("/", "_")
        decoded = base64.urlsafe_b64decode(unpadded + "=" * (-len(unpadded) % 4))
        keys.append(Fernet(base64.urlsafe_b64encode(decoded)))
    return keys


def reencrypt(text: str, keys: list[Fernet]) -> tuple[str, int, int]:
    """Move every token in a column value onto the primary key.

    :param text: The column value as text.
    :param keys: The keys, primary first.
    :returns: The new text, how many tokens moved, and how many no key decrypts.
    :rtype: tuple[str, int, int]
    """
    primary, any_key = keys[0], MultiFernet(keys)
    outcomes: Counter[str] = Counter()

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1).encode()
        try:
            primary.decrypt(token)
        except InvalidToken:
            pass
        else:
            return match.group(0)
        try:
            plaintext = any_key.decrypt(token)
        except InvalidToken:
            outcomes["unreadable"] += 1
            return match.group(0)
        outcomes["moved"] += 1
        return f"fernet:{primary.encrypt(plaintext).decode()}"

    return TOKEN_PATTERN.sub(_replace, text), outcomes["moved"], outcomes["unreadable"]


def _check_binary_column(
    connection, table: str, column: str, keys: list[Fernet]
) -> tuple[int, int, int]:
    """Count the tokens in a binary column that are not on the primary key.

    :returns: Zero moved, zero skipped, and the tokens on any other key.
    :rtype: tuple[int, int, int]
    """
    unreadable = 0
    with connection.cursor(name="fernet_values") as reader:
        reader.itersize = FETCH_BATCH_ROWS
        reader.execute(
            sql.SQL(_SELECT_BINARY_SQL).format(
                table=sql.Identifier(table), column=sql.Identifier(column)
            )
        )
        for ctid, value in reader:
            text = bytes(value).decode("latin-1")
            _, _, row_unreadable = reencrypt(text, keys[:1])
            if row_unreadable:
                print(f"{table}.{column} ctid {ctid}: not on the primary key")  # noqa: T201
            unreadable += row_unreadable
    connection.commit()
    return 0, 0, unreadable


def _reencrypt_column(
    connection, table: str, column: str, column_type: str, keys: list[Fernet]
) -> tuple[int, int, int]:
    """Run one pass over a column.

    :returns: Tokens moved, rows a concurrent write kept from being updated, and
        tokens no key decrypts.
    :rtype: tuple[int, int, int]
    """
    if column_type == "bytea":
        return _check_binary_column(connection, table, column, keys)
    names = {
        "table": sql.Identifier(table),
        "column": sql.Identifier(column),
        "type": sql.Identifier(column_type),
    }
    select = sql.SQL(_SELECT_SQL).format(**names)
    update = sql.SQL(_UPDATE_SQL).format(**names)
    moved = skipped = unreadable = 0
    # A named cursor streams the rows, because entity_extension can be large.
    with (
        connection.cursor(name="fernet_values") as reader,
        connection.cursor() as writer,
    ):
        reader.itersize = FETCH_BATCH_ROWS
        reader.execute(select, ("%fernet:%",))
        for ctid, text in reader:
            new_text, row_moved, row_unreadable = reencrypt(text, keys)
            if row_unreadable:
                print(f"{table}.{column} ctid {ctid}: no key decrypts it")  # noqa: T201
            unreadable += row_unreadable
            if not row_moved:
                continue
            writer.execute(update, (new_text, ctid, text))
            if writer.rowcount:
                moved += row_moved
            else:
                skipped += 1
    connection.commit()
    return moved, skipped, unreadable


def reencrypt_all(
    connection, columns: list[tuple[str, str, str]], keys: list[Fernet]
) -> None:
    """Pass over every column until a whole pass finds nothing left to move.

    :param columns: Table name, column name and type of each column to scan.
    :param keys: The keys, primary first.
    :raises RuntimeError: If any value is still not on the primary key.
    """
    for _ in range(MAX_PASSES):
        totals: Counter[str] = Counter()
        for table, column, column_type in columns:
            moved, skipped, unreadable = _reencrypt_column(
                connection, table, column, column_type, keys
            )
            if moved or skipped or unreadable:
                print(  # noqa: T201
                    f"{table}.{column}: {moved} re-encrypted, "
                    f"{skipped} rows to retry, {unreadable} unreadable"
                )
            totals.update(changed=moved + skipped, unreadable=unreadable)
        if not totals["changed"]:
            break
    else:
        msg = f"values were still moving after {MAX_PASSES} passes"
        raise RuntimeError(msg)
    if totals["unreadable"]:
        msg = f"{totals['unreadable']} values are not readable with the primary key"
        raise RuntimeError(msg)


def main() -> None:
    """Re-encrypt every Fernet value in the database."""
    keys = parse_keys(os.environ["FERNET_KEY"])
    connection = psycopg2.connect(
        host=os.environ["OM_DB_HOST"],
        port=os.environ["OM_DB_PORT"],
        dbname=os.environ["OM_DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_USER_PASSWORD"],
        sslmode="require",
    )
    try:
        columns = columns_to_scan(connection)
        print(f"scanning {len(columns)} columns")  # noqa: T201
        reencrypt_all(connection, columns, keys)
    finally:
        connection.close()
    print("[ok]   every Fernet value is on the primary key")  # noqa: T201


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"[fail] {exc}", file=sys.stderr)  # noqa: T201
        sys.exit(1)
