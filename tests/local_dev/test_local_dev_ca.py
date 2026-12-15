"""local-dev's root CA: what it may sign, and when setup.sh replaces it."""

import datetime as dt
import ipaddress
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from ol_infrastructure.lib.local_dev_ca import (
    ROOT_CERT_FILENAME,
    ROOT_KEY_FILENAME,
    ROOT_USAGES,
    default_caroot,
    load_local_ca,
    thumbprint,
    write_root,
)

REPO = Path(__file__).parents[2]
CLI = REPO / "local-dev/scripts/local-dev-ca.py"
NOW = dt.datetime(2026, 12, 7, tzinfo=dt.UTC)


def _leaf(ca, san: x509.GeneralName) -> x509.Certificate:
    """Sign a server certificate straight from the root, as cert-manager's CA
    issuer and mkcert do.
    """
    root = x509.load_pem_x509_certificate(ca.cert_pem.encode())
    root_key = serialization.load_pem_private_key(ca.key_pem.encode(), None)
    assert isinstance(root_key, ec.EllipticCurvePrivateKey)
    key = ec.generate_private_key(ec.SECP256R1())
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([]))
        .issuer_name(root.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - dt.timedelta(hours=1))
        .not_valid_after(NOW + dt.timedelta(days=90))
        .add_extension(x509.SubjectAlternativeName([san]), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
            critical=False,
        )
        .sign(root_key, hashes.SHA256())
    )


def _verify(ca, leaf: x509.Certificate, subject, now: dt.datetime = NOW) -> None:
    """Verify as a TLS client that trusts only this root would."""
    store = Store([x509.load_pem_x509_certificate(ca.cert_pem.encode())])
    PolicyBuilder().store(store).time(now).build_server_verifier(subject).verify(
        leaf, []
    )


@pytest.mark.parametrize("root_domain", ["mit.test", "mycompany.test"])
def test_the_root_signs_its_domain_and_service_names_only(tmp_path, root_domain):
    ca = write_root(tmp_path, root_domain, NOW)

    for host in (f"api.learn.{root_domain}", "valkey.local-infra.svc.cluster.local"):
        _verify(ca, _leaf(ca, x509.DNSName(host)), x509.DNSName(host))

    other_domain = "mycompany.test" if root_domain == "mit.test" else "mit.test"
    for host in ("accounts.google.com", f"api.learn.{other_domain}"):
        with pytest.raises(VerificationError):
            _verify(ca, _leaf(ca, x509.DNSName(host)), x509.DNSName(host))
    loopback = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    with pytest.raises(VerificationError):
        _verify(ca, _leaf(ca, loopback), loopback)


def test_the_root_signs_tls_certificates_and_no_other_ca(tmp_path):
    ca = write_root(tmp_path, "mit.test", NOW)
    root = x509.load_pem_x509_certificate(ca.cert_pem.encode())

    constraints = root.extensions.get_extension_for_class(x509.BasicConstraints)
    assert constraints.critical
    assert constraints.value.path_length == 0
    assert root.extensions.get_extension_for_class(x509.NameConstraints).critical
    usages = root.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert usages == ROOT_USAGES
    assert (tmp_path / ROOT_KEY_FILENAME).stat().st_mode & 0o077 == 0


def test_every_checkout_shares_one_root_per_user(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert default_caroot() == tmp_path / "ol-local-dev/ca"
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_caroot() == tmp_path / ".local/share/ol-local-dev/ca"


def test_the_core_stack_loads_a_root_that_fits(tmp_path):
    written = write_root(tmp_path, "mycompany.test", NOW)

    assert load_local_ca(tmp_path, "mycompany.test", NOW) == written


@pytest.mark.parametrize(
    ("damage", "root_domain", "now", "reason"),
    [
        ("delete", "mit.test", NOW, "there is none in"),
        (None, "mycompany.test", NOW, "not constrained to mycompany.test"),
        (None, "mit.test", NOW + dt.timedelta(days=3640), "it expires on"),
        ("swap key", "mit.test", NOW, "its key does not match"),
    ],
    ids=["missing", "other root domain", "expiring", "key from another root"],
)
def test_the_core_stack_refuses_a_root_that_does_not_fit(
    tmp_path, damage, root_domain, now, reason
):
    write_root(tmp_path, "mit.test", NOW)
    if damage == "delete":
        (tmp_path / ROOT_CERT_FILENAME).unlink()
    elif damage == "swap key":
        other = write_root(tmp_path / "other", "mit.test", NOW)
        (tmp_path / ROOT_KEY_FILENAME).write_text(other.key_pem)

    with pytest.raises(SystemExit) as exc:
        load_local_ca(tmp_path, root_domain, now)

    assert reason in str(exc.value)
    assert f"LOCAL_DEV_ROOT_DOMAIN={root_domain} ./local-dev/scripts/setup.sh" in str(
        exc.value
    )


def _run_cli(tmp_path: Path, caroot: Path, root_domain: str) -> tuple[str, str, str]:
    """Run the setup.sh step with mkcert stubbed; return its stdout, its stderr
    and the mkcert calls (with the CAROOT each saw).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "mkcert"
    stub.write_text(
        '#!/usr/bin/env bash\necho "mkcert $* CAROOT=$CAROOT" >> "$STUB_LOG"\n'
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "mkcert.log"
    log.touch()
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(CLI),
            "--caroot",
            str(caroot),
            "--root-domain",
            root_domain,
        ],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_LOG": str(log),
        },
    )
    log_text = log.read_text()
    log.write_text("")
    return result.stdout, result.stderr, log_text


def test_setup_keeps_a_root_that_fits_and_replaces_one_for_another_domain(tmp_path):
    caroot = tmp_path / "ca"

    out, err, calls = _run_cli(tmp_path, caroot, "mit.test")
    # setup.sh reads the CAROOT from stdout.
    assert out == f"{caroot}\n"
    assert err.startswith("created")
    assert calls == ""
    first = (caroot / ROOT_CERT_FILENAME).read_bytes()

    out, err, calls = _run_cli(tmp_path, caroot, "mit.test")
    assert out == f"{caroot}\n"
    assert err.startswith("kept")
    assert calls == ""
    assert (caroot / ROOT_CERT_FILENAME).read_bytes() == first

    out, err, calls = _run_cli(tmp_path, caroot, "mycompany.test")
    assert out == f"{caroot}\n"
    assert "not constrained to mycompany.test" in err
    # The old root leaves the trust stores before its files are replaced, and
    # Windows' copy is named for removal by hand.
    assert calls == f"mkcert -uninstall CAROOT={caroot}\n"
    assert f"certutil -delstore Root {thumbprint(first)}" in err
    assert load_local_ca(caroot, "mycompany.test")


def test_setup_retires_a_root_whose_key_is_gone(tmp_path):
    caroot = tmp_path / "ca"
    _run_cli(tmp_path, caroot, "mit.test")
    (caroot / ROOT_KEY_FILENAME).unlink()

    _, err, calls = _run_cli(tmp_path, caroot, "mit.test")

    assert "its key is missing" in err
    assert calls == f"mkcert -uninstall CAROOT={caroot}\n"
    assert load_local_ca(caroot, "mit.test")


@pytest.mark.skipif(not shutil.which("mkcert"), reason="mkcert is not installed")
def test_mkcert_issues_the_gateway_wildcard_from_the_root(tmp_path):
    """Mkcert loads a root it did not create, and the wildcard it signs passes the
    root's name constraints.
    """
    ca = write_root(tmp_path, "mit.test", dt.datetime.now(dt.UTC))
    cert_file = tmp_path / "wildcard.pem"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "mkcert",
            "-cert-file",
            str(cert_file),
            "-key-file",
            str(tmp_path / "wildcard-key.pem"),
            "*.learn.mit.test",
        ],
        check=True,
        capture_output=True,
        env={**os.environ, "CAROOT": str(tmp_path), "TRUST_STORES": "none"},
    )
    leaf = x509.load_pem_x509_certificate(cert_file.read_bytes())

    _verify(ca, leaf, x509.DNSName("api.learn.mit.test"), now=dt.datetime.now(dt.UTC))
