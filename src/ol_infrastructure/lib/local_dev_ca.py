"""local-dev's own root CA, the one its browsers trust and cert-manager signs with.

Deployed clusters issue certificates from Let's Encrypt. Local-dev issues them
from this root, through a cert-manager ClusterIssuer, so the root's key is in
the cluster (a Secret in cert-manager's namespace). It is name constrained to
the developer's root domain and to in-cluster Service names, and to no IP
address, so whoever reads that Secret cannot mint a certificate for any
other site that a client enforcing name constraints accepts (OpenSSL's and
cryptography's verifiers do; browsers have not been checked). It is also
limited to TLS server and client certificates, for clients that apply a CA's
extended key usage.

mkcert's own root cannot do this: it carries no name constraints, and its
``pathlen:0`` rules out a constrained intermediate beneath it. setup.sh
creates this root with ``local-dev/scripts/local-dev-ca.py``, points mkcert at
it (CAROOT) to trust it and to issue the gateway's wildcard certificate, and
copies it to ``local-dev/certs/rootCA.pem``, where everything else reads it.
The core stack loads it with ``load_local_ca``. It lives per user, outside any
checkout (``default_caroot``), as mkcert's own root does, so every worktree
shares the one trusted root.
"""

import datetime as dt
import getpass
import ipaddress
import os
import socket
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# What the root may sign for. OpenSSL and Go apply a CA's extended key usage
# to every certificate beneath it (checked 2026-12-07: both reject an S/MIME
# and a code-signing leaf from this root), so to them the key in the cluster
# signs TLS certificates only.
ROOT_USAGES = x509.ExtendedKeyUsage(
    [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]
)
# mkcert's file names, so the directory works as its CAROOT.
ROOT_CERT_FILENAME = "rootCA.pem"
ROOT_KEY_FILENAME = "rootCA-key.pem"
# In-cluster Service names, for platform services that serve TLS to pods.
CLUSTER_SERVICE_DOMAIN = "svc.cluster.local"
# mkcert's own root lasts ten years.
ROOT_LIFETIME = dt.timedelta(days=3650)
# Reissue before the root runs out, so no cluster serves an expired chain.
REISSUE_BEFORE_EXPIRY = dt.timedelta(days=30)
# Allow for clock skew between the host and the cluster.
BACKDATE = dt.timedelta(hours=1)


@dataclass(frozen=True)
class LocalCA:
    cert_pem: str
    key_pem: str


def default_caroot() -> Path:
    """Where setup.sh keeps the root, per user as mkcert keeps its own."""
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(data_home) / "ol-local-dev" / "ca"


def permitted_domains(root_domain: str) -> list[str]:
    return [root_domain, CLUSTER_SERVICE_DOMAIN]


def name_constraints(root_domain: str) -> x509.NameConstraints:
    return x509.NameConstraints(
        permitted_subtrees=[x509.DNSName(d) for d in permitted_domains(root_domain)],
        # Name constraints restrict only the name types they list, so without
        # these an IP SAN would be unconstrained.
        excluded_subtrees=[
            x509.IPAddress(ipaddress.ip_network("0.0.0.0/0")),
            x509.IPAddress(ipaddress.ip_network("::/0")),
        ],
    )


def issue_root(
    root_domain: str, now: dt.datetime
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    # Named as mkcert names its roots (who and where), so a developer can tell
    # it apart in a trust store.
    subject = x509.Name(
        [
            x509.NameAttribute(
                NameOID.ORGANIZATION_NAME, "MIT Open Learning local-dev"
            ),
            x509.NameAttribute(
                NameOID.ORGANIZATIONAL_UNIT_NAME,
                f"{getpass.getuser()}@{socket.gethostname()}",
            ),
            x509.NameAttribute(NameOID.COMMON_NAME, f"local-dev CA for {root_domain}"),
        ]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(now + ROOT_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(name_constraints(root_domain), critical=True)
        .add_extension(ROOT_USAGES, critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return cert, key


def unusable_reason(
    cert_pem: bytes, key_pem: bytes, root_domain: str, now: dt.datetime
) -> str | None:
    """Return why a kept root cannot go on being used, or None if it can."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
    except ValueError as e:
        return f"it does not parse ({e})"
    if cert.public_key() != key.public_key():
        return "its key does not match its certificate"
    scope = {type(e.value): e.value for e in cert.extensions}
    if scope.get(x509.NameConstraints) != name_constraints(root_domain):
        return f"it is not constrained to {root_domain}"
    if scope.get(x509.ExtendedKeyUsage) != ROOT_USAGES:
        return "it is not limited to TLS certificates"
    if cert.not_valid_after_utc - now <= REISSUE_BEFORE_EXPIRY:
        return f"it expires on {cert.not_valid_after_utc:%Y-%m-%d}"
    return None


def thumbprint(cert_pem: bytes) -> str:
    """Return the SHA-1 hash Windows' certutil matches a certificate by."""
    cert = x509.load_pem_x509_certificate(cert_pem)
    # Windows names certificates by SHA-1 thumbprint; this identifies, it
    # doesn't protect anything.
    return cert.fingerprint(hashes.SHA1()).hex()  # noqa: S303


def write_root(caroot: Path, root_domain: str, now: dt.datetime) -> LocalCA:
    """Issue a root and write it into ``caroot`` under mkcert's file names."""
    cert, key = issue_root(root_domain, now)
    ca = LocalCA(
        cert_pem=cert.public_bytes(serialization.Encoding.PEM).decode(),
        key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    )
    caroot.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_path = caroot / ROOT_KEY_FILENAME
    key_path.touch(mode=0o600)
    key_path.write_text(ca.key_pem)
    (caroot / ROOT_CERT_FILENAME).write_text(ca.cert_pem)
    return ca


def load_local_ca(
    caroot: Path, root_domain: str, now: dt.datetime | None = None
) -> LocalCA:
    """Return the root setup.sh created, or explain how to create it."""
    now = now or dt.datetime.now(dt.UTC)
    try:
        cert_pem = (caroot / ROOT_CERT_FILENAME).read_bytes()
        key_pem = (caroot / ROOT_KEY_FILENAME).read_bytes()
    except FileNotFoundError:
        reason: str | None = f"there is none in {caroot}"
    else:
        reason = unusable_reason(cert_pem, key_pem, root_domain, now)
        if reason is None:
            return LocalCA(cert_pem=cert_pem.decode(), key_pem=key_pem.decode())
    msg = (
        f"local-dev's root CA can't be used: {reason}.\n"
        f"Run LOCAL_DEV_ROOT_DOMAIN={root_domain} ./local-dev/scripts/setup.sh "
        "(add --skip-hosts if the hostnames already resolve) to create it and "
        "trust it."
    )
    raise SystemExit(msg)
