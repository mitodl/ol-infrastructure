"""Checks on the addresses that may reach OpenMetadata while access is restricted."""

from ipaddress import ip_network


def checked_cidrs(cidrs: object) -> list[str]:
    """Return the CIDRs, or fail without putting any of them in the deploy log.

    :param cidrs: The decoded ``open_metadata:admin_client_cidrs`` value.
    :returns: The CIDRs in canonical form.
    :rtype: list[str]
    :raises ValueError: If the value is not a non-empty list of CIDR strings.
    """
    msg = (
        "open_metadata:admin_client_cidrs must be a non-empty JSON list of CIDR strings"
    )
    # ip_network reads a bare number as an address, so check the types first.
    if (
        not isinstance(cidrs, list)
        or not cidrs
        or not all(isinstance(cidr, str) for cidr in cidrs)
    ):
        raise ValueError(msg)
    try:
        return [str(ip_network(cidr)) for cidr in cidrs]
    except ValueError:
        raise ValueError(msg) from None
