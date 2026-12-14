"""Pulumi mocks for rendering local-dev's core infra modules."""

from typing import Any

import pulumi


class RecordingMocks(pulumi.runtime.Mocks):
    """Record each resource's inputs by (type, name)."""

    def __init__(self) -> None:
        self.resources: dict[tuple[str, str], dict[str, Any]] = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources[(args.typ, args.name)] = args.inputs
        return [f"{args.name}-id", args.inputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}
