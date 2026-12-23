"""Airbyte's web route must log who made each change.

Everyone shares Airbyte's one admin account, so the gateway's log is the only record
of the person. Losing the plugin from the route breaks nothing that anybody would
notice. The stack can't be imported under test, so the check reads its source.
"""

import ast
from pathlib import Path

from ol_infrastructure.applications import airbyte


def _route_plugins(route_name: str) -> list[str]:
    """Return the source of each plugin on the named route."""
    tree = ast.parse((Path(airbyte.__path__[0]) / "__main__.py").read_text())
    routes = [
        {keyword.arg: keyword.value for keyword in call.keywords}
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "OLApisixRouteConfig"
    ]
    (route,) = [
        route for route in routes if ast.literal_eval(route["route_name"]) == route_name
    ]
    plugins = route["plugins"]
    assert isinstance(plugins, ast.List)
    return [ast.unparse(plugin) for plugin in plugins.elts]


def test_the_web_route_logs_the_signed_in_user() -> None:
    """The plugin reads the header that the login on the same route sets."""
    plugins = _route_plugins("airbyte-web")
    assert "gateway_actor_log_plugin()" in plugins
    assert any("get_full_oidc_plugin_config" in plugin for plugin in plugins)
