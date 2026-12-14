import io
import zipfile

import pytest

from ol_infrastructure.lib import starrocks_audit_loader as audit_loader

PASSWORD = "s3cr3t-Value_1.x"  # noqa: S105  # pragma: allowlist secret


def _entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _conf(data: bytes) -> dict[str, str]:
    text = _entries(data)["plugin.conf"].decode()
    return dict(line.split("=", 1) for line in text.splitlines())


def test_vendored_zip_is_auditloader_5():
    entries = _entries(audit_loader.UPSTREAM_ZIP.read_bytes())

    assert set(entries) == {"auditloader.jar", "plugin.conf", "plugin.properties"}
    properties = entries["plugin.properties"].decode()
    assert "name=AuditLoader" in properties
    assert "version=5.0.0" in properties


def test_build_plugin_zip_replaces_only_plugin_conf():
    upstream = audit_loader.UPSTREAM_ZIP.read_bytes()

    built = _entries(audit_loader.build_plugin_zip(upstream, PASSWORD))

    for name, content in _entries(upstream).items():
        if name != "plugin.conf":
            assert built[name] == content


def test_plugin_conf_loads_to_the_raw_table_as_the_loader_user():
    conf = _conf(
        audit_loader.build_plugin_zip(audit_loader.UPSTREAM_ZIP.read_bytes(), PASSWORD)
    )

    assert conf["database"] == audit_loader.AUDIT_DATABASE
    assert conf["table"] == audit_loader.RAW_TABLE
    assert conf["user"] == audit_loader.LOADER_USER
    assert conf["password"] == PASSWORD
    assert conf["frontend_host_port"] == "127.0.0.1:8030"
    assert conf["filter"] == audit_loader.CATALOG_DDL_FILTER


def test_build_plugin_zip_is_deterministic():
    upstream = audit_loader.UPSTREAM_ZIP.read_bytes()

    first = audit_loader.build_plugin_zip(upstream, PASSWORD)

    assert audit_loader.build_plugin_zip(upstream, PASSWORD) == first
    assert audit_loader.build_plugin_zip(upstream, PASSWORD + "x") != first


@pytest.mark.parametrize("password", ["", "a\\b", "a\nb", " lead", "a'b", "naïve"])
def test_plugin_conf_refuses_passwords_outside_the_safe_set(password):
    with pytest.raises(ValueError, match="AuditLoader password"):
        audit_loader.plugin_conf(password)


def test_loader_user_sql_refuses_an_unsafe_password():
    with pytest.raises(ValueError, match="AuditLoader password"):
        audit_loader.loader_user_sql("a'b")


def test_build_plugin_zip_stores_entries_uncompressed():
    built = audit_loader.build_plugin_zip(
        audit_loader.UPSTREAM_ZIP.read_bytes(), PASSWORD
    )

    with zipfile.ZipFile(io.BytesIO(built)) as archive:
        assert {info.compress_type for info in archive.infolist()} == {
            zipfile.ZIP_STORED
        }


def test_loader_user_can_only_insert():
    sql = audit_loader.loader_user_sql(PASSWORD)

    assert f"IDENTIFIED BY '{PASSWORD}'" in sql
    assert (
        "GRANT INSERT ON TABLE starrocks_audit_db__.audit_log_raw"
        " TO USER 'ol_audit_loader'@'%';"
    ) in sql
    assert "SELECT" not in sql
    assert audit_loader.LOADER_REVOKE_SQL == (
        "REVOKE SELECT ON TABLE starrocks_audit_db__.audit_log_raw"
        " FROM USER 'ol_audit_loader'@'%';"
    )


def test_setup_sql_exposes_only_the_view_to_audit_reader():
    sql = audit_loader.setup_sql()

    assert "CREATE TABLE IF NOT EXISTS starrocks_audit_db__.audit_log_raw" in sql
    assert '"partition_live_number" = "30"' in sql
    grant = (
        "GRANT SELECT ON VIEW starrocks_audit_db__.starrocks_audit_tbl__"
        " TO ROLE audit_reader;"
    )
    assert grant in sql
    assert "GRANT" not in sql.replace(grant, "")
    # mit-learn's warehouse pull also holds batch_readonly.
    assert "batch_readonly" not in sql


def test_install_sql_names_the_mounted_zip():
    assert audit_loader.INSTALL_SQL == (
        "INSTALL PLUGIN FROM '/opt/starrocks/fe/ol-plugins/auditloader.zip';"
    )
