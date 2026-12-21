"""The query-logging Corefile keeps in-cluster lookups working and unlogged."""

import re

from ol_infrastructure.infrastructure.aws.eks.core_dns import QUERY_LOGGING_COREFILE


def _blocks() -> dict[str, list[str]]:
    """Map each server block's zones to the plugin lines inside it."""
    return {
        zones: [line.strip().split()[0] for line in body.splitlines() if line.strip()]
        for zones, body in re.findall(
            r"^(\S.*?) \{\n(.*?)^\}", QUERY_LOGGING_COREFILE, re.MULTILINE | re.DOTALL
        )
    }


def test_only_external_names_are_logged() -> None:
    """In-cluster and search-path lookups are most of the volume."""
    assert [zones for zones, plugins in _blocks().items() if "log" in plugins] == [
        ".:53"
    ]


def test_ready_waits_for_the_kubernetes_plugin() -> None:
    """A second ``ready`` block would replace the plugins the first waits for."""
    with_ready = [plugins for plugins in _blocks().values() if "ready" in plugins]
    assert len(with_ready) == 1
    assert "kubernetes" in with_ready[0]
