"""local-dev's shared Valkey takes TLS and a password, and every app uses both."""

import asyncio
import datetime as dt
import importlib
import re
import sys
from pathlib import Path
from typing import Any

import pulumi
import pytest
import yaml

from local_dev.ca import LocalCA, write_root
from local_dev.program import LOCAL_CA_ISSUER
from local_dev.valkey import (
    VALKEY_HOST,
    VALKEY_PASSWORD,
    VALKEY_PLAINTEXT_PORT,
    valkey_celery_url,
    valkey_url,
)
from tests.local_dev.infra_mocks import RecordingMocks

# Python 3.14+ compatibility, as tests/local_dev/program_render.py does.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

LOCAL_DEV = Path(__file__).parents[2] / "local-dev"
STATEFULSET = "kubernetes:apps/v1:StatefulSet"
CERTIFICATE = "kubernetes:cert-manager.io/v1:Certificate"
# Variables an app also hands to Celery, by app directory. odl-video-service's
# settings.py sets CELERY_RESULT_BACKEND = REDIS_URL.
ALSO_CELERY = {("odl-video-service", "REDIS_URL")}
HAND_WRITTEN = (
    "mit-learn/secrets.yaml",
    "ocw-studio/secrets.yaml",
    "odl-video-service/configmaps/app-env.yaml",
    "micromasters/configmaps/app-env.yaml",
)


def _render_cache(monkeypatch, local_ca: LocalCA) -> dict[tuple[str, str], Any]:
    monkeypatch.syspath_prepend(str(LOCAL_DEV / "infra"))
    for name in [m for m in sys.modules if m == "modules" or m.startswith("modules.")]:
        monkeypatch.delitem(sys.modules, name)
    mocks = RecordingMocks()
    pulumi.runtime.set_mocks(mocks, preview=False)
    import pulumi_kubernetes as k8s  # noqa: PLC0415

    helpers = importlib.import_module("modules.helpers")
    cache = importlib.import_module("modules.cache")

    @pulumi.runtime.test
    def program():
        cache.create_cache(
            helpers.make_resource_opts(k8s.Provider("k3d-local")),
            k8s.core.v1.Namespace("local-infra"),
            local_ca,
            k8s.apiextensions.CustomResource(
                "issuer", api_version="cert-manager.io/v1", kind="ClusterIssuer"
            ),
        )
        return pulumi.Output.from_input(None)

    program()
    return mocks.resources


def _tls_secret_name(resources) -> str:
    spec = resources[(CERTIFICATE, "valkey-certificate")]["spec"]
    assert spec["issuerRef"] == {"kind": "ClusterIssuer", "name": LOCAL_CA_ISSUER}
    assert spec["dnsNames"] == [VALKEY_HOST]
    pod = resources[(STATEFULSET, "valkey")]["spec"]["template"]["spec"]
    (mounted,) = (
        v["secret"]["secretName"] for v in pod["volumes"] if v["name"] == "tls"
    )
    assert mounted == spec["secretName"]
    return mounted


def test_a_replaced_root_gets_a_new_certificate_and_rolls_the_pod(
    monkeypatch, tmp_path
):
    now = dt.datetime.now(dt.UTC)
    first = write_root(tmp_path / "a", "mit.test", now)
    second = write_root(tmp_path / "b", "mit.test", now)

    before = _tls_secret_name(_render_cache(monkeypatch, first))
    assert _tls_secret_name(_render_cache(monkeypatch, first)) == before
    assert _tls_secret_name(_render_cache(monkeypatch, second)) != before


@pytest.mark.parametrize("path", HAND_WRITTEN)
def test_hand_written_manifests_use_tls_and_the_password(path):
    docs = yaml.safe_load_all((LOCAL_DEV / "apps" / path).read_text())
    env = {
        key: value
        for doc in docs
        if doc
        for key, value in {**doc.get("data", {}), **doc.get("stringData", {})}.items()
        if VALKEY_HOST in str(value)
    }
    assert env
    for key, value in env.items():
        match = re.search(r":\d+/(\d+)", value)
        assert match, value
        celery = key.startswith("CELERY") or (path.split("/")[0], key) in ALSO_CELERY
        url = valkey_celery_url if celery else valkey_url
        assert value == url(int(match[1]))


@pytest.mark.parametrize("service", ["lms", "cms"])
def test_open_edx_authenticates_on_the_plaintext_port(service):
    path = LOCAL_DEV / f"apps/openedx/configmaps/{service}-config.yaml"
    data = yaml.safe_load(path.read_text())["data"]

    assert data["CELERY_BROKER_HOSTNAME"] == f"{VALKEY_HOST}:{VALKEY_PLAINTEXT_PORT}"
    assert data["CELERY_BROKER_USER"] == "default"
    assert data["CELERY_BROKER_PASSWORD"] == VALKEY_PASSWORD
