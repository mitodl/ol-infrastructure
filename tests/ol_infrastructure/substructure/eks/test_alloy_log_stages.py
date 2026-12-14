"""Every stage.match selector must be one Alloy's LogQL parser accepts.

Alloy (v1.20.0) rejects backtick-quoted line filters, and one bad selector
fails the reload of the whole pod_logs pipeline, so every other stage
silently stays on the previous config.
"""

import json
import re
from collections.abc import Callable

import pytest

from ol_infrastructure.substructure.aws.eks import grafana

STAGE_CONFIGS = [
    grafana._apisix_cookie_metrics_alloy_config,
    grafana._keycloak_olapps_idp_login_redact_alloy_config,
    grafana._apisix_low_value_log_drop_alloy_config,
    grafana._log_proxy_access_log_drop_alloy_config,
    grafana._edxapp_waffle_no_request_drop_alloy_config,
    grafana._stdio_mcp_jsonrpc_drop_alloy_config,
]


def _selectors(stage_config: Callable[[], str]) -> list[str]:
    return [
        # River string escapes are a subset of JSON's
        json.loads(f'"{raw}"')
        for raw in re.findall(r'selector\s*=\s*"((?:[^"\\]|\\.)*)"', stage_config())
    ]


@pytest.mark.parametrize("stage_config", STAGE_CONFIGS, ids=lambda f: f.__name__)
def test_selectors_use_no_backtick_strings(stage_config: Callable[[], str]) -> None:
    """Alloy's LogQL parser rejects backtick-quoted line filters."""
    selectors = _selectors(stage_config)
    assert selectors
    for selector in selectors:
        assert "`" not in selector, selector


def test_stdio_mcp_line_filter_matches_jsonrpc_only() -> None:
    """The filter survives River and LogQL unescaping as "jsonrpc":"2.0"."""
    (selector,) = _selectors(grafana._stdio_mcp_jsonrpc_drop_alloy_config)
    (literal,) = re.findall(r'\|= "((?:[^"\\]|\\.)*)"', selector)
    needle = json.loads(f'"{literal}"')
    assert needle in '{"result":{"tools":[]},"jsonrpc":"2.0","id":"a1"}'
    assert needle not in '{"level":"info","msg":"fetched https://example.com"}'
