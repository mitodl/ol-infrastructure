"""The LMS problem_check rate limit, against a real APISIX.

Routes are built from the same helpers the edxapp stack uses
(``problem_check_route_exprs``, ``problem_check_session_digest_plugin`` and
``problem_check_rate_limit_plugin`` in
src/ol_infrastructure/applications/edxapp/problem_check_rate_limit.py).
The match exprs are translated into route ``vars`` the way
apisix-ingress-controller 2.2.0 does (``ApisixRouteHTTPMatchExprs.ToVars``),
and a ``secretRef`` Secret's keys are merged into the plugin config as its
``buildPluginConfig`` does.

Three gateways:

- ``rate_limit_apisix`` swaps the Redis policy for ``local``, to cover which
  requests are counted and under which key without Redis.
- ``shared_redis_gateways`` runs two gateways against one Valkey that requires a
  password and serves only TLS, signed by a CA the gateways trust, as the edxapp
  ElastiCache does. One session's submissions spread across both must add up to
  one limit, as they do across the gateway pods in production.
- A host on ``rate_limit_apisix`` carries the production Redis config pointed at
  nothing, to prove an unreachable Redis lets requests through.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ol_infrastructure.applications.edxapp.problem_check_rate_limit import (
    PROBLEM_CHECK_RATE_LIMIT_REDIS_DATABASE,
    problem_check_rate_limit_plugin,
    problem_check_route_exprs,
    problem_check_session_digest_plugin,
)
from tests.apisix_integration.conftest import requires_docker, run_apisix

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

pytestmark = [requires_docker, pytest.mark.integration]

COOKIE = "mitx-test-edx-lms-sessionid"
LIMIT = 3
LMS_HOST = "lms.test"
UNREACHABLE_REDIS_HOST_HEADER = "redis.test"
PROBLEM_CHECK = (
    "/courses/course-v1:MITx+8.02+2026_Fall/xblock/"
    "block-v1:MITx+8.02+2026_Fall+type@problem+block@prob-question_response"
    "/handler/xmodule_handler/problem_check"
)
_session_ids = itertools.count()
TEST_REDIS_PASSWORD = "not-a-secret"  # noqa: S105  # pragma: allowlist secret

# Matches the edxapp ElastiCache (engine="valkey", engine_version="7.2" in
# applications/edxapp/__main__.py).
VALKEY_IMAGE = "valkey/valkey:7.2-alpine"
REDIS_NETWORK = "ol-apisix-integration-test-rate-limit"
REDIS_CONTAINER = "ol-apisix-integration-test-rate-limit-redis"
# The name the gateways reach Valkey by, and the name its certificate is for.
REDIS_HOSTNAME = "problem-check-redis.test"
REDIS_READY_TIMEOUT_SECONDS = 30

# apisix-ingress-controller 2.2.0, api/v2/apisixroute_types.go
_SCOPE_TO_VAR = {"Path": lambda _: "uri", "Variable": lambda name: name}
_OP_TO_EXPR = {"Equal": "==", "RegexMatch": "~~"}
DEAD_UPSTREAM = {"type": "roundrobin", "nodes": {"127.0.0.1:1": 1}}


def _to_vars(exprs: list[dict[str, Any]]) -> list[list[str]]:
    result = []
    for expr in exprs:
        subject = expr["subject"]
        if subject["scope"] == "Cookie":
            var = f"cookie_{subject['name']}"
        else:
            var = _SCOPE_TO_VAR[subject["scope"]](subject.get("name"))
        result.append([var, _OP_TO_EXPR[expr["op"]], expr["value"]])
    return result


def _plugins(redis_host: str, *, local: bool = False) -> dict[str, Any]:
    """Return the route's plugins as the ingress controller renders them."""
    digest = problem_check_session_digest_plugin(COOKIE)
    limit = problem_check_rate_limit_plugin(
        count=LIMIT,
        time_window=60,
        redis_host=redis_host,
        redis_secret_name="unused",  # pragma: allowlist secret
    )
    # What secretRef merges in from the VSO-rendered Secret.
    limit_config = {**limit.config, "redis_password": TEST_REDIS_PASSWORD}
    if local:
        limit_config = {
            key: value
            for key, value in limit_config.items()
            if not key.startswith("redis_")
        }
        limit_config["policy"] = "local"
    return {digest.name: digest.config, limit.name: limit_config}


def _problem_check_route(
    route_id: str, host: str, plugins: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": route_id,
        "host": host,
        "uri": "/courses/*",
        "priority": 10,
        "vars": _to_vars(problem_check_route_exprs(COOKIE)),
        "upstream": DEAD_UPSTREAM,
        "plugins": plugins,
    }


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )


def _write_tls_material(directory: Path) -> Path:
    """Write a CA and a Valkey server certificate it signed. Return the CA path."""
    now = dt.datetime.now(tz=dt.UTC)
    valid = {
        "not_valid_before": now - dt.timedelta(minutes=5),
        "not_valid_after": now + dt.timedelta(days=1),
    }
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ol-test-ca")])
    ca_cert = (
        x509.CertificateBuilder(**valid)
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = (
        x509.CertificateBuilder(**valid)
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, REDIS_HOSTNAME)])
        )
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(REDIS_HOSTNAME)]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    pem = serialization.Encoding.PEM
    ca_path = directory / "ca.crt"
    ca_path.write_bytes(ca_cert.public_bytes(pem))
    (directory / "server.crt").write_bytes(server_cert.public_bytes(pem))
    (directory / "server.key").write_bytes(
        server_key.private_bytes(
            pem,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path


def _valkey_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return _docker(
        "exec",
        REDIS_CONTAINER,
        "valkey-cli",
        "--tls",
        "--cacert",
        "/tls/ca.crt",
        "--sni",
        REDIS_HOSTNAME,
        "-a",
        TEST_REDIS_PASSWORD,
        "--no-auth-warning",
        *args,
    )


def _wait_for_valkey() -> None:
    deadline = time.monotonic() + REDIS_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _valkey_cli("ping").stdout.strip() == "PONG":
            return
        time.sleep(0.5)
    logs = _docker("logs", REDIS_CONTAINER)
    pytest.fail(
        f"Valkey did not become ready within {REDIS_READY_TIMEOUT_SECONDS}s:\n"
        f"{logs.stdout}{logs.stderr}"
    )


@pytest.fixture(scope="module")
def rate_limit_apisix(tmp_path_factory) -> Generator[str]:
    routes = {
        "routes": [
            _problem_check_route(
                "lms-problem-check", LMS_HOST, _plugins("unused", local=True)
            ),
            {
                "id": "lms-default",
                "host": LMS_HOST,
                "uri": "/*",
                "priority": 0,
                "upstream": DEAD_UPSTREAM,
            },
            # Nothing listens here, so every Redis call fails.
            _problem_check_route(
                "lms-problem-check-redis",
                UNREACHABLE_REDIS_HOST_HEADER,
                _plugins("127.0.0.1"),
            ),
        ]
    }
    with run_apisix(
        tmp_path_factory.mktemp("apisix-rate-limit-conf"),
        routes,
        container_name="ol-apisix-integration-test-rate-limit",
    ) as base_url:
        yield base_url


@pytest.fixture(scope="module")
def shared_redis_gateways(tmp_path_factory) -> Generator[tuple[str, str]]:
    """Two gateways sharing one password-protected, TLS-only Valkey."""
    tls_dir = tmp_path_factory.mktemp("valkey-tls")
    ca_path = _write_tls_material(tls_dir)

    _docker("rm", "-f", REDIS_CONTAINER)
    _docker("network", "rm", REDIS_NETWORK)
    created = _docker("network", "create", REDIS_NETWORK)
    if created.returncode != 0:
        pytest.fail(f"could not create the Docker network: {created.stderr}")
    try:
        started = _docker(
            "run",
            "-d",
            "--name",
            REDIS_CONTAINER,
            "--network",
            REDIS_NETWORK,
            "--network-alias",
            REDIS_HOSTNAME,
            # As the owner of the TLS files: pytest makes its temp directories
            # 0700, so the image's own valkey user cannot read them on Linux.
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{tls_dir}:/tls:ro",
            VALKEY_IMAGE,
            "valkey-server",
            "--port",
            "0",
            "--tls-port",
            "6379",
            "--tls-cert-file",
            "/tls/server.crt",
            "--tls-key-file",
            "/tls/server.key",
            "--tls-ca-cert-file",
            "/tls/ca.crt",
            "--tls-auth-clients",
            "no",
            "--requirepass",
            TEST_REDIS_PASSWORD,
        )
        if started.returncode != 0:
            pytest.fail(f"could not start Valkey: {started.stderr}")
        _wait_for_valkey()

        routes = {
            "routes": [
                _problem_check_route(
                    "lms-problem-check", LMS_HOST, _plugins(REDIS_HOSTNAME)
                )
            ]
        }
        with (
            run_apisix(
                tmp_path_factory.mktemp("apisix-shared-redis-a"),
                routes,
                container_name="ol-apisix-integration-test-rate-limit-a",
                network=REDIS_NETWORK,
                trusted_ca=ca_path,
            ) as gateway_a,
            run_apisix(
                tmp_path_factory.mktemp("apisix-shared-redis-b"),
                routes,
                container_name="ol-apisix-integration-test-rate-limit-b",
                network=REDIS_NETWORK,
                trusted_ca=ca_path,
            ) as gateway_b,
        ):
            yield gateway_a, gateway_b
    finally:
        _docker("rm", "-f", REDIS_CONTAINER)
        _docker("network", "rm", REDIS_NETWORK)


def _request(
    base_url: str,
    *,
    method: str = "POST",
    path: str = PROBLEM_CHECK,
    session: str | None = None,
    host: str = LMS_HOST,
) -> tuple[int, dict[str, str]]:
    headers = {"Host": host}
    if session is not None:
        headers["Cookie"] = f"csrftoken=abc; {COOKIE}={session}"
    response = urllib3.PoolManager(retries=False).request(
        method,
        f"{base_url}{path}",
        headers=headers,
        redirect=False,
        timeout=10.0,
    )
    return response.status, dict(response.headers)


@pytest.fixture
def send(rate_limit_apisix) -> Callable[..., tuple[int, dict[str, str]]]:
    def _send(**kwargs: Any) -> tuple[int, dict[str, str]]:
        return _request(rate_limit_apisix, **kwargs)

    return _send


def _new_session() -> str:
    return f"session-{next(_session_ids)}"


def test_session_is_rejected_with_429_past_the_limit(send):
    session = _new_session()
    statuses = [send(session=session)[0] for _ in range(LIMIT)]

    # 502: allowed through to the (dead) upstream.
    assert statuses == [502] * LIMIT
    status, headers = send(session=session)
    assert status == 429
    assert headers["X-RateLimit-Remaining"] == "0"


def test_each_session_has_its_own_counter(send):
    """Also fails if the digest were missing: limit-count would then key every
    session on remote_addr and share one counter.
    """
    exhausted = _new_session()
    for _ in range(LIMIT + 1):
        send(session=exhausted)

    status, headers = send(session=_new_session())

    assert status == 502
    assert headers["X-RateLimit-Remaining"] == str(LIMIT - 1)


def test_request_without_session_cookie_is_not_limited(send):
    """Without the cookie limit-count would key on remote_addr, the Fastly edge
    many learners share. The route must not match at all instead.
    """
    results = [send() for _ in range(LIMIT * 2)]

    assert {status for status, _ in results} == {502}
    assert not any("X-RateLimit-Remaining" in headers for _, headers in results)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", PROBLEM_CHECK),
        ("POST", PROBLEM_CHECK.replace("problem_check", "problem_show")),
        ("POST", f"{PROBLEM_CHECK}/extra"),
    ],
)
def test_other_requests_fall_through_to_the_catch_all(send, method, path):
    session = _new_session()
    results = [
        send(method=method, path=path, session=session) for _ in range(LIMIT * 2)
    ]

    assert {status for status, _ in results} == {502}
    assert not any("X-RateLimit-Remaining" in headers for _, headers in results)


def test_unreachable_redis_fails_open(send):
    """An unreachable Redis lets submissions through instead of failing them.
    That host has no catch-all, so a route APISIX rejected would answer 404.
    """
    session = _new_session()
    statuses = [
        send(session=session, host=UNREACHABLE_REDIS_HOST_HEADER)[0]
        for _ in range(LIMIT * 2)
    ]

    assert statuses == [502] * (LIMIT * 2)


def test_gateways_sharing_redis_enforce_one_limit(shared_redis_gateways):
    """Submissions spread across two gateways add up to one limit.

    Each gateway alone sees at most two of the four requests, under a limit of
    three, so the 429 only comes if both count in the shared Valkey. A Redis auth
    or TLS failure would fail open (allow_degradation) and let all four through.
    """
    gateway_a, gateway_b = shared_redis_gateways
    session = _new_session()
    gateways = itertools.cycle(shared_redis_gateways)

    statuses = [_request(next(gateways), session=session)[0] for _ in range(LIMIT)]

    assert statuses == [502] * LIMIT
    for gateway in (gateway_a, gateway_b):
        status, headers = _request(gateway, session=session)
        assert status == 429
        assert headers["X-RateLimit-Remaining"] == "0"


def test_redis_counter_key_holds_a_digest_not_the_session(shared_redis_gateways):
    gateway_a, _ = shared_redis_gateways
    session = f"{_new_session()}-raw-credential"
    _request(gateway_a, session=session)

    scanned = _valkey_cli(
        "-n", str(PROBLEM_CHECK_RATE_LIMIT_REDIS_DATABASE), "--scan"
    ).stdout
    keys = scanned.split()

    digest = hashlib.sha256(session.encode()).hexdigest()
    assert any(key.endswith(digest) for key in keys), keys
    assert not any(session in key for key in keys), keys
