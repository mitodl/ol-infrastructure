"""The gateway route OpenMetadata's Dagster ingestion reads asset metadata through.

Dagster's GraphQL API checks no token, and launching a run with a pod override is
one mutation away from reading an asset list. A key that opened ``/graphql`` would
let whoever holds it run code in the Dagster namespace, which is how the December
2026 attacker got in. This route gives the ingestion a path of its own where the
gateway supplies the query text, so its key can run the queries below and nothing
else.

The ingestion script (``substructure/open_metadata/scripts/dagster_metadata.py``)
names these operations, so rename or reshape one in both places.
"""

from pathlib import Path

from ol_infrastructure.components.services.apisix import OLApisixPluginConfig

OPENMETADATA_GRAPHQL_PATH = "/openmetadata/graphql"
OPENMETADATA_KEY_HEADER = "X-Dagster-Ingestion-Key"
OPENMETADATA_CONSUMER_NAME = "openmetadata"
MAX_BODY_BYTES = 16 * 1024

PERSISTED_QUERIES = {
    "OpenMetadataRepositories": """
query OpenMetadataRepositories {
  repositoriesOrError {
    __typename
    ... on RepositoryConnection {
      nodes {
        id
        name
        location { name }
      }
    }
  }
}
""",
    "OpenMetadataAssets": """
query OpenMetadataAssets($selector: RepositorySelector!) {
  repositoryOrError(repositorySelector: $selector) {
    __typename
    ... on Repository {
      assetNodes {
        id
        assetKey { path }
        groupName
        description
        computeKind
        jobs { name }
        dependencies {
          asset { assetKey { path } }
        }
      }
    }
  }
}
""",
}

_PERSISTED_GRAPHQL_LUA = (
    Path(__file__).parent.joinpath("persisted_graphql.lua").read_text()
)


def openmetadata_route_plugins(namespace: str) -> list[OLApisixPluginConfig]:
    """Build the plugins that authenticate the ingestion and pin its queries.

    :param namespace: Namespace of the ApisixConsumer. The ingress controller
        names the consumer ``<namespace>_<name>``.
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
        OLApisixPluginConfig(
            name="serverless-pre-function",
            config={
                "phase": "access",
                "functions": [_PERSISTED_GRAPHQL_LUA],
                "persisted_queries": PERSISTED_QUERIES,
                "persisted_queries_max_body_bytes": MAX_BODY_BYTES,
            },
        ),
    ]
