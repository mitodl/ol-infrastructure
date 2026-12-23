"""Tests for the check on the OpenMetadata admin address list."""

import traceback

import pytest

from ol_infrastructure.applications.open_metadata.access_allowlist import checked_cidrs


def test_cidrs_are_returned() -> None:
    """A bare address becomes a single-address network."""
    assert checked_cidrs(["192.0.2.7", "198.51.100.0/24"]) == [
        "192.0.2.7/32",
        "198.51.100.0/24",
    ]


@pytest.mark.parametrize(
    "cidrs",
    [
        [],
        {},
        None,
        "192.0.2.7/32",
        [3221225991],
        ["192.0.2.7/32", None],
        ["192.0.2.7/24"],
    ],
)
def test_a_bad_list_fails_without_showing_an_address(cidrs: object) -> None:
    """An empty list would let in only Concourse and lock every admin out."""
    with pytest.raises(ValueError, match="admin_client_cidrs") as error:
        checked_cidrs(cidrs)
    # Only the source lines of the traceback are left out, not the error text.
    assert "192.0.2" not in "".join(traceback.format_exception_only(error.value))
    assert error.value.__suppress_context__ or error.value.__context__ is None
