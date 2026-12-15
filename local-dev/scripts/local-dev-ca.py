#!/usr/bin/env python3
"""Create local-dev's root CA, or replace it when it no longer fits.

setup.sh runs this before it points mkcert at the root (CAROOT) to trust it and
to issue the wildcard certificate, and reads the CAROOT from what it prints. A
kept root is reused; one constrained to a different root domain, one close to
expiry, or one whose files don't match is first removed from the trust stores
it was installed in and then replaced. See
src/ol_infrastructure/lib/local_dev_ca.py.
"""

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import cyclopts
from cryptography import x509

from ol_infrastructure.lib.local_dev_ca import (
    ROOT_CERT_FILENAME,
    ROOT_KEY_FILENAME,
    default_caroot,
    thumbprint,
    unusable_reason,
    write_root,
)

app = cyclopts.App(help=__doc__)


def _say(message: str) -> None:
    # stdout carries only the CAROOT, for setup.sh to read.
    sys.stderr.write(f"{message}\n")


def _retire(caroot: Path, cert_pem: bytes) -> None:
    """Take the old root out of the trust stores while its files still exist."""
    try:
        x509.load_pem_x509_certificate(cert_pem)
    except ValueError as e:
        msg = (
            f"{caroot / ROOT_CERT_FILENAME} does not parse ({e}), so it can't be "
            "removed from your trust stores. Remove it by hand if you installed "
            f"it, delete {caroot}, and run setup.sh again."
        )
        raise SystemExit(msg) from e
    subprocess.run(
        ["mkcert", "-uninstall"],  # noqa: S607
        check=True,
        # stdout carries only the CAROOT.
        stdout=sys.stderr,
        env={**os.environ, "CAROOT": str(caroot)},
    )
    _say(
        "If you added the old root to Windows, remove it in an elevated "
        f"PowerShell: certutil -delstore Root {thumbprint(cert_pem)}"
    )
    # cert-manager reissues on a changed Certificate (new dnsNames after a
    # domain change), not on a changed CA.
    _say(
        "After the next tilt up, have cert-manager reissue from the new root: "
        "kubectl --context local-dev delete secret -A "
        "-l controller.cert-manager.io/fao=true"
    )


@app.default
def ensure(*, root_domain: str, caroot: Path | None = None) -> None:
    """Make ``caroot`` hold a root CA constrained to ``root_domain``; print it.

    :param root_domain: The domain every local hostname is under, e.g. mit.test.
    :param caroot: Directory mkcert uses as its CAROOT for local-dev. Defaults
        to the per-user one the core stack reads.
    """
    caroot = caroot or default_caroot()
    now = dt.datetime.now(dt.UTC)
    cert_path = caroot / ROOT_CERT_FILENAME
    key_path = caroot / ROOT_KEY_FILENAME
    if cert_path.exists():
        cert_pem = cert_path.read_bytes()
        reason = (
            unusable_reason(cert_pem, key_path.read_bytes(), root_domain, now)
            if key_path.exists()
            else "its key is missing"
        )
        if reason is None:
            _say(f"kept the local-dev root CA in {caroot}")
            sys.stdout.write(f"{caroot}\n")
            return
        _say(f"replacing the local-dev root CA: {reason}")
        _retire(caroot, cert_pem)
    write_root(caroot, root_domain, now)
    _say(f"created a local-dev root CA for {root_domain} in {caroot}")
    sys.stdout.write(f"{caroot}\n")


if __name__ == "__main__":
    app()
