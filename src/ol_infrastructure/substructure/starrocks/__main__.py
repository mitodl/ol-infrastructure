"""Configure Vault dynamic database credentials and StarRocks cluster state.

StarRocks exposes a MySQL-compatible protocol on port 9030 (the FE query port).
The built-in Vault MySQL plugin cannot be used because StarRocks only supports
COM_STMT_PREPARE for SELECT statements, returning error 1295 for all DDL and
privilege-management statements (CREATE USER, GRANT, DROP USER). Vault's MySQL
plugin uses COM_STMT_PREPARE for all creation/revocation statements, causing a
nil-pointer panic in the plugin.

Instead, we use a custom database plugin (vault-plugin-database-starrocks) that
sends all statements via COM_QUERY (db.ExecContext with no bind parameters),
which StarRocks supports for all statement types.

The plugin binary must be present at /var/lib/vault/plugins/ on the Vault server
before this stack is applied.  The Vault AMI build downloads it automatically.

Privilege model: native StarRocks roles (readonly / app / admin) own the full
privilege definitions and are created by the roles-setup Command resource below.
Vault-issued dynamic users are assigned the matching native role at creation time
via GRANT <role> TO USER, keeping the Vault create statements minimal.

Connectivity: Vault must be able to reach the StarRocks FE MySQL port (9030)
over the VPC. Configure starrocks:fe_host to an internally routable address
(e.g. an internal NLB DNS name or a stable VPC-accessible hostname).
The SQL setup Command resources require the mysql client on the Pulumi runner
(Concourse worker) and network access to the same NLB endpoint.
"""

import hashlib
import json
import re
from pathlib import Path

import pulumi
import pulumi_command as command
import pulumi_vault as vault
from pulumi import Config, InvokeOptions, ResourceOptions, export
from pulumi_vault.generic.get_secret import get_secret_output as vault_get_secret_output

from bridge.lib.magic_numbers import ONE_MONTH_SECONDS, SECONDS_IN_ONE_DAY
from bridge.lib.versions import VAULT_PLUGIN_STARROCKS_SHA256
from ol_infrastructure.lib import pulumi_projects
from ol_infrastructure.lib import starrocks_audit_loader as audit_loader
from ol_infrastructure.lib.aws.eks_helper import setup_k8s_provider
from ol_infrastructure.lib.aws.iam_helper import query_engine_lake_access
from ol_infrastructure.lib.data_lake_access import GOVERNANCE_ROLES
from ol_infrastructure.lib.ol_types import (
    Application,
    BusinessUnit,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
    require_stack_output_value,
)
from ol_infrastructure.lib.vault import setup_vault_provider
from ol_infrastructure.substructure.starrocks.gravitino_catalog import (
    CREDENTIAL_PLACEHOLDER,
    GravitinoCatalog,
    catalog_name,
)
from ol_infrastructure.substructure.starrocks.group_sync_job import (
    GROUP_PROVIDER_ADMIN_ROLE,
    create_group_sync_job,
)
from ol_infrastructure.substructure.starrocks.lake_grants import (
    catalog_wide_grants_sql,
    glue_catalog_revokes_sql,
    governance_grants_sql,
    layer_scoped_revokes_sql,
    revoke_step,
)
from ol_infrastructure.substructure.starrocks.resource_groups import (
    Classifier,
    QueryQueueSettings,
    ResourceGroup,
    ResourceGroupLimits,
)

_vault_provider = setup_vault_provider()
stack_info = parse_stack()
starrocks_config = Config("starrocks")

env_name = f"data-{stack_info.env_suffix}"
# Each environment (dev/qa/ci/production) runs its own, entirely separate Vault
# deployment (vault-qa.odl.mit.edu, vault-production.odl.mit.edu, ...), so the
# mount path itself doesn't need an env suffix -- the Vault server it lives in
# already provides that scoping.
mount_point = "database-starrocks"

cluster_stack = make_stack_reference(pulumi_projects.EKS, f"data.{stack_info.name}")
_kube_config_raw = require_stack_output_value(cluster_stack, "kube_config")
_kube_config: str = (
    json.dumps(_kube_config_raw)
    if isinstance(_kube_config_raw, dict)
    else _kube_config_raw
)
setup_k8s_provider(_kube_config)

STARROCKS_MYSQL_PORT = 9030
MAX_TTL = ONE_MONTH_SECONDS * 6
DEFAULT_TTL = ONE_MONTH_SECONDS * 3
# Each admin user holds GRANT admin. Dagster asks for one per connection (and one
# per dbt invocation) and revokes them when the step ends; ol-dbt and
# bin/starrocks-auth ask for one per command. None of them renew. A step pod that
# is killed never revokes, so its admin users lived until the lease or the Vault
# token that created it expired: 3,686 live admin leases in production on
# 2026-12-10, the oldest a month old. A dbt invocation that runs past this TTL
# loses its login partway through. The longest production lakehouse run in the 30
# days to 2026-12-10 was 17.6 h (on Trino, so no admin login).
ADMIN_TTL = SECONDS_IN_ONE_DAY

# Read the FE MySQL NLB hostname and admin password from the applications stack so
# both values stay in sync with the deployed cluster without duplication.
applications_stack = make_stack_reference(
    pulumi_projects.STARROCKS_APP, starrocks_config.require("applications_stack_name")
)
db_host = applications_stack.require_output("fe_mysql_host")
db_admin_password = applications_stack.require_output("root_password_secret")

db_port = starrocks_config.get_int("fe_mysql_port") or STARROCKS_MYSQL_PORT
db_admin_username = starrocks_config.require("db_admin_username")

# Session variables for the users of the roles the batch resource group takes by
# role (admin, batch_readonly), set as user properties when Vault creates the user.
# Only a new user gets them: Vault renews a lease in place, under the same user.
# Dagster's dbt build asks Vault for a new admin user on every build, so it picks
# a change up on its next build. The openmetadata and batch_readonly users
# OpenMetadata and the mit-learn pull hold through VaultDynamicSecrets are
# renewed until the role's max TTL (6 months), so they keep the old values until
# their leases are revoked and reissued.
#   enable_spill: lets aggregations, joins and sorts spill to the CN's disk
#     instead of failing at the process memory limit. QA's dim_course_content
#     asked for 8 GiB on top of 7.9 GB against a 10.4 GB process limit on
#     2026-11-17.
#   new_planner_optimize_timeout: 3000 ms by default. Planning dbt's
#     information_schema read of the Glue raw schema (2,744 tables on QA) took
#     8-15 s on 2026-11-17. dbt reads it whenever it looks up a relation in a
#     source schema.
#   enable_spill_to_remote_storage, spill_storage_volume,
#     disable_spill_to_local_disk: spill straight to SPILL_STORAGE_VOLUME (S3),
#     never to the CN's local spill directory. In the 2026-12-03 full
#     production dev build, three tracking-log models failed together when
#     both CNs' ~380 GB spill directories filled ("acquire size error: dir
#     /opt/starrocks/cn/spill"). Local-first spill with remote fallback did
#     not help: rerun on 2026-12-08 with remote spill on, two of the models
#     failed with the same error and wrote 0 bytes to S3. On 4.1 the CN
#     falls back to S3 only when it allocates a new spill block, and the
#     error comes from a block already on local disk growing. If the volume
#     does not exist, StarRocks turns remote spill off and
#     disable_spill_to_local_disk with it, so spill goes local again.
#   enable_pipeline_event_scheduler: on by default. When a query enters low-memory
#     mode, 4.2.1 can leave local-exchange readers asleep with rows waiting, and
#     the query hangs until its timeout (StarRocks/starrocks#88642). dbt's
#     tfact_certificate build hung this way on 2027-01-01; run as a read-only
#     SELECT that day, it hung in 4 of 4 runs with the scheduler on and took under
#     5 s in 4 of 4 with it off. Materialized view refreshes still run with it
#     on, because a TaskRun resets to the globals. Remove this once we run a
#     release whose LocalExchangeSourceOperator::enter_release_memory_mode()
#     calls notify_all_sources().
SPILL_STORAGE_VOLUME = "spill_volume"
PLANNER_OPTIMIZE_TIMEOUT_MS = 30_000
BATCH_SESSION_PROPERTIES = {
    "session.enable_spill": "true",
    "session.new_planner_optimize_timeout": str(PLANNER_OPTIMIZE_TIMEOUT_MS),
    "session.enable_spill_to_remote_storage": "true",
    "session.spill_storage_volume": SPILL_STORAGE_VOLUME,
    "session.disable_spill_to_local_disk": "true",
    "session.enable_pipeline_event_scheduler": "false",
}
_batch_session_properties_sql = ", ".join(
    f'"{key}" = "{value}"' for key, value in BATCH_SESSION_PROPERTIES.items()
)
_SET_BATCH_SESSION_PROPERTIES = (
    f"ALTER USER '{{{{name}}}}'@'%' SET PROPERTIES ({_batch_session_properties_sql});"
)

# StarRocks-compatible SQL role statements for Vault dynamic credentials.
# Each list entry is executed as a separate statement in the same connection.
#
# Privilege definitions live on the native StarRocks roles (readonly / app /
# admin), which are created and maintained by the roles-setup Command resource
# below.  Vault-issued users are created with a password and then assigned the
# matching native role; dropping the user at revocation time is sufficient.
starrocks_role_statements: dict[str, dict[str, list[str]]] = {
    "readonly": {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            "GRANT readonly TO USER '{{name}}'@'%';",
            "ALTER USER '{{name}}'@'%' DEFAULT ROLE readonly;",
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
    # readonly's privileges under a role of its own, so the batch resource group
    # below can tell batch readers (OpenMetadata, the mit-learn warehouse pull)
    # from Superset. A classifier can only see the session's active role, and a
    # Vault username is random past its prefix.
    "batch_readonly": {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            "GRANT batch_readonly TO USER '{{name}}'@'%';",
            "ALTER USER '{{name}}'@'%' DEFAULT ROLE batch_readonly;",
            _SET_BATCH_SESSION_PROPERTIES,
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
    # OpenMetadata's ingestion jobs: batch_readonly plus audit_reader, which
    # reads the AuditLoader view (lib/starrocks_audit_loader.py). The batch
    # classifier still matches: it checks the session's active roles, and both
    # are active.
    "openmetadata": {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            "GRANT batch_readonly TO USER '{{name}}'@'%';",
            "GRANT audit_reader TO USER '{{name}}'@'%';",
            "ALTER USER '{{name}}'@'%' DEFAULT ROLE batch_readonly, audit_reader;",
            _SET_BATCH_SESSION_PROPERTIES,
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
    "app": {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            "GRANT app TO USER '{{name}}'@'%';",
            "ALTER USER '{{name}}'@'%' DEFAULT ROLE app;",
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
    "admin": {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            "GRANT admin TO USER '{{name}}'@'%';",
            "ALTER USER '{{name}}'@'%' DEFAULT ROLE admin;",
            _SET_BATCH_SESSION_PROPERTIES,
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
    # For the starrocks-group-sync CronJob (group_sync_job.py), to run ALTER GROUP
    # PROVIDER. That needs SECURITY on SYSTEM, which also covers security
    # integrations. Only the starrocks VaultAuth policy names this path, but
    # Dagster's policy reads database-starrocks/creds/*, and the admin role's
    # user_admin can grant group_provider_admin anyway, so this narrows the
    # CronJob's own credential rather than adding a new privilege boundary.
    GROUP_PROVIDER_ADMIN_ROLE: {
        "create": [
            "CREATE USER '{{name}}'@'%' IDENTIFIED BY '{{password}}';",
            f"GRANT {GROUP_PROVIDER_ADMIN_ROLE} TO USER '{{{{name}}}}'@'%';",
            f"ALTER USER '{{{{name}}}}'@'%' DEFAULT ROLE {GROUP_PROVIDER_ADMIN_ROLE};",
        ],
        "revoke": ["DROP USER '{{name}}'@'%';"],
        "renew": [],
        "rollback": [],
    },
}

# Connection URL uses Go MySQL DSN format required by Vault's MySQL plugin.
# Vault substitutes {{username}} and {{password}} with the admin credentials
# at connection time (distinct from {{name}}/{{password}} in role statements
# which are the dynamically-generated credential placeholders).
# db_host is an Output[str] from the applications stack reference, so we
# resolve it via .apply() rather than an f-string.
#
# tls=skip-verify encrypts the connection but skips server certificate name
# verification because Vault connects via the NLB's AWS hostname, which does
# not match the cert's SANs (lakehouse[.qa].starrocks.ol.mit.edu and its
# mysql. name).
ssl_enabled = starrocks_config.get_bool("ssl_enabled") or False
_tls_param = "?tls=skip-verify" if ssl_enabled else ""
connection_url = db_host.apply(
    lambda host: f"{{{{username}}}}:{{{{password}}}}@tcp({host}:{db_port})/{_tls_param}"
)

starrocks_vault_mount = vault.Mount(
    f"starrocks-{stack_info.env_suffix}-vault-database-mount",
    path=mount_point,
    type="database",
    max_lease_ttl_seconds=MAX_TTL,
    default_lease_ttl_seconds=DEFAULT_TTL,
    description=f"Dynamic credentials for StarRocks ({env_name})",
    opts=ResourceOptions(delete_before_replace=True),
)

# Register the custom StarRocks database plugin in Vault's plugin catalog.
# The binary must already be present at /var/lib/vault/plugins/ on the Vault
# server (placed there by the Vault AMI build).
starrocks_plugin = vault.Plugin(
    f"starrocks-{stack_info.env_suffix}-vault-database-plugin",
    type="database",
    name="starrocks-database-plugin",
    command="vault-plugin-database-starrocks",
    sha256=VAULT_PLUGIN_STARROCKS_SHA256,
    opts=ResourceOptions(delete_before_replace=True),
)

# Configure the StarRocks connection using generic.Secret because the Pulumi
# vault provider's SecretBackendConnection resource only supports built-in
# plugin names (mysql, mysql_rds, etc.) via dedicated blocks. Our custom
# plugin is configured by writing directly to the Vault API path.
#
# disable_read=True is required because Vault redacts the password field in GET
# responses, which would cause a perpetual diff on every Pulumi plan.
starrocks_db_connection = vault.generic.Secret(
    f"starrocks-{stack_info.env_suffix}-vault-database-connection",
    path=pulumi.Output.concat(starrocks_vault_mount.path, "/config/starrocks"),
    disable_read=True,
    data_json=pulumi.Output.all(connection_url, db_admin_password).apply(
        lambda args: json.dumps(
            {
                "plugin_name": "starrocks-database-plugin",
                "connection_url": args[0],
                "username": db_admin_username,
                "password": args[1],
                "allowed_roles": sorted(starrocks_role_statements.keys()),
                "verify_connection": (
                    starrocks_config.get_bool("verify_connection") or False
                ),
                "username_template": (
                    '{{printf "v-%.8s-%.8s-%.20s"'
                    " (.DisplayName) (.RoleName) (random 20) | truncate 32}}"
                ),
            }
        )
    ),
    opts=ResourceOptions(
        parent=starrocks_vault_mount,
        delete_before_replace=True,
        depends_on=[starrocks_vault_mount, starrocks_plugin],
    ),
)

vault_database_roles: dict[str, vault.database.SecretBackendRole] = {}
for role_name, role_defs in starrocks_role_statements.items():
    vault_database_roles[role_name] = vault.database.SecretBackendRole(
        f"starrocks-{stack_info.env_suffix}-vault-database-role-{role_name}",
        backend=starrocks_vault_mount.path,
        db_name="starrocks",
        name=role_name,
        creation_statements=role_defs["create"],
        revocation_statements=role_defs["revoke"],
        renew_statements=role_defs["renew"],
        rollback_statements=role_defs["rollback"],
        max_ttl=ADMIN_TTL if role_name == "admin" else MAX_TTL,
        default_ttl=ADMIN_TTL if role_name == "admin" else DEFAULT_TTL,
        opts=ResourceOptions(
            parent=starrocks_db_connection,
            delete_before_replace=True,
            depends_on=[starrocks_db_connection],
        ),
    )

# ============================================================================
# StarRocks SQL setup via local.Command
#
# Each Command resource pipes SQL through the mysql CLI using environment
# variables for credentials (MYSQL_PWD / STARROCKS_HOST) so that secrets
# never appear in the command string, process list, or Pulumi state.
#
# The same SQL is re-applied on both create and update, which is safe because:
#   - CREATE ... IF NOT EXISTS and CREATE ROLE IF NOT EXISTS are no-ops when
#     the object already exists.
#   - GRANT is idempotent in StarRocks (re-granting an existing privilege is
#     silently ignored).
#   - ALTER CATALOG SET patches only the listed properties in-place.
#
# Triggers are a SHA-256 hash of the SQL string; any config change
# (e.g. aws_region) causes the update command to re-run automatically.
# ============================================================================

# MariaDB client (used in the Pulumi runner image) quirks:
#   1. Does not support --ssl-mode=REQUIRED (MySQL 5.7.11+ syntax).
#   2. Does not read MYSQL_PWD from the environment.
#   3. With a password present and --ssl, it verifies the server certificate
#      by default, which fails against internal-CA certs.
#
# Solution: write a --defaults-extra-file at runtime containing the password
# and ssl-verify-server-cert=OFF.  The file is written from $MYSQL_PWD (a
# shell variable expanded from the Pulumi secrets env dict) so the secret
# value is never stored in Pulumi state.  The temp file is removed after the
# mysql invocation regardless of exit status.
_ssl_flag = " --ssl" if ssl_enabled else " --skip-ssl"
_mysql_opts_setup = (
    "_pwfile=$(mktemp)"
    " && printf '[client]\\npassword=%s\\nssl-verify-server-cert=OFF\\n'"
    ' "$MYSQL_PWD" > "$_pwfile"'
)
_mysql_opts_cleanup = '_rc=$?; rm -f "$_pwfile"; exit $_rc'
_mysql_client = (
    f'mysql --defaults-extra-file="$_pwfile" -h"$STARROCKS_HOST" -P{db_port}'
    f" -u{db_admin_username}{_ssl_flag}"
)
# Two stdin-pipe helpers so that multi-statement SQL is always sent through
# COM_QUERY without --force: _exec_sql runs $STARROCKS_SQL (create/update),
# _exec_delete_sql runs $STARROCKS_DELETE_SQL (delete).  Using separate env
# vars lets each Command resource carry both payloads in its environment dict.
_exec_sql = (
    f"{_mysql_opts_setup}"
    f" && printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}"
    f"; {_mysql_opts_cleanup}"
)
_exec_delete_sql = (
    f"{_mysql_opts_setup}"
    f" && printf '%s' \"$STARROCKS_DELETE_SQL\" | {_mysql_client}"
    f"; {_mysql_opts_cleanup}"
)
# Runs $STARROCKS_SQL, then the REVOKEs in $STARROCKS_REVOKE_SQL, which fail
# harmlessly on a grant the role does not hold (see lake_grants.revoke_step).
# The revokes come second so a role never loses a layer it keeps.
_exec_sql_then_revokes = (
    f"{_mysql_opts_setup}"
    f" && printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}"
    f" && {revoke_step(_mysql_client, 'STARROCKS_REVOKE_SQL')}"
    f"; {_mysql_opts_cleanup}"
)

# Environment shared by all Command resources: credentials never appear in the
# create/update/delete strings (they are masked as Pulumi secrets in the env dict).
_mysql_env: dict[str, pulumi.Input[str]] = {
    "MYSQL_PWD": db_admin_password,
    "STARROCKS_HOST": db_host,
}

enable_data_lake = starrocks_config.get_bool("enable_data_lake_integration") or False
oidc_enabled = starrocks_config.get_bool("oidc_enabled") or False
gravitino_catalog_enabled = (
    starrocks_config.get_bool("gravitino_catalog_enabled") or False
)
aws_region = starrocks_config.get("aws_region") or "us-east-1"

# --- Spill storage volume ---------------------------------------------------
# Where BATCH_SESSION_PROPERTIES sends a query's spill once its CN's local spill
# directory is full: the spill bucket applications/starrocks creates. CNs write
# and read it with their IRSA role through the SDK default chain, as fe.conf does
# for the shared-data volume; applications/starrocks grants that role the spill
# bucket and its KMS key in the shared-data-s3-policy. LOCATIONS can't be
# altered, so a new bucket replaces the volume.
_spill_volume_sql = applications_stack.require_output("spill_bucket_name").apply(
    lambda bucket: (
        f"CREATE STORAGE VOLUME IF NOT EXISTS {SPILL_STORAGE_VOLUME}\n"
        "TYPE = S3\n"
        f"LOCATIONS = ('s3://{bucket}/')\n"
        "COMMENT 'Query spill once a CN local spill directory is full'\n"
        "PROPERTIES (\n"
        '    "enabled" = "true",\n'
        f'    "aws.s3.region" = "{aws_region}",\n'
        f'    "aws.s3.endpoint" = "https://s3.{aws_region}.amazonaws.com",\n'
        '    "aws.s3.use_aws_sdk_default_behavior" = "true"\n'
        ");"
    )
)
spill_volume_setup = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-spill-storage-volume",
    create=_exec_sql,
    delete=_exec_delete_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": _spill_volume_sql,
        "STARROCKS_DELETE_SQL": (
            f"DROP STORAGE VOLUME IF EXISTS {SPILL_STORAGE_VOLUME};"
        ),
    },
    triggers=[_spill_volume_sql],
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[starrocks_db_connection],
    ),
)

# Remote spill for every session that starts from the global defaults rather
# than BATCH_SESSION_PROPERTIES: OIDC logins (no StarRocks user to carry
# properties, e.g. developers' starrocks_dev_* builds), Vault readonly and app
# users, and async materialized view refreshes (a TaskRun resets to the
# globals). enable_spill stays off globally, so these reach only statements
# that spill anyway:
#   - INSERTs into Iceberg and Hive tables and FILES(): while
#     enable_connector_sink_spill is set (the default), InsertPlanner turns
#     enable_spill on for the statement and leaves the remote spill variables
#     as they are. The 2026-12-03 OIDC dev build filled cn-0's and cn-1's
#     ~380 GB local spill directories that way.
#   - async MV refreshes, which spill while the FE's
#     enable_materialized_view_spill is on (the default).
# Both kinds spill straight to S3, for the reason on BATCH_SESSION_PROPERTIES.
spill_remote_globals_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-spill-remote-globals",
    create=_exec_sql,
    update=_exec_sql,
    delete=_exec_delete_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": (
            "SET GLOBAL enable_spill_to_remote_storage = true;\n"
            f"SET GLOBAL spill_storage_volume = '{SPILL_STORAGE_VOLUME}';\n"
            "SET GLOBAL disable_spill_to_local_disk = true;"
        ),
        # SessionVariable.java defaults on branch-4.1.
        "STARROCKS_DELETE_SQL": (
            "SET GLOBAL enable_spill_to_remote_storage = false;\n"
            "SET GLOBAL spill_storage_volume = '';\n"
            "SET GLOBAL disable_spill_to_local_disk = false;"
        ),
    },
    # No triggers, for the reason on query_queue_cmd. delete_before_replace
    # keeps a replace from ending on the old resource's reset. depends_on puts
    # the delete (back to the defaults) before the volume's DROP.
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[spill_volume_setup],
    ),
)

# Automatic materialized view rewrite, off for every session. Every MV here is
# read by name and created with enable_query_rewrite = false (ol-data-platform
# dbt_project.yml), but on 4.1.8 and 4.1.9 the planner still collects every MV
# related to a query's tables and filters them one by one (MVPreprocess /
# MVChooseCandidates), reading enable_query_rewrite inside that filter. On
# production on 2026-12-14 that took 392 ms of a 633 ms plan for count(*) on
# dim_course_run; with this off the whole optimizer took 1 ms. Under the
# 2026-12-11 dev build's load it took 3.3 s of 3.6 s and failed a unique test on
# tfact_grade at the 3 s new_planner_optimize_timeout. SET GLOBAL reaches only
# new connections, so pooled ones keep rewrite on until they reconnect.
mv_rewrite_globals_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-mv-rewrite-globals",
    create=_exec_sql,
    update=_exec_sql,
    delete=_exec_delete_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": "SET GLOBAL enable_materialized_view_rewrite = false;",
        # SessionVariable.java default on branch-4.1.
        "STARROCKS_DELETE_SQL": "SET GLOBAL enable_materialized_view_rewrite = true;",
    },
    # No triggers, for the reason on query_queue_cmd.
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[starrocks_db_connection],
    ),
)

# The batch users' planner limit, for every other session too (Superset,
# ol-analytics-api, OIDC logins). It is a session variable, so fe.conf can't set it.
# With MV rewrite off, what still hits the 3 s default on production is a lookup in
# information_schema.tables (mostly Superset's), which lists the Glue schema while
# planning: 31 of those failed from 2026-12-14 to 2026-12-17, and nothing else did.
# A connection opened before this runs keeps 3 s until it reconnects.
planner_timeout_global_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-planner-timeout-global",
    create=_exec_sql,
    update=_exec_sql,
    delete=_exec_delete_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": (
            f"SET GLOBAL new_planner_optimize_timeout = {PLANNER_OPTIMIZE_TIMEOUT_MS};"
        ),
        # SessionVariable.java default on branch-4.1.
        "STARROCKS_DELETE_SQL": "SET GLOBAL new_planner_optimize_timeout = 3000;",
    },
    # No triggers, for the reason on query_queue_cmd.
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[starrocks_db_connection],
    ),
)

# --- Iceberg catalogs -------------------------------------------------------
# Each instance registers its own lake's catalog, and production also registers
# QA's so the QA mirror (ol-data-platform lakehouse/assets/qa_mirror.py) can write
# into it. CI registers QA's read-only, for slim data CI to defer to QA
# relations. The grants below give every role only SELECT there, but they are
# not what stops CI writing QA's lake: admin, ol_platform_admin and
# ol_data_engineer also hold db_admin. The control is IAM, since CI's IRSA role
# holds only QA's read-only policy. QA does not get production's: its IRSA role is
# explicitly denied every production Glue resource
# (cross_environment_glue_denial), so the catalog and the grants below would only
# advertise reads that fail (RFC 12711 step 7).
#
# Removing an environment from this list deletes its Command, which runs the
# DROP CATALOG below.
#
# CREATE IF NOT EXISTS is idempotent: it is a no-op when the catalog
# already exists with any set of properties.  Do not change _catalog_sql to
# change a property: its hash is the Command's trigger, so a change replaces
# the Command, which runs DROP CATALOG, and dropping a catalog also drops
# every grant on it.  roles_setup_cmd would not re-run to restore them
# because its own SQL is unchanged.  Properties that have to change after
# creation go in _catalog_mutable_props below, applied in place with
# ALTER CATALOG ... SET.
#
# Credential chain: on EKS with IRSA the pod already has AWS_ROLE_ARN +
# AWS_WEB_IDENTITY_TOKEN_FILE injected, and the AWS SDK default chain resolves
# them without a second sts:AssumeRole call.  Setting iam_role_arn here would
# cause StarRocks to attempt a nested AssumeRole and fail with a 403.
#
# use_instance_profile=false with no explicit key only reaches that chain for
# the Glue client and Iceberg's own S3 FileIO.  StarRocks treats the S3
# credential as unset (AwsCloudCredential.validate() is false), so it never
# configures the Hadoop S3A filesystem the FE uses to stat a location, and
# CREATE DATABASE ... PROPERTIES("location" = ...) fails with a 403 on
# getFileStatus.  aws.s3.use_aws_sdk_default_behavior names the default chain
# explicitly so both paths use the IRSA role.
#
# enable_iceberg_metadata_cache=false: with the cache on, each FE keeps serving
# the snapshot it last loaded after another engine (dlt/pyiceberg, Trino)
# commits, for about 52-58s on QA's Glue catalog, and each FE refreshes on its
# own. A dbt build that starts inside that window builds on the previous load and
# its tests pass. With it off, every FE read the new snapshot on its first query.
# The cost is planning time: EXPLAIN on QA's large raw tables went from about
# 45 ms to 250-320 ms per query.
_DATA_LAKE_ACCESS = query_engine_lake_access(stack_info.env_suffix)
catalog_setups: list[command.local.Command] = []
_MACHINE_ROLES = ("readonly", "app", "admin")
_catalog_mutable_props = {
    "aws.s3.use_aws_sdk_default_behavior": "true",
    "enable_iceberg_metadata_cache": "false",
}
_iceberg_roles_sql = ""
_iceberg_revokes_sql = ""
if enable_data_lake:
    _catalog_conn_props = (
        f'    "aws.glue.use_instance_profile" = "false",\n'
        f'    "aws.glue.region" = "{aws_region}",\n'
        f'    "aws.s3.use_instance_profile" = "false",\n'
        f'    "aws.s3.region" = "{aws_region}"'
    )

    for _catalog_env, _catalog_access in _DATA_LAKE_ACCESS.items():
        _catalog_name = f"ol_data_lake_{_catalog_env}"
        _catalog_sql = (
            f"CREATE EXTERNAL CATALOG IF NOT EXISTS {_catalog_name}\n"
            f"COMMENT 'MIT OL Data Lake {_catalog_env.capitalize()} Iceberg Catalog"
            f" (AWS Glue)'\n"
            f"PROPERTIES(\n"
            f'    "type" = "iceberg",\n'
            f'    "iceberg.catalog.type" = "glue",\n'
            f"{_catalog_conn_props}\n"
            f");"
        )
        catalog_setups.append(
            command.local.Command(
                f"starrocks-{stack_info.env_suffix}-catalog-setup-{_catalog_env}",
                create=_exec_sql,
                update=_exec_sql,
                delete=_exec_delete_sql,
                environment={
                    **_mysql_env,
                    "STARROCKS_SQL": _catalog_sql,
                    "STARROCKS_DELETE_SQL": f"DROP CATALOG IF EXISTS {_catalog_name};",
                },
                triggers=[hashlib.sha256(_catalog_sql.encode()).hexdigest()],
                opts=ResourceOptions(
                    delete_before_replace=True,
                    depends_on=[starrocks_db_connection],
                ),
            )
        )
        _catalog_props_sql = (
            f"ALTER CATALOG {_catalog_name} SET ("
            + ", ".join(
                f'"{key}" = "{value}"' for key, value in _catalog_mutable_props.items()
            )
            + ");"
        )
        command.local.Command(
            f"starrocks-{stack_info.env_suffix}-catalog-properties-{_catalog_env}",
            create=_exec_sql,
            update=_exec_sql,
            environment={**_mysql_env, "STARROCKS_SQL": _catalog_props_sql},
            # The catalog's hash is here so that a replaced (dropped and
            # re-created) catalog gets its properties applied again.
            triggers=[
                hashlib.sha256(_catalog_props_sql.encode()).hexdigest(),
                hashlib.sha256(_catalog_sql.encode()).hexdigest(),
            ],
            opts=ResourceOptions(depends_on=[catalog_setups[-1]]),
        )
        # The layer-scoped governance roles read through the Gravitino catalog
        # only (lake_grants.py), so a Glue catalog grants them nothing.
        _iceberg_revokes_sql += "\n" + glue_catalog_revokes_sql(
            _catalog_name, _catalog_env
        )
        if _catalog_access == "read":
            _iceberg_roles_sql += "".join(
                f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE {_role};"
                f"\nSET CATALOG {_catalog_name};"
                f"\nGRANT SELECT ON ALL TABLES IN ALL DATABASES TO ROLE {_role};"
                f"\nSET CATALOG default_catalog;"
                for _role in _MACHINE_ROLES
            )
            _iceberg_roles_sql += "\n" + catalog_wide_grants_sql(_catalog_name)
            continue
        _iceberg_roles_sql += (
            f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE readonly;"
            f"\nSET CATALOG {_catalog_name};"
            f"\nGRANT SELECT ON ALL TABLES IN ALL DATABASES TO ROLE readonly;"
            f"\nSET CATALOG default_catalog;"
            f"\n"
            f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE app;"
            f"\nSET CATALOG {_catalog_name};"
            "\nGRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN ALL DATABASES"
            " TO ROLE app;"
            f"\nSET CATALOG default_catalog;"
            f"\n"
            f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE admin;"
            f"\nSET CATALOG {_catalog_name};"
            f"\nGRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE admin;"
            f"\nSET CATALOG default_catalog;"
            f"\n"
            f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE ol_platform_admin;"
            f"\nSET CATALOG {_catalog_name};"
            f"\nGRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE ol_platform_admin;"
            f"\nGRANT ALL ON ALL DATABASES TO ROLE ol_platform_admin;"
            f"\nSET CATALOG default_catalog;"
            f"\n"
            f"\nGRANT USAGE ON CATALOG {_catalog_name} TO ROLE ol_data_engineer;"
            f"\nSET CATALOG {_catalog_name};"
            f"\nGRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE ol_data_engineer;"
            f"\nGRANT ALL ON ALL DATABASES TO ROLE ol_data_engineer;"
            f"\nSET CATALOG default_catalog;"
        )

# --- Native StarRocks roles -------------------------------------------------
# Permanent roles for OIDC-authenticated users and direct database access.
# These parallel the Vault dynamic credential roles (readonly / app / admin)
# but are database-level roles rather than per-session Vault-issued users.
#
# GRANT is idempotent in StarRocks: re-granting an existing privilege is a
# no-op, so this block is safe to re-apply on every `pulumi up`.
#
# Iceberg catalog grants are appended when enable_data_lake_integration is
# true.  SET CATALOG switches the session context so the subsequent table-level
# GRANT applies to the Iceberg catalog's databases rather than default_catalog.
#
# The layer-scoped governance roles' lake grants are reconciled whenever
# roles_setup_cmd runs, which is when its SQL changes (data_lake_access, the
# layers or the catalogs): it also revokes what lake_grants.py says they may
# not hold, so narrowing data_lake_access takes effect. An unchanged apply
# skips it, so a grant restored by hand stays until the next change or a
# `pulumi up --replace` of the Command. The same goes for the revoke of
# ol_instructor's default_catalog read (_base_revokes_sql below) and of the
# serving roles' ALL DATABASES grants (_serving_revokes_sql). Every other
# GRANT here is additive. If enable_data_lake_integration is later set to
# false, or a catalog is dropped from query_engine_lake_access, the grants
# already on the roles are NOT
# revoked, and removing them takes a manual REVOKE.
_base_roles_sql = """\
-- Machine-access roles assigned to Vault-issued ephemeral service accounts.
-- These are referenced by the vault.database.SecretBackendRole resources above.
CREATE ROLE IF NOT EXISTS readonly;
CREATE ROLE IF NOT EXISTS app;
CREATE ROLE IF NOT EXISTS admin;
-- batch_readonly inherits every readonly grant, the Iceberg catalog grants
-- included. It exists only to classify its users into the batch resource group.
CREATE ROLE IF NOT EXISTS batch_readonly;
GRANT readonly TO ROLE batch_readonly;
-- audit_reader: SELECT on the AuditLoader view (every user's query text), held
-- only by OpenMetadata's Vault users. Created on every stack because the
-- openmetadata Vault role grants it whether or not the AuditLoader is enabled.
CREATE ROLE IF NOT EXISTS audit_reader;
-- group_provider_admin: held only by the group sync CronJob's Vault user, to run
-- ALTER GROUP PROVIDER (group_sync_job.py).
CREATE ROLE IF NOT EXISTS group_provider_admin;
GRANT SECURITY ON SYSTEM TO ROLE group_provider_admin;

-- Governance roles for OIDC-authenticated human users.  Names match the
-- Keycloak ol-starrocks-client roles exactly for 1:1 claim-to-role mapping.
-- Iceberg catalog grants are appended per-catalog when
-- enable_data_lake_integration is true, scoped per layer by
-- ol_infrastructure.lib.data_lake_access.
CREATE ROLE IF NOT EXISTS ol_platform_admin;
CREATE ROLE IF NOT EXISTS ol_data_engineer;
CREATE ROLE IF NOT EXISTS ol_data_analyst;
CREATE ROLE IF NOT EXISTS ol_researcher;
CREATE ROLE IF NOT EXISTS ol_instructor;
CREATE ROLE IF NOT EXISTS ol_business_analyst;
-- ol_commerce_operations and ol_learner_support read single lake tables (orders;
-- the learner lookup) and nothing in default_catalog, so they have no grant below.
CREATE ROLE IF NOT EXISTS ol_commerce_operations;
CREATE ROLE IF NOT EXISTS ol_learner_support;

GRANT cluster_admin TO ROLE admin;
GRANT db_admin TO ROLE admin;
GRANT user_admin TO ROLE admin;
GRANT USAGE ON CATALOG default_catalog TO ROLE admin;
GRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE admin;
GRANT ALL ON ALL DATABASES TO ROLE admin;

-- ol_platform_admin: full cluster management + governance oversight
GRANT cluster_admin TO ROLE ol_platform_admin;
GRANT db_admin TO ROLE ol_platform_admin;
GRANT user_admin TO ROLE ol_platform_admin;
GRANT USAGE ON CATALOG default_catalog TO ROLE ol_platform_admin;
GRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE ol_platform_admin;
GRANT ALL ON ALL DATABASES TO ROLE ol_platform_admin;

-- ol_data_engineer: pipeline development; full data access, no cluster admin
GRANT db_admin TO ROLE ol_data_engineer;
GRANT USAGE ON CATALOG default_catalog TO ROLE ol_data_engineer;
GRANT ALL ON ALL TABLES IN ALL DATABASES TO ROLE ol_data_engineer;
GRANT ALL ON ALL DATABASES TO ROLE ol_data_engineer;"""

# The StarRocks-native databases in default_catalog that people and services
# read: the dbt b2b_analytics and b2b_learner_records groups (ol-data-platform
# dbt_project.yml builds no other native database). The dbt layers live in the
# lake, where access is per layer (Iceberg catalog grants above).
#
# The non-admin roles read these by name, not ALL DATABASES, so any other
# database in default_catalog stays private until it is granted on its own.
# StarRocks has no deny, and a database such as an AuditLoader audit table,
# which holds every user's query text, has to stay out of reach of these
# roles. The databases are created here, IF NOT EXISTS, because a
# database grant fails on a database that does not exist yet (an empty FE after
# a rebuild). Nothing drops them: roles_setup_cmd has no delete step, so a
# replacement never touches the tables and MVs in them.
#
# Each grant comes in a pair because MATERIALIZED VIEW is its own privilege
# object type, for reads and for creation: an ALL TABLES grant does not reach an
# MV, so without the second these roles cannot read b2b_analytics.mv_b2b_*, and
# app needs CREATE TABLE and CREATE MATERIALIZED VIEW on each database to build
# the dbt models. admin, ol_platform_admin and ol_data_engineer need none of
# these: db_admin covers every database and MV.
#
# b2b_learner_records holds individually identifying learner records (names and
# email addresses) for ol-analytics-api's b2b_learner_records tenant, which
# reads them as app. app is the only role below that reads it. Superset
# (readonly), the batch readers (batch_readonly, which inherits readonly) and
# the governance roles read b2b_analytics only, because none of them goes
# through the tenant's consent checks. The database moves from app to a role of
# the tenant's own once per-tenant users exist.
SERVING_DATABASES = ("b2b_analytics", "b2b_learner_records")
_AGGREGATES_ONLY = ("b2b_analytics",)
# Role -> its table privileges, and the SERVING_DATABASES it reads. app also
# writes, for `ol-dbt starrocks` builds from a laptop.
_SERVING_GRANTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "readonly": ("SELECT", _AGGREGATES_ONLY),
    "app": ("SELECT, INSERT, UPDATE, DELETE", SERVING_DATABASES),
    "ol_data_analyst": ("SELECT", _AGGREGATES_ONLY),
    "ol_researcher": ("SELECT", _AGGREGATES_ONLY),
    "ol_business_analyst": ("SELECT", _AGGREGATES_ONLY),
}
_serving_grants_sql = "\n".join(
    [
        *(f"CREATE DATABASE IF NOT EXISTS {db};" for db in SERVING_DATABASES),
        *(
            statement
            for role, (privileges, databases) in _SERVING_GRANTS.items()
            for statement in (
                f"GRANT USAGE ON CATALOG default_catalog TO ROLE {role};",
                *(
                    f"GRANT {privileges} ON ALL TABLES IN DATABASE {db} TO ROLE {role};"
                    f"\nGRANT SELECT ON ALL MATERIALIZED VIEWS IN DATABASE {db}"
                    f" TO ROLE {role};"
                    for db in databases
                ),
            )
        ),
        *(
            f"GRANT CREATE TABLE ON DATABASE {db} TO ROLE app;"
            f"\nGRANT CREATE MATERIALIZED VIEW ON DATABASE {db} TO ROLE app;"
            for db in SERVING_DATABASES
        ),
    ]
)
# These roles held the same privileges ON ALL ... IN ALL DATABASES until
# 2026-12, and every one of them held them IN DATABASE b2b_learner_records until
# the grants above were narrowed. StarRocks revokes only the exact object named,
# so the ALL DATABASES revokes leave the per-database grants above in place.
_serving_revokes_sql = "\n".join(
    [
        *(
            f"REVOKE {privileges} ON ALL TABLES IN ALL DATABASES FROM ROLE {role};"  # noqa: S608
            f"\nREVOKE SELECT ON ALL MATERIALIZED VIEWS IN ALL DATABASES"
            f" FROM ROLE {role};"
            for role, (privileges, _) in _SERVING_GRANTS.items()
        ),
        *(
            f"REVOKE {privileges} ON ALL TABLES IN DATABASE {db} FROM ROLE {role};"  # noqa: S608
            f"\nREVOKE SELECT ON ALL MATERIALIZED VIEWS IN DATABASE {db}"
            f" FROM ROLE {role};"
            for role, (privileges, databases) in _SERVING_GRANTS.items()
            for db in SERVING_DATABASES
            if db not in databases
        ),
    ]
)

_roles_sql = _base_roles_sql + "\n\n" + _serving_grants_sql + _iceberg_roles_sql
# ol_instructor read every database in default_catalog until 2026-12. Instructors
# get their course data through Superset under instructor RLS, which a direct
# StarRocks login bypasses, and b2b_analytics aggregates every organization.
# These run first, while the session is still in default_catalog.
_base_revokes_sql = """\
REVOKE SELECT ON ALL MATERIALIZED VIEWS IN ALL DATABASES FROM ROLE ol_instructor;
REVOKE SELECT ON ALL TABLES IN ALL DATABASES FROM ROLE ol_instructor;
REVOKE USAGE ON CATALOG default_catalog FROM ROLE ol_instructor;"""
_revokes_sql = _base_revokes_sql + "\n" + _serving_revokes_sql + _iceberg_revokes_sql
_role_deps: list[pulumi.Resource] = [starrocks_db_connection, *catalog_setups]

# Valid Keycloak ol-starrocks-client role names.  These match StarRocks role
# names 1:1 so no translation is needed when creating OIDC user accounts.
_GOVERNANCE_ROLES: frozenset[str] = frozenset(GOVERNANCE_ROLES)

# Allowlist for OIDC usernames before they are interpolated into SQL string
# literals, so quotes, backslashes, whitespace and control characters never
# reach the generated CREATE USER / GRANT statements. It is StarRocks 4.1's own
# rule (FeNameFormat.checkUserName), which a Keycloak user id (a UUID) passes,
# so a name StarRocks would refuse fails here rather than at the deploy's SQL.
# Java's \w is ASCII-only, hence re.ASCII.
_OIDC_USERNAME_RE = re.compile(r"^\w{1,64}/?[.\w-]{0,63}$", re.ASCII)

# No delete step. Dropping a StarRocks role revokes it from every user that
# holds it, and nothing re-grants roles to Vault-issued users that already
# exist. This resource is replaced whenever _roles_sql changes (Production
# recorded replacements on 2026-08-12 and 2026-09-03); each replacement ran a
# DROP ROLE delete step and left the Superset and MIT Learn credentials with
# no role at all. The roles therefore outlive this resource and must be
# dropped by hand if that is ever wanted.
roles_setup_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-roles-setup",
    create=_exec_sql_then_revokes,
    update=_exec_sql_then_revokes,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": _roles_sql,
        "STARROCKS_REVOKE_SQL": _revokes_sql,
    },
    triggers=[
        hashlib.sha256(_roles_sql.encode()).hexdigest(),
        hashlib.sha256(_revokes_sql.encode()).hexdigest(),
    ],
    opts=ResourceOptions(depends_on=_role_deps),
)

# --- Gravitino Iceberg REST catalog -----------------------------------------
# The catalog people query through with their own identity; see
# gravitino_catalog.py. It registers this environment's Gravitino catalog only.
#
# Same create/alter split as the Glue catalogs above, with one difference: the
# CREATE has to carry the bootstrap credential, since it cannot initialize
# without one. Its trigger hashes the SQL with a placeholder in the credential's
# place, so a rotated secret changes only STARROCKS_SQL. That runs `update`
# rather than a replacement: CREATE IF NOT EXISTS does nothing, and the
# properties Command, whose SQL also changed, sets the new credential with
# ALTER CATALOG. The catalog and its grants stay. StarRocks builds the new
# connector before swapping it in, so a bad credential fails the ALTER and
# leaves the old one serving.
#
# Unlike the Glue catalogs' grants, these re-run whenever the catalog is
# re-created (its hash is in their trigger). Like them, they revoke what
# lake_grants.py says a layer-scoped role may not hold.
if gravitino_catalog_enabled:
    _gravitino = make_stack_reference(
        pulumi_projects.GRAVITINO_APP, stack_info.name
    ).require_output("gravitino")
    _gravitino_client = vault_get_secret_output(
        path="secret-operations/sso/gravitino-catalog",
        with_lease_start_time=False,
        opts=InvokeOptions(provider=_vault_provider),
    )
    _gravitino_catalog: pulumi.Output[GravitinoCatalog] = pulumi.Output.all(
        _gravitino,
        _gravitino_client.data,
        applications_stack.require_output("gravitino_catalog_tls"),
    ).apply(
        lambda args: GravitinoCatalog(
            name=catalog_name(stack_info.env_suffix),
            uri=args[0]["iceberg_rest_uri"],
            warehouse=args[0]["catalog"],
            oauth2_server_uri=f"{args[1]['url']}/protocol/openid-connect/token",
            aws_region=aws_region,
            tls_configurer_impl=args[2]["configurer_impl"],
            tls_ca_file=args[2]["ca_file"],
        )
    )
    _bootstrap_credential: pulumi.Output[str] = pulumi.Output.secret(
        _gravitino_client.data.apply(lambda d: f"{d['client_id']}:{d['client_secret']}")
    )
    _gravitino_create_hash = _gravitino_catalog.apply(
        lambda c: hashlib.sha256(c.create_trigger_sql().encode()).hexdigest()
    )
    gravitino_catalog_setup = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-gravitino-catalog-setup",
        create=_exec_sql,
        update=_exec_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": pulumi.Output.all(
                _gravitino_catalog, _bootstrap_credential
            ).apply(lambda args: args[0].create_sql(args[1])),
            "STARROCKS_DELETE_SQL": (
                f"DROP CATALOG IF EXISTS {catalog_name(stack_info.env_suffix)};"
            ),
        },
        triggers=_gravitino_create_hash.apply(lambda h: [h]),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[starrocks_db_connection],
        ),
    )
    command.local.Command(
        f"starrocks-{stack_info.env_suffix}-gravitino-catalog-properties",
        create=_exec_sql,
        update=_exec_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": pulumi.Output.all(
                _gravitino_catalog, _bootstrap_credential
            ).apply(lambda args: args[0].alter_sql(args[1])),
        },
        triggers=pulumi.Output.all(_gravitino_catalog, _gravitino_create_hash).apply(
            lambda args: [
                hashlib.sha256(
                    args[0].alter_sql(CREDENTIAL_PLACEHOLDER).encode()
                ).hexdigest(),
                args[1],
            ]
        ),
        opts=ResourceOptions(depends_on=[gravitino_catalog_setup]),
    )
    _gravitino_grants_sql = governance_grants_sql(
        catalog_name(stack_info.env_suffix), stack_info.env_suffix
    )
    _gravitino_revokes_sql = layer_scoped_revokes_sql(
        catalog_name(stack_info.env_suffix), stack_info.env_suffix
    )
    # No delete step: dropping the catalog drops its grants.
    command.local.Command(
        f"starrocks-{stack_info.env_suffix}-gravitino-catalog-grants",
        create=_exec_sql_then_revokes,
        update=_exec_sql_then_revokes,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _gravitino_grants_sql,
            "STARROCKS_REVOKE_SQL": _gravitino_revokes_sql,
        },
        triggers=_gravitino_create_hash.apply(
            lambda h: [
                hashlib.sha256(_gravitino_grants_sql.encode()).hexdigest(),
                hashlib.sha256(_gravitino_revokes_sql.encode()).hexdigest(),
                h,
            ]
        ),
        opts=ResourceOptions(depends_on=[gravitino_catalog_setup, roles_setup_cmd]),
    )

# --- Resource groups and query queue (ADR 0012 decision 3) -----------------
# One cluster per environment serves both interactive and batch traffic, so
# isolation comes from resource groups: OSS 4.1 stubs multi-warehouse and CN
# groups. Classification is by the session's active role, because that is the
# only identity that separates the consumers. The user classifier is an exact
# match, and a Vault-issued username ends in random characters.
#
# Who holds which active role today:
#   readonly        Superset; mitxonline's migrate_edx_data command (Production)
#   app             ol-analytics-api; `ol-dbt starrocks` from a laptop defaults
#                   to it too
#   admin           Dagster: the lakehouse dbt build. Its REFRESH MATERIALIZED
#                   VIEW does not land here: an MV task run sets its session
#                   resource_group to the MV's property, else default_mv_wg.
#   batch_readonly  OpenMetadata's ingestion jobs (with audit_reader, which no
#                   classifier names) and the mit-learn warehouse pull
#   governance      OIDC-authenticated people, from the file group provider
#
# Interactive takes only SELECTs, so a write from any of those principals falls
# through to the type-only INSERT classifier and lands in batch. That relies on
# the FE choosing the satisfied classifier with the highest weight: role plus
# query_type (2.1) beats query_type alone (1.1), which beats role alone (1.0).
# root and anything else unclassified stays in default_wg.
#
# exclusive_cpu_cores is the FE's own cap check against the smallest CN's
# reported cores, which on these pods is the CPU limit (cgroup quota), not the
# request. The values in stack config are sized from the request instead, so the
# dedicated executor threads have CPU the pod is actually guaranteed.
#
# The FE runs query queue v1 (applications/starrocks fe.conf), so the queue is
# per group: batch queues against its own concurrency_limit and interactive,
# with none, never waits. The applications stack exports the FE's setting, and
# the query queue SQL refuses to turn a queue on while it says v2.
query_queue = QueryQueueSettings.model_validate(
    starrocks_config.require_object("query_queue")
)
query_queue_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-query-queue-setup",
    create=_exec_sql,
    update=_exec_sql,
    delete=_exec_delete_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": applications_stack.require_output(
            "fe_enable_query_queue_v2"
        ).apply(lambda v2: query_queue.set_sql(fe_query_queue_v2=v2)),
        "STARROCKS_DELETE_SQL": QueryQueueSettings.reset_sql(),
    },
    # No triggers. A trigger change replaces a Command even when it has an
    # update step, which here would run the delete (back to the FE defaults)
    # before the create. A change to STARROCKS_SQL alone runs update in place.
    opts=ResourceOptions(
        delete_before_replace=True,
        depends_on=[starrocks_db_connection],
    ),
)

_INTERACTIVE_ROLES = ("readonly", "app", *GOVERNANCE_ROLES)
_resource_group_limits = starrocks_config.require_object("resource_groups")
resource_groups = (
    ResourceGroup(
        name="interactive",
        classifiers=tuple(
            Classifier(role=role, query_types=("select",))
            for role in _INTERACTIVE_ROLES
        ),
        limits=ResourceGroupLimits.model_validate(
            _resource_group_limits["interactive"]
        ),
    ),
    ResourceGroup(
        name="batch",
        classifiers=(
            Classifier(role="admin"),
            Classifier(role="batch_readonly"),
            Classifier(query_types=("insert",)),
        ),
        limits=ResourceGroupLimits.model_validate(_resource_group_limits["batch"]),
    ),
)
for _resource_group in resource_groups:
    command.local.Command(
        f"starrocks-{stack_info.env_suffix}-resource-group-{_resource_group.name}",
        create=_exec_sql,
        update=_exec_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _resource_group.create_sql(),
            "STARROCKS_DELETE_SQL": _resource_group.drop_sql(),
        },
        # No triggers, for the reason on query_queue_cmd: an update runs the
        # CREATE ... OR REPLACE, which swaps the group under one FE write lock
        # instead of dropping it as a separate step first.
        opts=ResourceOptions(
            # A create-before-delete replacement would run the old resource's
            # DROP after the new one's CREATE and leave no group.
            delete_before_replace=True,
            # query_queue_cmd: concurrency_limit means something different
            # depending on enable_group_level_query_queue (see QueryQueueSettings).
            # roles_setup_cmd: batch_readonly has to exist for its classifier to
            # match anyone.
            depends_on=[query_queue_cmd, roles_setup_cmd],
        ),
    )

# --- Automated cluster snapshot --------------------------------------------
# FE metadata (databases, native tables, MVs, users, grants, catalogs, resource
# groups) lives on the FE PVs, not in the shared-data bucket. An automated cluster
# snapshot checkpoints it into builtin_storage_volume (the shared-data bucket, at
# <service_id>/meta/image/automated_cluster_snapshot_<ms>) and keeps every tablet
# file it references out of vacuum, so the bucket alone can restore the cluster.
# StarRocks keeps one snapshot and purges the last when the next finishes; the
# bucket's versioning (applications/starrocks) is what keeps older ones for its
# noncurrent window. Restore: docs/starrocks-restore-runbook.md.
#
# Neither statement is idempotent on 4.1 (ClusterSnapshotAnalyzer): ON fails once
# snapshots are on and ALTER/OFF fail while they are off. So create and update try
# ALTER first and fall back to ON, whose error is the informative one if both fail.
# Every lakehouse stack runs shared-data (starrocks:use_cn), which ON requires.
#
# There is deliberately no delete. OFF deletes the snapshot from S3
# (ClusterSnapshotMgr.clearFinishedAutomatedClusterSnapshot), so a rename, a
# replace or a stack destroy would throw away the restore point, and OFF also
# fails when snapshots are already off. Turning snapshots off is a manual
# `ADMIN SET AUTOMATED CLUSTER SNAPSHOT OFF`.
CLUSTER_SNAPSHOT_INTERVAL_HOURS = 1
_cluster_snapshot_on_sql = (
    "ADMIN SET AUTOMATED CLUSTER SNAPSHOT ON"
    f" INTERVAL {CLUSTER_SNAPSHOT_INTERVAL_HOURS} HOUR;"
)
_cluster_snapshot_alter_sql = (
    "ADMIN ALTER AUTOMATED CLUSTER SNAPSHOT SET INTERVAL"
    f" {CLUSTER_SNAPSHOT_INTERVAL_HOURS} HOUR;"
)
_exec_alter_or_on_sql = (
    f"{_mysql_opts_setup}"
    f" && {{ printf '%s' \"$STARROCKS_ALTER_SQL\" | {_mysql_client} 2>/dev/null"
    f" || printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}; }}"
    f"; {_mysql_opts_cleanup}"
)
cluster_snapshot_cmd = command.local.Command(
    f"starrocks-{stack_info.env_suffix}-automated-cluster-snapshot",
    create=_exec_alter_or_on_sql,
    update=_exec_alter_or_on_sql,
    environment={
        **_mysql_env,
        "STARROCKS_SQL": _cluster_snapshot_on_sql,
        "STARROCKS_ALTER_SQL": _cluster_snapshot_alter_sql,
    },
    opts=ResourceOptions(depends_on=[starrocks_db_connection]),
)

# --- AuditLoader: the query log OpenMetadata reads -------------------------
# See lib/starrocks_audit_loader.py. applications/starrocks mounts the zip on
# every FE and exports the loader password and the zip's md5, so turn
# audit_loader_enabled on there first and off here first. A changed zip (a new
# password or plugin.conf) rolls the FEs, and each FE extracts it again as it
# starts, so the plugin is installed once and only the password is reset here;
# loads fail authentication between the two stacks' applies.
#
# The install does not uninstall first. The app stack's Helm release skips
# await, so on a first apply the FEs may not have the zip mounted yet, and an
# UNINSTALL there would remove a working plugin ahead of an INSTALL that fails.
# INSTALL PLUGIN refuses a plugin that is already installed. The create skips it
# when SHOW PLUGINS lists the plugin from this zip's path (restore Path 2 keeps
# the install and resets this Command's state). A plugin installed by hand from
# another path (QA's) still fails it, and is removed with
# `UNINSTALL PLUGIN AuditLoader;` once the FEs have rolled, right before the
# first substructure apply.
if starrocks_config.get_bool("audit_loader_enabled"):
    _audit_loader_output = applications_stack.require_output("audit_loader")
    _audit_setup_sql = audit_loader.setup_sql()
    # No delete step: dropping the database would lose the retained query log.
    _audit_setup_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-audit-loader-setup",
        create=_exec_sql,
        update=_exec_sql,
        environment={**_mysql_env, "STARROCKS_SQL": _audit_setup_sql},
        triggers=[hashlib.sha256(_audit_setup_sql.encode()).hexdigest()],
        opts=ResourceOptions(depends_on=[roles_setup_cmd]),
    )
    _audit_user_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-audit-loader-user",
        create=_exec_sql_then_revokes,
        update=_exec_sql_then_revokes,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _audit_loader_output.apply(
                lambda loader: audit_loader.loader_user_sql(loader["password"])
            ),
            "STARROCKS_REVOKE_SQL": audit_loader.LOADER_REVOKE_SQL,
            "STARROCKS_DELETE_SQL": (
                f"DROP USER IF EXISTS '{audit_loader.LOADER_USER}'@'%';"
            ),
        },
        # No triggers: a new password changes STARROCKS_SQL, which runs the
        # update. pulumi-command replaces on a changed trigger even with an
        # update command, and the create-before-delete replacement would run
        # the old resource's DROP USER after the new one set the password.
        opts=ResourceOptions(depends_on=[_audit_setup_cmd]),
    )
    # SHOW PLUGINS' Sources column is the path INSTALL was given.
    _exec_install_unless_present = (
        f"{_mysql_opts_setup}"
        f" && if printf 'SHOW PLUGINS;' | {_mysql_client}"
        ' | grep -qF "$PLUGIN_ZIP_PATH"; then'
        ' echo "AuditLoader is already installed from $PLUGIN_ZIP_PATH";'
        f" else printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}; fi"
        f"; {_mysql_opts_cleanup}"
    )
    command.local.Command(
        f"starrocks-{stack_info.env_suffix}-audit-loader-plugin",
        create=_exec_install_unless_present,
        # A no-op: an environment change (the admin password) leaves the
        # install as it is.
        update="true",
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": audit_loader.INSTALL_SQL,
            "STARROCKS_DELETE_SQL": audit_loader.UNINSTALL_SQL,
            "PLUGIN_ZIP_PATH": audit_loader.PLUGIN_ZIP_PATH,
        },
        # A new path replaces the Command, and the old plugin has to be
        # uninstalled before the new INSTALL.
        triggers=[audit_loader.INSTALL_SQL],
        opts=ResourceOptions(delete_before_replace=True, depends_on=[_audit_user_cmd]),
    )

# --- OIDC / OAuth2 authentication via Keycloak ------------------------------
# StarRocks v3.5+ uses a "security integration" (SQL object) to hold OAuth2
# provider settings rather than fe.conf env vars.  The integration name goes
# directly in the authentication_chain FE config.
#
# The CREATE SECURITY INTEGRATION SQL is built at runtime from Vault-stored
# credentials (client_id / client_secret) so the secret is never stored
# in Pulumi state as plaintext — it is tainted as a Pulumi secret and
# encrypted by the stack's AWS KMS secrets provider.
#
# Both create and update commands use DROP IF EXISTS + CREATE so that
# property changes (e.g. a client secret rotation) are applied correctly.
# StarRocks has no ALTER SECURITY INTEGRATION for OAuth2 core properties.
#
# Users authenticate via the browser-based OAuth2 Authorization Code flow,
# driven by the JDBC driver; the FE exchanges the code server-side.
#
# A login that resolves through this integration does NOT create a user row.
# On 4.1.6 AuthenticationHandler.authenticateWithSecurityIntegration() returns
# UserIdentity.createEphemeralUserIdent(), which lives for the connection and
# is persisted nowhere, and no source file under com/starrocks/authentication
# reads the "auto_provision_user" property set below. Durable role assignment
# therefore comes from the group provider (see the group-sync block), not from
# an account the integration leaves behind.
#
# Most users need no account at all, per the paragraph above. Where a durable
# one IS wanted (a per-user GRANT, visibility to SHOW GRANTS, a role other than
# the group provider's), it uses `IDENTIFIED WITH authentication_jwt` -- that is
# what starrocks:oidc_users below emits, with its GRANT and DEFAULT ROLE
# statements. Create one by hand the same way (see that block for the full SQL).
#
# Do NOT create them with `IDENTIFIED WITH authentication_oauth2`. A user whose
# persisted auth plugin is authentication_oauth2 is accepted by the FE HTTP
# port (8030) under Basic auth with ANY password, including an empty one.
# Measured on 4.1.6 (2026-10-06): such a user reached /system, /session,
# /api/show_proc, /api/v1/catalogs/.../sql and _stream_load, and the stream
# load committed rows. Reading the 4.1.6 source for the cause:
# BaseAction.checkPassword() authenticates against a fresh ConnectContext that
# carries no client auth plugin, so OAuth2AuthenticationProvider.authenticate()
# returns success at its AUTHENTICATION_OAUTH2_CLIENT guard and defers the real
# check to checkLoginSuccess(), which no HTTP code path calls. The MySQL
# protocol is unaffected (it refuses with ERROR 5207), and authentication_jwt
# users are refused correctly. Upstream: StarRocks#67702, closed stale and
# never fixed.
#
# Scope if one is ever created by hand: port 8030 is not published to the
# internet. The APISIX route exposes only the exact path /api/oauth2 and the FE
# NLB only 9030, so the reachable surface is in-cluster and port-forward.
#
# Service-account (application) access continues to use Vault dynamic
# credentials (native StarRocks auth) and is unaffected by OIDC config.
_OIDC_SECURITY_INTEGRATION_NAME = "keycloak_oauth2"
_JWT_SECURITY_INTEGRATION_NAME = "keycloak_jwt"
_GROUP_PROVIDER_NAME = "keycloak_file_groups"
_PERMITTED_GROUPS = ",".join(sorted(_GOVERNANCE_ROLES))
# Both integrations are created with these, not only ALTERed to them afterwards.
# An integration with no permitted_groups admits any realm user whose token
# carries a starrocks_username, and one with no group_provider gives nobody a
# role. Creating without them leaves that open from the CREATE until the group
# provider setup runs, and for good if that command does not re-run: QA was found
# in that state on 2026-10-07. permitted_groups with the provider not yet created
# refuses every login, which is the safe direction.
_INTEGRATION_GROUP_PROPERTIES = (
    f'    "group_provider" = "{_GROUP_PROVIDER_NAME}",\n'
    f'    "permitted_groups" = "{_PERMITTED_GROUPS}",\n'
)

if oidc_enabled:
    # Read OIDC credentials from Vault. The client_secret is explicitly
    # marked as a Pulumi secret so any derived value is stored encrypted.
    _oidc_vault = vault_get_secret_output(
        path="secret-operations/sso/starrocks",
        with_lease_start_time=False,
        opts=InvokeOptions(provider=_vault_provider),
    )
    _oidc_issuer_url: pulumi.Output[str] = _oidc_vault.data.apply(lambda d: d["url"])
    _oidc_client_id: pulumi.Output[str] = _oidc_vault.data.apply(
        lambda d: d["client_id"]
    )
    _oidc_client_secret: pulumi.Output[str] = pulumi.Output.secret(
        _oidc_vault.data.apply(lambda d: d["client_secret"])
    )
    # FE OAuth2 callback endpoint; the FE HTTP port (8030) is proxied through
    # APISIX and exposed at the domain root.
    _oidc_redirect_url = f"https://{starrocks_config.require('domain')}/api/oauth2"

    def _build_integration_sql(args: list[str]) -> str:
        # json.dumps()[1:-1] produces a backslash-escaped string body safe for
        # embedding inside a SQL double-quoted string literal.  This guards
        # against values that contain double-quotes or backslashes (e.g. a
        # rotated client_secret generated with special characters).
        issuer = json.dumps(args[0])[1:-1]
        client_id = json.dumps(args[1])[1:-1]
        client_secret = json.dumps(args[2])[1:-1]
        _n = _OIDC_SECURITY_INTEGRATION_NAME
        return (
            f"CREATE SECURITY INTEGRATION {_n} PROPERTIES (\n"
            '    "type" = "authentication_oauth2",\n'
            f'    "auth_server_url" = "{issuer}'
            '/protocol/openid-connect/auth",\n'
            f'    "token_server_url" = "{issuer}'
            '/protocol/openid-connect/token",\n'
            f'    "client_id" = "{client_id}",\n'
            f'    "client_secret" = "{client_secret}",\n'
            f'    "redirect_url" = "{_oidc_redirect_url}",\n'
            f'    "jwks_url" = "{issuer}'
            '/protocol/openid-connect/certs",\n'
            '    "principal_field" = "starrocks_username",\n'
            '    "auto_provision_user" = "true",\n'
            f"{_INTEGRATION_GROUP_PROPERTIES}"
            f'    "required_issuer" = "{issuer}"\n'
            ");"
        )

    _integration_sql: pulumi.Output[str] = pulumi.Output.all(
        _oidc_issuer_url, _oidc_client_id, _oidc_client_secret
    ).apply(_build_integration_sql)
    _drop_integration_sql = (
        f"DROP SECURITY INTEGRATION {_OIDC_SECURITY_INTEGRATION_NAME};"
    )

    # StarRocks does not support DROP SECURITY INTEGRATION IF EXISTS, so the
    # create/update step silences the drop error (expected on first deploy when
    # the integration does not yet exist) then unconditionally runs the CREATE.
    # The delete step uses _exec_delete_sql which propagates errors normally.
    _exec_integration_sql = (
        f"{_mysql_opts_setup}"
        f" && {{ printf 'DROP SECURITY INTEGRATION {_OIDC_SECURITY_INTEGRATION_NAME};'"
        f" | {_mysql_client} 2>/dev/null || true; }}"
        f" && printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}"
        f"; {_mysql_opts_cleanup}"
    )

    oauth2_security_integration_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-security-integration-setup",
        create=_exec_integration_sql,
        update=_exec_integration_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _integration_sql,
            "STARROCKS_DELETE_SQL": _drop_integration_sql,
        },
        triggers=_integration_sql.apply(
            lambda sql: [hashlib.sha256(sql.encode()).hexdigest()]
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[starrocks_db_connection],
        ),
    )

    # JWT Security Integration — authentication_jwt (client-plugin flow).
    # The MySQL client acquires the id_token independently (e.g. via the
    # starrocks-auth PKCE script) and sends it over the MySQL wire using
    # the authentication_openid_connect_client plugin (MySQL 9.2+).
    # StarRocks verifies the id_token signature against the JWKS and maps
    # starrocks_username (the Keycloak user id) to the StarRocks identity.
    #
    # This coexists with keycloak_oauth2 so that:
    #   - JDBC users:      keycloak_oauth2 (the driver opens a browser for the
    #                      authorization-code exchange; StarRocks completes it
    #                      server-side at /api/oauth2)
    #   - mysql CLI users: keycloak_jwt (pre-fetched id_token via starrocks-auth)
    # Neither is the FE web dashboard, which has no OIDC entry point at all --
    # it answers `WWW-Authenticate: Basic` unconditionally (StarRocks#75370) and
    # is no longer published externally. Do not widen the APISIX route on the
    # belief that keycloak_oauth2 needs it.
    # Forwarding the id_token to an Iceberg REST catalog under
    # iceberg.catalog.security = JWT is proven to work (StarRocks 4.1.3 against
    # Lakekeeper v0.13.1, 2026-08-07: Lakekeeper's audit log showed two distinct
    # end-user subjects on list_namespaces/create_namespace). It is inert for
    # the Glue catalogs, which have no per-session token path at all; the
    # Gravitino catalog (gravitino_catalog.py) is the one it serves.
    #
    # Two caveats that shape that catalog:
    #   - security = JWT supplies no credential of its own, which broke two
    #     different things before 4.1.9 and still breaks the first. Both are
    #     cured by pairing it with iceberg.catalog.oauth2.credential as a
    #     bootstrap:
    #       * Catalog INITIALIZATION. RESTSessionCatalog.initialize() runs with
    #         no user session, so GET /v1/config goes out unauthenticated. A
    #         catalog that requires auth there 401s and CREATE EXTERNAL CATALOG
    #         fails outright. This is what the 2026-08-07 spike hit against
    #         Lakekeeper.
    #       * Token attachment on every LATER call. Where the server does allow
    #         an anonymous GET /v1/config, the catalog is created and logins
    #         succeed, but OAuth2SecurityConfigBuilder.build() falls back to
    #         NONE when neither a static token nor a credential is present, so
    #         RESTSessionCatalog is initialized without an OAuth2 auth manager
    #         and the per-session token buildContext() produces is dropped.
    #         Requests then fail at namespace resolution with "missing bearer
    #         token". This is StarRocks#75792. The fix (#75811, in 4.1.9 as
    #         #83306) keeps the OAuth2 auth manager for security = JWT with no
    #         credential, which cures this half only. Initialization still
    #         needs the bootstrap credential.
    #   - The FE metadata cache bypasses the catalog, so catalog-side authz is
    #     not consulted on cached reads. StarRocks GRANTs stay the query-time
    #     filter.
    def _build_jwt_integration_sql(args: list[str]) -> str:
        issuer = json.dumps(args[0])[1:-1]
        _n = _JWT_SECURITY_INTEGRATION_NAME
        return (
            f"CREATE SECURITY INTEGRATION {_n} PROPERTIES (\n"
            '    "type" = "authentication_jwt",\n'
            f'    "jwks_url" = "{issuer}/protocol/openid-connect/certs",\n'
            '    "principal_field" = "starrocks_username",\n'
            '    "auto_provision_user" = "true",\n'
            f"{_INTEGRATION_GROUP_PROPERTIES}"
            f'    "required_issuer" = "{issuer}"\n'
            ");"
        )

    _jwt_integration_sql: pulumi.Output[str] = _oidc_issuer_url.apply(
        lambda issuer: _build_jwt_integration_sql([issuer])
    )
    _drop_jwt_integration_sql = (
        f"DROP SECURITY INTEGRATION {_JWT_SECURITY_INTEGRATION_NAME};"
    )
    _exec_jwt_integration_sql = (
        f"{_mysql_opts_setup}"
        f" && {{ printf 'DROP SECURITY INTEGRATION {_JWT_SECURITY_INTEGRATION_NAME};'"
        f" | {_mysql_client} 2>/dev/null || true; }}"
        f" && printf '%s' \"$STARROCKS_SQL\" | {_mysql_client}"
        f"; {_mysql_opts_cleanup}"
    )
    jwt_security_integration_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-jwt-security-integration-setup",
        create=_exec_jwt_integration_sql,
        update=_exec_jwt_integration_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _jwt_integration_sql,
            "STARROCKS_DELETE_SQL": _drop_jwt_integration_sql,
        },
        triggers=_jwt_integration_sql.apply(
            lambda sql: [hashlib.sha256(sql.encode()).hexdigest()]
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[starrocks_db_connection],
        ),
    )

    # Point the FE authentication chain at both security integrations.
    # keycloak_oauth2: JDBC browser authorization-code flow (not the web UI --
    #                  the dashboard has no OIDC entry point, StarRocks#75370)
    # keycloak_jwt:    mysql CLI client-plugin flow (id_token pre-fetched)
    # StarRocks persists ADMIN SET FRONTEND CONFIG changes to BDB so they
    # survive pod restarts without requiring a fe.conf change.
    _auth_chain = (
        f"{_OIDC_SECURITY_INTEGRATION_NAME},{_JWT_SECURITY_INTEGRATION_NAME},native"
    )
    _auth_chain_sql = (
        f'ADMIN SET FRONTEND CONFIG ("authentication_chain" = "{_auth_chain}");'
    )
    _auth_chain_disable_sql = (
        'ADMIN SET FRONTEND CONFIG ("authentication_chain" = "native");'
    )
    command.local.Command(
        f"starrocks-{stack_info.env_suffix}-oidc-auth-chain-setup",
        create=_exec_sql,
        update=_exec_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _auth_chain_sql,
            "STARROCKS_DELETE_SQL": _auth_chain_disable_sql,
        },
        triggers=[hashlib.sha256(_auth_chain_sql.encode()).hexdigest()],
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[oauth2_security_integration_cmd, jwt_security_integration_cmd],
        ),
    )

    # --- File group provider: automatic role assignment from Keycloak --------
    # keycloak_group_sync.py calls the Keycloak Admin API (using the
    # ol-starrocks-client service account, which has view-users on
    # realm-management) to enumerate the effective holders of each governance
    # role and writes the result to a Kubernetes ConfigMap mounted in the FE pods.
    # StarRocks' file group provider reads that file; combined with
    # GRANT role TO EXTERNAL GROUP, any OAuth2-authenticated user whose
    # starrocks_username (Keycloak user id) appears in the file receives the
    # corresponding StarRocks role automatically — no starrocks:oidc_users entry
    # needed.
    #
    # Upstream feature request for a native JWT-claims group provider that
    # would eliminate the sync entirely:
    # https://github.com/StarRocks/starrocks/issues/75224
    _sync_script = str(Path(__file__).parent / "keycloak_group_sync.py")
    _group_provider_name = _GROUP_PROVIDER_NAME
    _group_file_cm = f"{stack_info.env_prefix}-starrocks-oidc-groups"
    _group_file_path = "groups/groups.txt"
    _k8s_namespace = "starrocks"

    # Write the kubeconfig to a temp file so kubectl can reach the cluster.
    # The Concourse worker does not have a default kubeconfig for the data
    # EKS cluster; we pull the config from the cluster stack reference and
    # inject it via KUBECONFIG rather than relying on ambient credentials.
    _group_sync_run = (
        "_kf=$(mktemp)"
        ' && printf \'%s\' "$KUBECONFIG_CONTENT" > "$_kf"'
        f' && KUBECONFIG="$_kf" python3 {_sync_script}'
        f" --namespace={_k8s_namespace}"
        f" --configmap={_group_file_cm}"
        '; _rc=$?; rm -f "$_kf"; exit $_rc'
    )
    group_sync_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-keycloak-group-sync",
        create=_group_sync_run,
        update=_group_sync_run,
        # On destroy the ConfigMap is owned and deleted by the applications stack;
        # no kubectl delete needed here.
        environment={
            "KEYCLOAK_ISSUER_URL": _oidc_issuer_url,
            "KEYCLOAK_CLIENT_ID": _oidc_client_id,
            "KEYCLOAK_CLIENT_SECRET": _oidc_client_secret,
            "KUBECONFIG_CONTENT": _kube_config,
        },
        # The script hash is here so a fix to the sync logic re-runs it; the
        # SQL hash alone left a broken groups.txt in place from June 2026. The
        # file group provider reads the file only at CREATE or ALTER GROUP
        # PROVIDER and FE start. This run is the bootstrap for a fresh stack; the
        # starrocks-group-sync CronJob below keeps the file current and runs the
        # ALTER that makes the FEs re-read it.
        triggers=_integration_sql.apply(
            lambda sql: [
                hashlib.sha256(sql.encode()).hexdigest(),
                hashlib.sha256(Path(_sync_script).read_bytes()).hexdigest(),
            ]
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[oauth2_security_integration_cmd],
        ),
    )

    _permitted = _PERMITTED_GROUPS
    _group_provider_setup_sql = (
        f"CREATE GROUP PROVIDER IF NOT EXISTS {_group_provider_name}\n"
        f"PROPERTIES (\n"
        f'    "type" = "file",\n'
        f'    "group_file_url" = "{_group_file_path}"\n'
        f");\n"
        # Attach the group provider to both Security Integrations so that
        # role assignment from Keycloak groups works regardless of whether
        # the user authenticated via the JDBC authorization-code flow
        # (keycloak_oauth2) or the mysql CLI client-plugin flow (keycloak_jwt).
        f"ALTER SECURITY INTEGRATION {_OIDC_SECURITY_INTEGRATION_NAME}\n"
        f"    SET ('group_provider' = '{_group_provider_name}',"
        f" 'permitted_groups' = '{_permitted}');\n"
        f"ALTER SECURITY INTEGRATION {_JWT_SECURITY_INTEGRATION_NAME}\n"
        f"    SET ('group_provider' = '{_group_provider_name}',"
        f" 'permitted_groups' = '{_permitted}');\n"
        + "\n".join(
            f"GRANT {role} TO EXTERNAL GROUP {role};"
            for role in sorted(_GOVERNANCE_ROLES)
        )
    )
    _group_provider_drop_sql = (
        "\n".join(
            f"REVOKE {role} FROM EXTERNAL GROUP {role};"
            for role in sorted(_GOVERNANCE_ROLES)
        )
        + f"\nDROP GROUP PROVIDER IF EXISTS {_group_provider_name};"
    )

    group_provider_setup_cmd = command.local.Command(
        f"starrocks-{stack_info.env_suffix}-group-provider-setup",
        create=_exec_sql,
        update=_exec_sql,
        delete=_exec_delete_sql,
        environment={
            **_mysql_env,
            "STARROCKS_SQL": _group_provider_setup_sql,
            "STARROCKS_DELETE_SQL": _group_provider_drop_sql,
        },
        # Both integration commands DROP and CREATE their integration. Their
        # SQL is in the triggers so this re-runs whenever either one does, which
        # re-creates the group provider and repeats the ALTERs. The integrations
        # now carry both properties from their own CREATE as well (see
        # _INTEGRATION_GROUP_PROPERTIES); before that, a recreate left QA with
        # neither property on either integration.
        triggers=pulumi.Output.all(_integration_sql, _jwt_integration_sql).apply(
            lambda sqls: [
                hashlib.sha256(sql.encode()).hexdigest()
                for sql in (_group_provider_setup_sql, *sqls)
            ]
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            # roles_setup_cmd: GRANT <role> TO EXTERNAL GROUP requires the roles
            # to exist first.
            depends_on=[
                roles_setup_cmd,
                oauth2_security_integration_cmd,
                jwt_security_integration_cmd,
                group_sync_cmd,
            ],
        ),
    )

    # The scheduled form of group_sync_cmd, which also reloads the provider so a
    # Keycloak role change takes effect within a run instead of at the next FE
    # restart. See group_sync_job.py. The VaultAuth and the OIDC Secret are created
    # by the applications stack under these names (OLVaultK8SResources names its
    # VaultAuth "<application_name>-auth").
    create_group_sync_job(
        stack_info,
        _k8s_namespace,
        K8sAppLabels(
            application=Application.starrocks,
            product=Product.data,
            service=Services.starrocks,
            ou=BusinessUnit.data,
            source_repository="https://github.com/mitodl/ol-infrastructure",
            stack=stack_info,
        ).model_dump(),
        configmap_name=_group_file_cm,
        group_provider=_group_provider_name,
        group_file_path=_group_file_path,
        fe_host=applications_stack.require_output("fe_mysql_internal_host"),
        mysql_port=db_port,
        ssl_enabled=ssl_enabled,
        vault_mount=starrocks_vault_mount.path,
        vault_auth_name=f"starrocks-{stack_info.env_prefix}-auth",
        oidc_secret_name=f"{stack_info.env_prefix}-starrocks-oidc-config",
        # group_provider_setup_cmd depends on roles_setup_cmd, which creates the
        # native role the Vault role's GRANT names.
        depends_on=[
            vault_database_roles[GROUP_PROVIDER_ADMIN_ROLE],
            group_provider_setup_cmd,
        ],
    )

    # Pre-create OIDC-authenticated user accounts from config.
    # A first login needs no entry here: the security integration authenticates
    # an unknown username against Keycloak and the file group provider supplies
    # the role, so entries are only needed for edge-case overrides (e.g. a user
    # who needs a different role than their Keycloak groups give them).
    # Note that no account is persisted by that path -- the integration's
    # identity is ephemeral and "auto_provision_user" is not read on 4.1.6 (see
    # the OAuth2 security integration block) -- so an entry here is also how an
    # account becomes visible to SHOW GRANTS and to per-user GRANT statements.
    #
    # Each entry must supply:
    #   username    - the starrocks_username claim value (the user's Keycloak
    #                 id); whitespace is stripped, empty strings are rejected
    #   keycloak_role - one of the governance role names in _GOVERNANCE_ROLES,
    #                   which comes from GOVERNANCE_ROLES in data_lake_access
    # The keycloak_role value matches the StarRocks role name exactly (1:1 mapping).
    # One Pulumi resource is created per user so that removing an entry from config
    # during `pulumi up` triggers the DROP USER for that specific account.
    # Users not listed here can be created manually:
    #   CREATE USER 'username'@'%' IDENTIFIED WITH authentication_jwt;
    #   GRANT <governance_role> TO USER 'username'@'%';
    #   ALTER USER 'username'@'%' DEFAULT ROLE <governance_role>;
    oidc_users: list[dict[str, str]] = starrocks_config.get_object("oidc_users") or []
    for _u in oidc_users:
        _username = _u.get("username", "").strip()
        _role = _u.get("keycloak_role", "").strip()
        if not _username:
            msg = "starrocks:oidc_users entry is missing or has a blank 'username'"
            raise ValueError(msg)
        if not _OIDC_USERNAME_RE.match(_username):
            msg = (
                f"starrocks:oidc_users entry has an invalid username '{_username}'."
                " StarRocks accepts up to 64 letters, digits and underscores,"
                " optionally followed by '/' and up to 63 of those, '.' or '-'"
                " (a Keycloak user id fits)."
            )
            raise ValueError(msg)
        if _role not in _GOVERNANCE_ROLES:
            msg = (
                f"starrocks:oidc_users entry for '{_username}' has"
                f" invalid keycloak_role '{_role}'."
                f" Must be one of: {sorted(_GOVERNANCE_ROLES)}"
            )
            raise ValueError(msg)
        # DROP + CREATE (rather than CREATE IF NOT EXISTS) so that re-running with
        # a different config corrects an account that was previously created with
        # a different auth plugin (e.g. a native-password user being migrated to
        # OAuth2).  The username is validated against _OIDC_USERNAME_RE above, so
        # it is safe to interpolate into these single-quoted SQL literals.
        _user_sql = (
            f"DROP USER IF EXISTS '{_username}'@'%';"
            f"\nCREATE USER '{_username}'@'%'"
            f" IDENTIFIED WITH authentication_jwt;"
            f"\nGRANT {_role} TO USER '{_username}'@'%';"
            f"\nALTER USER '{_username}'@'%' DEFAULT ROLE {_role};"
        )
        _user_drop_sql = f"DROP USER IF EXISTS '{_username}'@'%';"
        # Resource name: a sanitized username for human readability plus a short
        # stable hash of the full username so that two usernames that sanitize to
        # the same string (e.g. "a.b@x" and "a-b@x") cannot collide.
        _sanitized = re.sub(r"[^A-Za-z0-9-]", "-", _username)
        _name_hash = hashlib.sha256(_username.encode()).hexdigest()[:8]
        command.local.Command(
            f"starrocks-{stack_info.env_suffix}-oidc-user-{_sanitized}-{_name_hash}",
            create=_exec_sql,
            update=_exec_sql,
            delete=_exec_delete_sql,
            environment={
                **_mysql_env,
                "STARROCKS_SQL": _user_sql,
                "STARROCKS_DELETE_SQL": _user_drop_sql,
            },
            triggers=[hashlib.sha256(_user_sql.encode()).hexdigest()],
            opts=ResourceOptions(
                delete_before_replace=True,
                # roles_setup_cmd: GRANT <role> / DEFAULT ROLE require the role to
                # exist before user creation runs on first deploy.
                depends_on=[
                    roles_setup_cmd,
                    oauth2_security_integration_cmd,
                    jwt_security_integration_cmd,
                ],
            ),
        )

export("vault_mount_path", mount_point)
