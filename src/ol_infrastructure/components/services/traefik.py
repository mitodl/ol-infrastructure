"""Traefik ingress controller components for Kubernetes."""

from typing import Any

import pulumi_kubernetes as kubernetes
from pulumi import ComponentResource, ResourceOptions


class OLTraefikMiddleware(ComponentResource):
    """
    Generic component for creating Traefik Middleware custom resources.
    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        middleware_name: str,
        namespace: str,
        spec: dict[str, Any],
        labels: dict[str, str] | None = None,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLTraefikMiddleware component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLTraefikMiddleware", name, None, opts
        )
        resource_options = ResourceOptions(parent=self).merge(opts)

        self.traefik_middleware = kubernetes.apiextensions.CustomResource(
            f"OLTraefikMiddleware-{name}",
            api_version="traefik.io/v1alpha1",
            kind="Middleware",
            metadata={
                "name": middleware_name,
                "namespace": namespace,
                **({"labels": labels} if labels else {}),
            },
            spec=spec,
            opts=resource_options,
        )
        # The name is read from the resource so that a route using this filter waits
        # for the middleware. Traefik answers 404 for a route without it.
        self.gateway_filter: dict[str, Any] = {
            "type": "ExtensionRef",
            "extensionRef": {
                "group": "traefik.io",
                "kind": "Middleware",
                "name": self.traefik_middleware.metadata["name"],
            },
        }
