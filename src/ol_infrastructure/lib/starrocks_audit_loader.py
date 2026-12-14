"""StarRocks' AuditLoader plugin: the FE's query log, loaded into a table.

OpenMetadata's StarRocks usage and lineage sources read the query log from
``starrocks_audit_db__.starrocks_audit_tbl__``. The plugin loads the same events
the FE writes to fe.audit.log into ``audit_log_raw``, and that name is a view
over it. The view leaves out the cost columns and masks catalog DDL, and the
plugin's filter drops catalog DDL before it is loaded, because StarRocks before
4.1.9 audits ``iceberg.catalog.oauth2.credential`` and the other REST catalog
properties in plain text (upstream #82692 was closed unmerged). 4.1.9 masks the
keys in CredentialUtil.CREDENTIAL_KEYS (StarRocks#83307), and the filter stays
for any credential property that list misses.

The install records the zip's path, and every FE extracts the plugin from that
path again each time it starts (plugin_dir is not on a volume), so the zip has
to be on every FE, including a follower restored onto a new volume. The
applications/starrocks stack mounts it from a Secret, since its plugin.conf holds
the loader user's password, and rolls the FEs when the zip changes: StarRocks
checks no checksum for a local zip, so a reinstall could load a copy the kubelet
had not yet updated. substructure/starrocks runs the SQL.
"""

import io
import re
import zipfile
from pathlib import Path

AUDIT_DATABASE = "starrocks_audit_db__"
RAW_TABLE = "audit_log_raw"
# OpenMetadata reads this name; it is not configurable there.
OPENMETADATA_VIEW = "starrocks_audit_tbl__"
LOADER_USER = "ol_audit_loader"
# Reads the view. Only OpenMetadata's Vault role grants it: batch_readonly is
# also mit-learn's, and the view holds every user's query text.
AUDIT_READER_ROLE = "audit_reader"
PLUGIN_NAME = "AuditLoader"
PLUGIN_MOUNT_DIR = "/opt/starrocks/fe/ol-plugins"
PLUGIN_ZIP_NAME = "auditloader.zip"
PLUGIN_ZIP_PATH = f"{PLUGIN_MOUNT_DIR}/{PLUGIN_ZIP_NAME}"

# AuditLoader 5.0.0 (its plugin.properties), for StarRocks 3.3.11 and later,
# as published at https://releases.starrocks.io/resources/auditloader.zip on
# 2025-08-28. That URL is not versioned, so the zip is kept here rather than
# downloaded on every deploy.
UPSTREAM_ZIP = (
    Path(__file__).parents[1] / "applications" / "starrocks" / "files" / PLUGIN_ZIP_NAME
)

# Days of audit partitions kept.
RETENTION_DAYS = 30

# Applied by Stream Load's `where` before a row is stored. It can only test
# columns, and none says what kind of statement a row is, so it matches the
# text. It also drops a query that merely mentions "create ... catalog".
CATALOG_DDL_FILTER = (
    "lower(stmt) not like '%create%catalog%' and lower(stmt) not like '%alter%catalog%'"
)

# Every entry's timestamp. With it and stored (uncompressed) entries, the same
# inputs build the same bytes on any machine, so the FEs roll only when the
# plugin or its config changes. Deflate output differs between zlib builds.
_ZIP_DATE_TIME = (2025, 1, 1, 0, 0, 0)
# Java Properties strips leading spaces and reads the file as ISO-8859-1, and a
# quote would survive StarRocks' IDENTIFIED BY redaction in the audit log.
_PASSWORD_PATTERN = re.compile(r"[A-Za-z0-9._-]+")


def plugin_conf(password: str) -> str:
    """Render the plugin.conf the zip carries.

    Each FE loads to itself, through its own HTTP port.

    :param password: The loader user's password.
    :returns: plugin.conf's text.
    :rtype: str
    :raises ValueError: If the password has a character outside
        ``[A-Za-z0-9._-]``.
    """
    if not _PASSWORD_PATTERN.fullmatch(password):
        msg = (
            "The AuditLoader password may only hold letters, digits, '.', '_' and '-'."
        )
        raise ValueError(msg)
    settings = {
        "max_batch_size": "52428800",
        "max_batch_interval_sec": "30",
        "max_stmt_length": "1048576",
        "frontend_host_port": "127.0.0.1:8030",
        "qe_slow_log_ms": "5000",
        "max_queue_size": "1000",
        "database": AUDIT_DATABASE,
        "table": RAW_TABLE,
        "user": LOADER_USER,
        "password": password,
        "secret_key": "",
        "filter": CATALOG_DDL_FILTER,
        "uninstall_timeout": "5000",
    }
    return "".join(f"{key}={value}\n" for key, value in settings.items())


def build_plugin_zip(upstream: bytes, password: str) -> bytes:
    """Rebuild the upstream zip with our plugin.conf in place of its own.

    :param upstream: The verified upstream zip.
    :param password: The loader user's password.
    :returns: The zip to install, the same bytes for the same inputs.
    :rtype: bytes
    """
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(upstream)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as target,
    ):
        for name in sorted(source.namelist()):
            content = (
                plugin_conf(password).encode()
                if name == "plugin.conf"
                else source.read(name)
            )
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            target.writestr(info, content)
    return output.getvalue()


def setup_sql() -> str:
    """Return the SQL that creates the audit database, table and OpenMetadata view.

    The columns follow StarRocks' audit table layout. AuditLoader 5.0.0 loads
    neither ``errorMessage`` nor ``QueriedRelations``, so both stay NULL.
    """
    # Built from module constants only, so S608 has no input to worry about.
    return f"""\
CREATE DATABASE IF NOT EXISTS {AUDIT_DATABASE};
CREATE TABLE IF NOT EXISTS {AUDIT_DATABASE}.{RAW_TABLE} (
  `queryId` VARCHAR(64), `timestamp` DATETIME NOT NULL, `queryType` VARCHAR(12),
  `clientIp` VARCHAR(32), `user` VARCHAR(64), `authorizedUser` VARCHAR(64),
  `resourceGroup` VARCHAR(64), `catalog` VARCHAR(32), `db` VARCHAR(96),
  `state` VARCHAR(8), `errorCode` VARCHAR(512),
  `errorMessage` VARCHAR(1048576) NULL, `queryTime` BIGINT, `scanBytes` BIGINT,
  `scanRows` BIGINT, `returnRows` BIGINT, `cpuCostNs` BIGINT,
  `memCostBytes` BIGINT, `stmtId` INT, `isQuery` TINYINT, `feIp` VARCHAR(128),
  `stmt` VARCHAR(1048576), `digest` VARCHAR(32), `planCpuCosts` DOUBLE,
  `planMemCosts` DOUBLE, `pendingTimeMs` BIGINT,
  `candidateMVs` VARCHAR(65533) NULL, `hitMvs` VARCHAR(65533) NULL,
  `QueriedRelations` ARRAY<VARCHAR(65533)> NULL, `warehouse` VARCHAR(32) NULL
) ENGINE = OLAP
DUPLICATE KEY (`queryId`, `timestamp`, `queryType`)
PARTITION BY date_trunc('day', `timestamp`)
PROPERTIES ("partition_live_number" = "{RETENTION_DAYS}");
CREATE OR REPLACE VIEW {AUDIT_DATABASE}.{OPENMETADATA_VIEW} AS
SELECT `queryId`, `timestamp`, `queryType`, `clientIp`, `user`, `authorizedUser`,
  `resourceGroup`, `catalog`, `db`, `state`, `errorCode`, `queryTime`,
  `scanBytes`, `scanRows`, `returnRows`, `isQuery`, `feIp`,
  CASE WHEN lower(`stmt`)
         REGEXP '(create|alter)[[:space:]]+(external[[:space:]]+)?catalog'
       THEN '<catalog DDL redacted>' ELSE `stmt` END AS `stmt`,
  `digest`, `QueriedRelations`, `warehouse`
FROM {AUDIT_DATABASE}.{RAW_TABLE};
GRANT SELECT ON VIEW {AUDIT_DATABASE}.{OPENMETADATA_VIEW} TO ROLE {AUDIT_READER_ROLE};
"""  # noqa: S608


def loader_user_sql(password: str) -> str:
    """Return the SQL that creates the loader user, or resets its password.

    The user can only insert into the raw table. The plugin logs its HTTP
    Authorization header when a load fails, so a password read from an FE log
    can write audit rows but not read anyone's queries.

    :param password: The loader user's password, the one in plugin.conf.
    """
    plugin_conf(password)
    return f"""\
CREATE USER IF NOT EXISTS '{LOADER_USER}'@'%' IDENTIFIED BY '{password}';
ALTER USER '{LOADER_USER}'@'%' IDENTIFIED BY '{password}';
GRANT INSERT ON TABLE {AUDIT_DATABASE}.{RAW_TABLE} TO USER '{LOADER_USER}'@'%';
"""


# QA's hand-made loader user held SELECT as well.
LOADER_REVOKE_SQL = (
    f"REVOKE SELECT ON TABLE {AUDIT_DATABASE}.{RAW_TABLE}"  # noqa: S608
    f" FROM USER '{LOADER_USER}'@'%';"
)


INSTALL_SQL = f"INSTALL PLUGIN FROM '{PLUGIN_ZIP_PATH}';"


UNINSTALL_SQL = f"UNINSTALL PLUGIN {PLUGIN_NAME};"
