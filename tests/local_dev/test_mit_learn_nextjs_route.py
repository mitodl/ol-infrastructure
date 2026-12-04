"""Pin that local-dev's learn.mit.test route passes Next.js headers through.

In production, learn.mit.edu reaches Next.js through Fastly and a Traefik
gateway, not APISIX. The gateway adds only ``X-Robots-Tag``, which Fastly strips
on delivery, so the browser gets the headers Next.js sends. Local-dev puts
APISIX in front of Next.js instead, and a header-setting plugin on that route
would overwrite what Next.js sends, so local testing would no longer match
production.
"""

from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).parents[2]
ROUTES = REPO / "local-dev/apps/mit-learn-nextjs/apisix-routes.yaml"

# APISIX plugins that add or overwrite response headers.
HEADER_SETTING_PLUGINS = {"response-rewrite", "cors"}


def _frontend_rules() -> list[dict[str, Any]]:
    docs = list(yaml.safe_load_all(ROUTES.read_text()))
    return [
        rule
        for doc in docs
        if doc and doc.get("kind") == "ApisixRoute"
        for rule in doc["spec"]["http"]
        if "learn.mit.test" in rule["match"].get("hosts", [])
    ]


def test_the_frontend_route_sets_no_response_headers():
    """No learn.mit.test rule carries a plugin that sets response headers."""
    rules = _frontend_rules()
    assert rules, f"no learn.mit.test rule found in {ROUTES}"
    for rule in rules:
        # A shared ApisixPluginConfig can carry a response-rewrite this test
        # cannot see, so the rule must list its plugins inline.
        assert "plugin_config_name" not in rule, (
            f"{rule['name']} references plugin config {rule['plugin_config_name']}"
        )
        plugins = {plugin["name"] for plugin in rule.get("plugins", [])}
        assert not plugins & HEADER_SETTING_PLUGINS, (
            f"{rule['name']} sets response headers with "
            f"{sorted(plugins & HEADER_SETTING_PLUGINS)}"
        )
