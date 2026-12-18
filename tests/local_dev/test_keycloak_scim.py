"""Pin local-dev's SCIM remote provider targets to the deployed definitions.

The providers' settings come from the deployed stacks' SCIM_PROVIDER_STANDARDS
(substructure/keycloak/scim.py), which tests/ol_infrastructure covers.
"""

import importlib
import sys
from pathlib import Path

import pytest

from bridge.lib.magic_numbers import DEFAULT_WSGI_PORT
from ol_infrastructure.applications.mitxonline import definition
from tests.local_dev.test_mitxonline_program import _any_bindings

REPO = Path(__file__).parents[2]
INFRA_DIR = REPO / "local-dev/infra"


@pytest.fixture
def keycloak_scim(monkeypatch):
    monkeypatch.syspath_prepend(str(INFRA_DIR))
    for name in [m for m in sys.modules if m == "modules" or m.startswith("modules.")]:
        monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("modules.keycloak_scim")


def test_mitxonline_url_uses_the_port_the_component_serves(keycloak_scim):
    """OLApplicationK8s serves DEFAULT_WSGI_PORT only without nginx or a port."""
    config = definition.application_config(_any_bindings())

    assert config.import_nginx_config is False
    assert config.application_port is None
    assert config.application_lb_service_name == definition.WEBAPP_SERVICE_NAME
    assert (
        f"http://{definition.WEBAPP_SERVICE_NAME}.{definition.NAMESPACE}"
        f".svc.cluster.local:{DEFAULT_WSGI_PORT}/scim/v2"
    ) == keycloak_scim.MITXONLINE_SCIM_BASE_URL
