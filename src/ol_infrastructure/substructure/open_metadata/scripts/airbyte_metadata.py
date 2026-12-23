"""Airbyte metadata ingestion workflow."""

import os

from metadata.ingestion.source.pipeline.airbyte import connection
from metadata.ingestion.source.pipeline.airbyte.client import AirbyteClient
from metadata.workflow.metadata import MetadataWorkflow


class GatewayAirbyteClient(AirbyteClient):
    """Airbyte client that sends the key of the gateway route it reads through.

    The connection schema has no field for a header, and a key given as the
    connection's password would be stored in OpenMetadata with the service.
    """

    def __init__(self, config):
        super().__init__(config)
        self.client.config.extra_headers = {
            "X-Airbyte-Ingestion-Key": os.environ["AIRBYTE_GATEWAY_KEY"]
        }


# The workflow tests the connection while it is being created, so the client has to
# be in place before then.
connection.AirbyteClient = GatewayAirbyteClient

config = {
    "source": {
        "type": "airbyte",
        "serviceName": os.environ["OM_SERVICE_NAME"],
        "serviceConnection": {
            "config": {
                "type": "Airbyte",
                "hostPort": os.environ["OM_AIRBYTE_HOST_PORT"],
                "apiVersion": "api/public/v1",
            }
        },
        "sourceConfig": {"config": {"type": "PipelineMetadata"}},
    },
    "sink": {"type": "metadata-rest", "config": {}},
    "workflowConfig": {
        "openMetadataServerConfig": {
            "hostPort": os.environ["OM_SERVER_URL"],
            "authProvider": "openmetadata",
            "securityConfig": {"jwtToken": os.environ["OM_BOT_JWT_TOKEN"]},
        }
    },
}
workflow = MetadataWorkflow.create(config)
# Override the UI link prefix so pipeline sourceUrls point to the external
# Airbyte web UI rather than the internal K8s service URL used for API calls.
if pipeline_url := os.environ.get("OM_AIRBYTE_PIPELINE_URL"):
    workflow.source.source_url_prefix = pipeline_url
workflow.execute()
workflow.raise_from_status()
