"""The gateway route OpenMetadata's Airbyte ingestion reads connections through.

Airbyte's community edition has one API credential, the instance admin, which can
add connectors and read every connection. Giving the ingestion that credential would
put it in the OpenMetadata namespace, where the server can read any Secret. This
route takes a key of its own instead, allows only the reads the connector makes, and
signs in to Airbyte itself.

The ingestion script (``substructure/open_metadata/scripts/airbyte_metadata.py``)
sends the header named here.
"""

from pathlib import Path

from ol_infrastructure.components.services.apisix import OLApisixPluginConfig

# The ingestion's host_port is the API host plus this prefix, so the connector's own
# paths (/api/public/v1/...) follow it.
OPENMETADATA_PATH_PREFIX = "/openmetadata"
OPENMETADATA_KEY_HEADER = "X-Airbyte-Ingestion-Key"
OPENMETADATA_CONSUMER_NAME = "openmetadata"

_AIRBYTE_READS_LUA = (
    Path(__file__).parent.joinpath("openmetadata_reads.lua").read_text()
)


def openmetadata_admin_client_secret_data[T](
    client_id: T, client_secret: T
) -> dict[str, T]:
    """Name the admin client credential as the route's Lua reads it.

    The ingress controller copies every key of the plugin's Secret into the plugin
    config, so the Secret must hold these two keys and nothing else.

    :param client_id: Airbyte's instance admin client id.
    :param client_secret: Airbyte's instance admin client secret.
    :returns: Data for the Secret that the route's plugin references.
    :rtype: dict[str, T]
    """
    return {
        "airbyte_client_id": client_id,
        "airbyte_client_secret": client_secret,
    }


def openmetadata_route_plugins(
    namespace: str, server_url: str, admin_client_secret_name: str
) -> list[OLApisixPluginConfig]:
    """Build the plugins that authenticate the ingestion and limit it to reads.

    :param namespace: Namespace of the ApisixConsumer. The ingress controller
        names the consumer ``<namespace>_<name>``.
    :param server_url: Airbyte server URL the gateway requests its token from.
    :param admin_client_secret_name: Secret holding
        ``openmetadata_admin_client_secret_data``.
    :returns: Plugin configs for the ingestion's route.
    :rtype: list[OLApisixPluginConfig]
    """
    return [
        OLApisixPluginConfig(
            name="key-auth",
            config={"header": OPENMETADATA_KEY_HEADER, "hide_credentials": True},
        ),
        # key-auth accepts the key of any consumer in the cluster, e.g. Tika's.
        OLApisixPluginConfig(
            name="consumer-restriction",
            config={"whitelist": [f"{namespace}_{OPENMETADATA_CONSUMER_NAME}"]},
        ),
        # post, not pre: it signs in as Airbyte's admin, and a pre-function would run
        # before consumer-restriction.
        OLApisixPluginConfig(
            name="serverless-post-function",
            secretRef=admin_client_secret_name,
            config={
                "phase": "access",
                "functions": [_AIRBYTE_READS_LUA],
                "airbyte_server_url": server_url,
                "airbyte_path_prefix": OPENMETADATA_PATH_PREFIX,
            },
        ),
    ]
