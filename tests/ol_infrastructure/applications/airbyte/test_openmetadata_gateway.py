"""The ingestion script, the route's Lua and its Secret have to agree on names."""

import re
from pathlib import Path

import ol_infrastructure.substructure.open_metadata as open_metadata_substructure
from ol_infrastructure.applications.airbyte.openmetadata_gateway import (
    OPENMETADATA_KEY_HEADER,
    openmetadata_admin_client_secret_data,
    openmetadata_route_plugins,
)

# Read as text: the script imports OpenMetadata's ingestion package, which only its
# own image has.
SCRIPT = (
    Path(open_metadata_substructure.__file__)
    .parent.joinpath("scripts", "airbyte_metadata.py")
    .read_text()
)


def test_script_sends_the_header_the_gateway_reads():
    assert f'"{OPENMETADATA_KEY_HEADER}"' in SCRIPT


def test_plugin_config_and_secret_hold_every_field_the_lua_reads():
    reads = openmetadata_route_plugins("airbyte", "http://airbyte", "admin-client")[-1]
    provided = set(reads.config) | set(openmetadata_admin_client_secret_data("i", "s"))

    fields = set(re.findall(r"conf\.(\w+)", reads.config["functions"][0]))

    assert fields
    assert fields <= provided
    assert reads.secret_ref == "admin-client"  # noqa: S105  # pragma: allowlist secret
