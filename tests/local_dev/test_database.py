"""Render local-dev's shared Postgres under mocks."""

import asyncio
import importlib
import sys
from pathlib import Path
from typing import Any

import pulumi

# Python 3.14+ compatibility, as tests/local_dev/program_render.py does.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

INFRA_DIR = Path(__file__).parents[2] / "local-dev/infra"
CLUSTER = "kubernetes:postgresql.cnpg.io/v1:Cluster"


class RecordingMocks(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources: dict[tuple[str, str], dict[str, Any]] = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources[(args.typ, args.name)] = args.inputs
        return [f"{args.name}-id", args.inputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}


def _render(
    monkeypatch, *, memory_limit: str, max_connections: int
) -> dict[tuple[str, str], dict[str, Any]]:
    monkeypatch.syspath_prepend(str(INFRA_DIR))
    for name in [m for m in sys.modules if m == "modules" or m.startswith("modules.")]:
        monkeypatch.delitem(sys.modules, name)
    mocks = RecordingMocks()
    pulumi.runtime.set_mocks(mocks, preview=False)
    import pulumi_kubernetes as k8s  # noqa: PLC0415

    helpers = importlib.import_module("modules.helpers")
    database = importlib.import_module("modules.database")

    @pulumi.runtime.test
    def program():
        _k8s = helpers.make_resource_opts(k8s.Provider("k3d-local"))
        database.create_database(
            _k8s,
            k8s.core.v1.Namespace("local-infra"),
            "0.0.0",
            "17",
            memory_limit=memory_limit,
            max_connections=max_connections,
        )
        return pulumi.Output.from_input(None)

    program()
    return mocks.resources


def test_memory_limit_and_max_connections_reach_the_cluster_spec(monkeypatch):
    resources = _render(monkeypatch, memory_limit="1Gi", max_connections=150)
    spec = resources[(CLUSTER, "local-pg-cluster")]["spec"]

    assert spec["resources"]["limits"]["memory"] == "1Gi"
    assert spec["postgresql"]["parameters"]["max_connections"] == "150"
