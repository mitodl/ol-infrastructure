"""The ingestion script and the gateway route have to name the same queries."""

import re
from pathlib import Path

import ol_infrastructure.substructure.open_metadata as open_metadata_substructure
from ol_infrastructure.applications.dagster.openmetadata_gateway import (
    OPENMETADATA_KEY_HEADER,
    PERSISTED_QUERIES,
)

# Read as text: the script imports OpenMetadata's ingestion package, which only its
# own image has.
SCRIPT = (
    Path(open_metadata_substructure.__file__)
    .parent.joinpath("scripts", "dagster_metadata.py")
    .read_text()
)


def test_script_names_exactly_the_persisted_queries():
    assert set(re.findall(r'"(OpenMetadata[A-Z]\w+)"', SCRIPT)) == set(
        PERSISTED_QUERIES
    )


def test_script_sends_the_header_the_gateway_reads():
    assert f'"{OPENMETADATA_KEY_HEADER}"' in SCRIPT


def test_each_persisted_query_is_one_named_read():
    """Dagster runs the only operation in the document, so each must hold one."""
    for name, query in PERSISTED_QUERIES.items():
        assert re.findall(r"^(\w+) (\w+)", query, re.MULTILINE) == [("query", name)]
