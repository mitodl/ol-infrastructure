"""Pin the four mit-learn frontend slots and the origins mit-learn trusts for them."""

import json
import re
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).parents[2]
SLOTS = REPO / "local-dev/apps/mit-learn/frontend-slots.yaml"
NEXTJS_ROUTES = REPO / "local-dev/apps/mit-learn-nextjs/apisix-routes.yaml"
APP_ENV = REPO / "local-dev/apps/mit-learn/configmaps/app-env.yaml"
API_ROUTES = REPO / "local-dev/apps/mit-learn/apisix-routes.yaml"
SETUP = REPO / "local-dev/scripts/setup.sh"
HOSTS = {f"wt{n}.learn.mit.test": f"wt{n}" for n in range(1, 5)}


def _docs(path: Path) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc]


def _of_kind(path: Path, kind: str) -> list[dict[str, Any]]:
    return [doc for doc in _docs(path) if doc["kind"] == kind]


def _rules(path: Path) -> list[dict[str, Any]]:
    return [
        rule
        for route in _of_kind(path, "ApisixRoute")
        for rule in route["spec"]["http"]
    ]


def test_each_slot_host_reaches_its_slots_pod():
    services = {
        doc["metadata"]["name"]: doc["spec"] for doc in _of_kind(SLOTS, "Service")
    }
    served = {}
    for rule in _rules(SLOTS):
        (host,) = rule["match"]["hosts"]
        (backend,) = rule["backends"]
        service = services[backend["serviceName"]]
        (port,) = service["ports"]
        assert backend["servicePort"] == port["port"]
        # The standalone server's port in the slot pod.
        assert port["targetPort"] == 3000
        # frontend-slot.py labels each slot's pod this way.
        served[host] = service["selector"]["ol-local-dev/frontend-slot"]

    assert served == HOSTS
    (tls,) = _of_kind(SLOTS, "ApisixTls")
    assert set(tls["spec"]["hosts"]) == set(HOSTS)


def test_slot_routes_carry_the_frontend_routes_plugins():
    (frontend,) = _rules(NEXTJS_ROUTES)

    for rule in _rules(SLOTS):
        # learn.mit.test has no OIDC; login happens on the API host.
        assert rule["plugins"] == frontend["plugins"]
        assert "plugin_config_name" not in rule


def test_mit_learn_trusts_the_slot_origins():
    env = _of_kind(APP_ENV, "ConfigMap")[0]["data"]
    origins = {f"https://{host}" for host in HOSTS}
    cors_plugin = next(
        plugin
        for doc in _of_kind(API_ROUTES, "ApisixPluginConfig")
        for plugin in doc["spec"]["plugins"]
        if plugin["name"] == "cors"
    )

    # Without these, login cannot return to a slot and writes fail CORS or CSRF.
    assert origins <= set(json.loads(env["CSRF_TRUSTED_ORIGINS"]))
    assert origins <= set(json.loads(env["CORS_ALLOWED_ORIGINS"]))
    assert set(HOSTS) <= set(json.loads(env["ALLOWED_REDIRECT_HOSTS"]))
    assert origins <= set(cors_plugin["config"]["allow_origins"].split(","))
    # /etc/hosts has no wildcards.
    listed = set(re.findall(r'"(wt\d)\.learn\.\$\{ROOT_DOMAIN\}"', SETUP.read_text()))
    assert listed == {host.split(".")[0] for host in HOSTS}
