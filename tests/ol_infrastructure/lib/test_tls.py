import ssl
from typing import cast

from ol_infrastructure.lib.tls import CERTIFI_SSL_CONTEXT

# Roots certifi dropped in 2026.10.23 that Debian's ca-certificates
# 20250419+deb13u1 still ships. httpx2 would trust them through the OS store if
# a call site dropped verify=CERTIFI_SSL_CONTEXT.
REMOVED_EMSIGN_ROOTS = {"emSign Root CA - C1", "emSign ECC Root CA - C3"}


def _trusted_common_names(context: ssl.SSLContext) -> set[str]:
    return {
        value
        for ca in context.get_ca_certs()
        for rdn in cast("tuple[tuple[tuple[str, str], ...], ...]", ca["subject"])
        for key, value in rdn
        if key == "commonName"
    }


def test_certifi_context_verifies_hostnames() -> None:
    assert CERTIFI_SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED
    assert CERTIFI_SSL_CONTEXT.check_hostname


def test_certifi_context_excludes_removed_emsign_roots() -> None:
    trusted = _trusted_common_names(CERTIFI_SSL_CONTEXT)
    assert trusted
    assert not trusted & REMOVED_EMSIGN_ROOTS
