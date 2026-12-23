"""Tests for the Traefik middleware component."""

from typing import Any

import pulumi
from pulumi.runtime import Mocks

from ol_infrastructure.components.services.traefik import OLTraefikMiddleware


class _Mocks(Mocks):
    def new_resource(
        self, args: pulumi.runtime.MockResourceArgs
    ) -> tuple[str, dict[str, Any]]:
        return f"{args.name}_id", args.inputs

    def call(self, _args: pulumi.runtime.MockCallArgs) -> dict[str, Any]:
        return {}


@pulumi.runtime.test
def test_a_route_that_uses_the_filter_depends_on_the_middleware() -> Any:
    """Traefik answers 404 for a route whose middleware doesn't exist."""
    pulumi.runtime.set_mocks(_Mocks())
    middleware = OLTraefikMiddleware(
        "allow",
        middleware_name="allow",
        namespace="app",
        spec={"ipAllowList": {"sourceRange": ["192.0.2.7/32"]}},
        labels={"ou": "operations"},
    )
    name = middleware.gateway_filter["extensionRef"]["name"]
    assert isinstance(name, pulumi.Output)

    async def check() -> None:
        assert middleware.traefik_middleware in await name.resources()
        assert await name.future() == "allow"
        metadata = await middleware.traefik_middleware.metadata.future()
        assert metadata["labels"] == {"ou": "operations"}

    return pulumi.Output.from_input(check())
