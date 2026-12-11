"""The Pulumi-rendered apps get their certificates from local-dev's CA issuer."""

import pytest

from ol_infrastructure.lib.local_dev_program import LOCAL_CA_ISSUER
from tests.local_dev.program_render import ROUTE, render_program

CERTIFICATE = "kubernetes:cert-manager.io/v1:Certificate"
APISIX_TLS = "kubernetes:apisix.apache.org/v2:ApisixTls"

# Hosts a program routes but whose ApisixTls another app applies: api.learn
# carries mitxonline's and learn-ai's prefixed routes beside mit-learn's own,
# and mit-learn's apisix-routes.yaml terminates TLS for it.
TLS_FROM_ELSEWHERE = {
    "mitxonline": {"api.learn.mit.test"},
    "learn-ai": {"api.learn.mit.test"},
}


def _of_type(mocks, typ):
    return [i for t, _, i in mocks.resources if t == typ]


@pytest.mark.parametrize("app", ["mitxonline", "learn-ai", "ol-analytics-api"])
def test_every_routed_host_gets_a_certificate_from_the_local_ca(
    app, tmp_path, monkeypatch
):
    mocks = render_program(app, tmp_path, monkeypatch)

    (cert,) = _of_type(mocks, CERTIFICATE)
    (apisix_tls,) = _of_type(mocks, APISIX_TLS)
    assert cert["spec"]["issuerRef"] == {
        "group": "cert-manager.io",
        "name": LOCAL_CA_ISSUER,
        "kind": "ClusterIssuer",
    }
    assert apisix_tls["spec"]["secret"]["name"] == cert["spec"]["secretName"]
    assert apisix_tls["spec"]["hosts"] == cert["spec"]["dnsNames"]

    routed = {
        host
        for route in _of_type(mocks, ROUTE)
        for rule in route["spec"]["http"]
        for host in rule["match"]["hosts"]
    }
    assert routed - TLS_FROM_ELSEWHERE.get(app, set()) <= set(cert["spec"]["dnsNames"])
    for inputs in (cert, apisix_tls):
        assert inputs["metadata"]["labels"]["ol.mit.edu/managed-by"] == (
            "local-dev-pulumi"
        )
