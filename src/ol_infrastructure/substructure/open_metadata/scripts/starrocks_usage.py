"""StarRocks query usage ingestion workflow.

Reads the StarRocks query log and records, per table, how often it was queried,
by whom, with which queries and what it was joined with. OpenMetadata's
StarRocks usage source reads the query log from
``starrocks_audit_db__.starrocks_audit_tbl__``, which the AuditLoader plugin
fills; that view hides catalog DDL, whose properties hold catalog credentials.

Most StarRocks queries read the lake through its external catalogs, e.g.
``ol_data_lake_production.ol_warehouse_production_mart.<table>``. OM catalogs
those tables in a lake service, not in the StarRocks service, and the usage
bulk sink looks tables up only in the service it ingests for. This patches its
table lookup to try the StarRocks service first, then each service in
``OM_USAGE_LAKE_SERVICE_NAMES``. A lake lookup drops the catalog part of the
name, since the lake service's database is named after the Glue account or
the lake rather than the StarRocks catalog, and the lake schema names
(``ol_warehouse_<env>_<layer>``) already say which lake a table is in.

Environment variables
---------------------
OM_SERVICE_NAME               StarRocks OM database service.
OM_SERVER_URL                 OpenMetadata API host:port.
OM_BOT_JWT_TOKEN              Ingestion-bot JWT (from om-ingestion-bot secret).
OM_STARROCKS_HOST_PORT        FE MySQL-protocol endpoint, ``host:port``.
OM_STARROCKS_USERNAME         Vault-issued read-only user.
OM_STARROCKS_PASSWORD         Its password.
OM_STARROCKS_DATABASE_NAME    Name of the service-level database in OM.
OM_USAGE_LAKE_SERVICE_NAMES   JSON list of the OM services holding the lake tables,
                              in lookup order.
OM_QUERY_LOG_DAYS             Days of query log to read per run.
"""

import json
import os
import tempfile

from metadata.entity_resolution.table import TableResolver, _parse_reference
from metadata.ingestion.bulksink import metadata_usage
from metadata.workflow.usage import UsageWorkflow

STARROCKS_SERVICE = os.environ["OM_SERVICE_NAME"]
LAKE_SERVICES: tuple[str, ...] = tuple(
    json.loads(os.environ["OM_USAGE_LAKE_SERVICE_NAMES"])
)


class LakeAwareTableResolver(TableResolver):
    """Fall back from the StarRocks service to the lake services."""

    def resolve(self, *, service_names=None, **kwargs):
        matches = super().resolve(service_names=service_names, **kwargs)
        if matches or tuple(service_names or ()) != (STARROCKS_SERVICE,):
            return matches
        reference = _parse_reference(
            kwargs["table_name"],
            kwargs.get("database_name"),
            kwargs.get("database_schema"),
        )
        if not reference.schema:
            return ()
        return super().resolve(
            **{
                **kwargs,
                "service_names": LAKE_SERVICES,
                "database_name": None,
                "database_schema": reference.schema,
                "table_name": reference.table,
            }
        )


metadata_usage.TableResolver = LakeAwareTableResolver

usage_dir = tempfile.mkdtemp(prefix="starrocks_usage_")
config = {
    "source": {
        "type": "starrocks-usage",
        "serviceName": STARROCKS_SERVICE,
        "serviceConnection": {
            "config": {
                "type": "StarRocks",
                "hostPort": os.environ["OM_STARROCKS_HOST_PORT"],
                "username": os.environ["OM_STARROCKS_USERNAME"],
                "password": os.environ["OM_STARROCKS_PASSWORD"],
                "databaseName": os.environ["OM_STARROCKS_DATABASE_NAME"],
            }
        },
        "sourceConfig": {
            "config": {
                "type": "DatabaseUsage",
                "queryLogDuration": int(os.environ["OM_QUERY_LOG_DAYS"]),
            }
        },
    },
    "processor": {"type": "query-parser", "config": {}},
    "stage": {"type": "table-usage", "config": {"filename": usage_dir}},
    "bulkSink": {"type": "metadata-usage", "config": {"filename": usage_dir}},
    "workflowConfig": {
        "openMetadataServerConfig": {
            "hostPort": os.environ["OM_SERVER_URL"],
            "authProvider": "openmetadata",
            "securityConfig": {"jwtToken": os.environ["OM_BOT_JWT_TOKEN"]},
        }
    },
}
workflow = UsageWorkflow.create(config)
workflow.execute()
workflow.print_status()
workflow.raise_from_status()
