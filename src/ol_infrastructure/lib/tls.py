"""TLS verification for outbound HTTP calls made while a Pulumi program runs.

httpx verified against certifi's bundle by default; httpx2 verifies against the
operating system's trust store instead. The two differ: Debian's ca-certificates
20250419+deb13u1 in the runtime image still ships emSign Root CA - C1 and emSign
ECC Root CA - C3, which certifi dropped in 2026.10.23. Pass
``verify=CERTIFI_SSL_CONTEXT`` to every httpx2 request and client so these calls
keep certifi's trust set.
"""

import ssl

import certifi

CERTIFI_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
