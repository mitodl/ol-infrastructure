"""Tests for the OLApplicationK8s webapp ingress NetworkPolicy.

The policy is what keeps every pod other than the gateway from reaching the
webapp, so these tests pin that it is off by default, that it selects the
webapp pods and nothing else, and that it admits the application port only
from the gateway pods and the metrics port only from the scraper namespace.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pulumi

# Python 3.14+ compatibility
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


class K8sMocks(pulumi.runtime.Mocks):
    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        return [args.name + "_id", args.inputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}


pulumi.runtime.set_mocks(K8sMocks())

from ol_infrastructure.components.services.k8s import (  # noqa: E402
    GranianConfig,
    OLApplicationK8s,
    OLApplicationK8sConfig,
    OLApplicationK8sWebappIngressConfig,
)

APPLICATION_PORT = 8073
METRICS_PORT = 9090


def _plain(value: Any) -> Any:
    """Turn the mocked provider's typed output objects into plain dicts and lists."""
    return json.loads(json.dumps(value))


def _base_config(**overrides) -> OLApplicationK8sConfig:
    defaults: dict[str, Any] = {
        "application_name": "myapp",
        "application_namespace": "myapp-ns",
        "application_image_repository": "registry.example.com/myapp",
        "application_docker_tag": "abc123",
        "application_lb_service_name": "myapp-service",
        "application_lb_service_port_name": "http",
        "application_config": {},
        "env_from_secret_names": ["myapp-secret"],
        "vault_k8s_resource_auth_name": "myapp-vault-auth",
        "project_root": "/tmp/myapp",  # noqa: S108
        "import_nginx_config": False,
        "application_port": APPLICATION_PORT,
        "k8s_global_labels": {
            "ol.mit.edu/application": "myapp",
            "ol.mit.edu/environment": "qa",
        },
    }
    defaults.update(overrides)
    return OLApplicationK8sConfig(**defaults)


def test_no_policy_by_default():
    app = OLApplicationK8s(_base_config(application_name="open"))
    assert app.webapp_network_policy is None


@pulumi.runtime.test
def test_policy_admits_only_the_gateway_and_the_scraper():
    app = OLApplicationK8s(
        _base_config(
            application_name="locked",
            webapp_ingress_config=OLApplicationK8sWebappIngressConfig(),
            granian_config=GranianConfig(enable_metrics=True),
        )
    )
    assert app.webapp_network_policy is not None

    def check(rendered):
        spec = _plain(rendered)
        assert spec["pod_selector"]["match_labels"] == {
            "ol.mit.edu/application": "locked",
            "ol.mit.edu/component": "webapp",
        }
        assert spec["policy_types"] == ["Ingress"]
        gateway_rule, metrics_rule = spec["ingress"]
        assert gateway_rule["from_"] == [
            {
                "namespace_selector": {
                    "match_labels": {"kubernetes.io/metadata.name": "operations"}
                },
                "pod_selector": {
                    "match_labels": {
                        "app.kubernetes.io/name": "apache-apisix",
                        "app.kubernetes.io/component": "gateway",
                    }
                },
            }
        ]
        assert gateway_rule["ports"] == [{"port": APPLICATION_PORT, "protocol": "TCP"}]
        assert metrics_rule["from_"] == [
            {
                "namespace_selector": {
                    "match_labels": {"kubernetes.io/metadata.name": "grafana"}
                }
            }
        ]
        assert metrics_rule["ports"] == [{"port": METRICS_PORT, "protocol": "TCP"}]

    return app.webapp_network_policy.spec.apply(check)


@pulumi.runtime.test
def test_no_metrics_rule_without_granian_metrics():
    app = OLApplicationK8s(
        _base_config(
            application_name="nometrics",
            webapp_ingress_config=OLApplicationK8sWebappIngressConfig(),
        )
    )
    assert app.webapp_network_policy is not None

    def check(rendered):
        ingress = _plain(rendered)
        assert len(ingress) == 1
        assert ingress[0]["ports"] == [{"port": APPLICATION_PORT, "protocol": "TCP"}]

    return app.webapp_network_policy.spec.ingress.apply(check)


@pulumi.runtime.test
def test_policy_port_is_the_service_port_when_derived():
    """The real apps leave application_port unset, so follow the Service port."""
    config = _base_config(
        application_name="derived",
        webapp_ingress_config=OLApplicationK8sWebappIngressConfig(),
    )
    config.application_port = None
    app = OLApplicationK8s(config)
    assert app.webapp_network_policy is not None

    def check(args):
        policy_ingress, service_ports = (_plain(arg) for arg in args)
        assert policy_ingress[0]["ports"][0]["port"] == service_ports[0]["port"]

    return pulumi.Output.all(
        app.webapp_network_policy.spec.ingress, app.application_service.spec.ports
    ).apply(check)


@pulumi.runtime.test
def test_no_metrics_rule_without_a_pod_monitor():
    app = OLApplicationK8s(
        _base_config(
            application_name="nomonitor",
            webapp_ingress_config=OLApplicationK8sWebappIngressConfig(),
            granian_config=GranianConfig(enable_metrics=True),
            manage_pod_monitor=False,
        )
    )
    assert app.webapp_network_policy is not None

    def check(rendered):
        assert len(_plain(rendered)) == 1

    return app.webapp_network_policy.spec.ingress.apply(check)
