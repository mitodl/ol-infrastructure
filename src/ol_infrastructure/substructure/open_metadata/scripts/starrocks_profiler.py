"""StarRocks data profiler workflow for the lake tables.

Collects table and column statistics (row count, null %, distinct %, min/max,
mean/std, quartiles) for the lake schemas matching OM_PROFILER_SCHEMA_PATTERN. It
reads the Iceberg tables through StarRocks' external catalog and writes the
profiles to the Data Lake service, which catalogues the same tables from Glue.

Environment variables
---------------------
OM_SERVICE_NAME              OM database service holding the lake tables.
OM_SERVER_URL                OpenMetadata API host:port.
OM_BOT_JWT_TOKEN             Profiler-bot JWT (from om-profiler-bot secret).
OM_STARROCKS_HOST_PORT       FE MySQL-protocol endpoint, ``host:port``.
OM_STARROCKS_USERNAME        Vault-issued read-only user.
OM_STARROCKS_PASSWORD        Its password.
OM_LAKE_CATALOG              StarRocks external catalog, also the OM database name.
OM_PROFILER_SCHEMA_PATTERN   Regex of the schemas to profile.
"""

import os

from metadata.profiler.metrics.registry import Metrics
from metadata.profiler.orm.functions.median import MedianFn
from metadata.profiler.processor.default import get_default_metrics
from metadata.workflow.profiler import ProfilerWorkflow
from sqlalchemy.ext.compiler import compiles


# OpenMetadata connects to StarRocks with SQLAlchemy's mysql dialect. Its MySQL
# median selects from the table without naming the schema, which StarRocks rejects
# with "No database selected".
@compiles(MedianFn, "mysql")
def _starrocks_percentile(element, compiler, **_kwargs):
    column, _table, percentile = element.clauses.clauses[:3]
    return f"percentile_approx({compiler.process(column)}, {percentile.value:.2f})"


# cardinalityDistribution stores a column's most common values, so names and emails
# too. It isn't a default metric in 2.1.1; stop if an upgrade makes it one.
if Metrics.cardinalityDistribution.value.name() in {
    metric.name() for metric in get_default_metrics(Metrics, table=None)
}:
    msg = "OpenMetadata computes cardinalityDistribution by default"
    raise RuntimeError(msg)

catalog = os.environ["OM_LAKE_CATALOG"]
config = {
    "source": {
        "type": "starrocks",
        "serviceName": os.environ["OM_SERVICE_NAME"],
        "serviceConnection": {
            "config": {
                "type": "StarRocks",
                "hostPort": os.environ["OM_STARROCKS_HOST_PORT"],
                "username": os.environ["OM_STARROCKS_USERNAME"],
                "password": os.environ["OM_STARROCKS_PASSWORD"],
                # The profiler queries schema.table without a catalog, so every
                # session has to start in the lake's.
                "connectionArguments": {"init_command": f"SET CATALOG {catalog}"},
            }
        },
        "sourceConfig": {
            "config": {
                "type": "Profiler",
                "databaseFilterPattern": {"includes": [f"^{catalog}$"]},
                "schemaFilterPattern": {
                    "includes": [os.environ["OM_PROFILER_SCHEMA_PATTERN"]],
                },
                # sampleConfigType defaults to DYNAMIC, so STATIC has to be
                # explicit for the fixed 10% sample to apply.
                "profileSampleConfig": {
                    "sampleConfigType": "STATIC",
                    "config": {
                        "profileSampleType": "PERCENTAGE",
                        "profileSample": 10.0,
                    },
                },
                "computeTableMetrics": True,
                "computeColumnMetrics": True,
                # The stored statistics are in _statistics_.column_statistics, which
                # a session in the lake's catalog can't see.
                "useStatistics": False,
                "includeViews": False,
                # One query at a time, to leave the cluster to its other readers.
                "threadCount": 1,
                "timeoutSeconds": 1800,
            }
        },
    },
    "processor": {"type": "orm-profiler", "config": {}},
    "sink": {"type": "metadata-rest", "config": {}},
    "workflowConfig": {
        "openMetadataServerConfig": {
            "hostPort": os.environ["OM_SERVER_URL"],
            "authProvider": "openmetadata",
            "securityConfig": {"jwtToken": os.environ["OM_BOT_JWT_TOKEN"]},
        }
    },
}
workflow = ProfilerWorkflow.create(config)
workflow.execute()
workflow.raise_from_status()
