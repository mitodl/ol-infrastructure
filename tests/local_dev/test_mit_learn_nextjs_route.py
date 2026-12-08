"""Pin that local-dev's APISIX passes Next.js headers through on learn.mit.test.

In production, learn.mit.edu reaches Next.js through Fastly and a Traefik
gateway, not APISIX. The gateway adds only ``X-Robots-Tag``, which Fastly strips
on delivery, and Fastly sets ``Strict-Transport-Security``, which local-dev
leaves out on purpose (see the note at the end of local-dev's ingress.py).
Every other header the browser gets is the one Next.js sent. Local-dev puts
APISIX in front of Next.js instead, so a plugin there that adds or overwrites a
response header would make local testing disagree with production.

Both checks are allowlists, so a newly added plugin fails until someone
confirms it leaves response headers alone and adds it here.
"""

from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import yaml

from tests.local_dev.test_ingress import _render

REPO = Path(__file__).parents[2]
ROUTES = REPO / "local-dev/apps/mit-learn-nextjs/apisix-routes.yaml"
HOST = "learn.mit.test"

# Plugins the learn.mit.test route may carry. redirect only answers plain HTTP
# with a redirect to HTTPS; it never touches a proxied response.
ROUTE_PLUGINS = {"redirect"}

# Plugins local-dev's global rules may carry. identity-header-strip's
# serverless-pre-function strips inbound identity headers and redirects OIDC
# hosts to https; it sets no header on a proxied response.
GLOBAL_RULE_PLUGINS = {"serverless-pre-function"}


def _serves_host(rule: dict[str, Any]) -> bool:
    hosts = rule.get("match", {}).get("hosts")
    return not hosts or any(fnmatch(HOST, host) for host in hosts)


def _frontend_rules() -> list[dict[str, Any]]:
    docs = list(yaml.safe_load_all(ROUTES.read_text()))
    return [
        rule
        for doc in docs
        if doc and doc.get("kind") == "ApisixRoute"
        for rule in doc["spec"]["http"]
        if _serves_host(rule)
    ]


def test_the_frontend_route_carries_only_allowed_plugins():
    """Rules in ROUTES serving learn.mit.test list only allowlisted plugins inline."""
    rules = _frontend_rules()
    assert rules, f"no rule serving {HOST} found in {ROUTES}"
    for rule in rules:
        # A shared ApisixPluginConfig can carry plugins this test cannot see,
        # so the rule must list its plugins inline.
        assert "plugin_config_name" not in rule, (
            f"{rule['name']} references plugin config {rule['plugin_config_name']}"
        )
        plugins = {plugin["name"] for plugin in rule.get("plugins", [])}
        assert plugins <= ROUTE_PLUGINS, (
            f"{rule['name']} carries {sorted(plugins - ROUTE_PLUGINS)}"
        )


def test_global_rules_carry_only_allowed_plugins(monkeypatch):
    """Global rules apply to learn.mit.test too, so they get the same check."""
    rules = [
        inputs
        for (typ, _), inputs in _render(monkeypatch).items()
        if typ == "kubernetes:apisix.apache.org/v2:ApisixGlobalRule"
    ]
    assert rules, "local-dev rendered no ApisixGlobalRule"
    for rule in rules:
        plugins = {plugin["name"] for plugin in rule["spec"]["plugins"]}
        assert plugins <= GLOBAL_RULE_PLUGINS, (
            f"{rule['metadata']['name']} carries "
            f"{sorted(plugins - GLOBAL_RULE_PLUGINS)}"
        )
