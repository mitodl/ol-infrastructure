"""scim-for-keycloak plugin resources for Pulumi."""

from .remote_provider import (
    ScimAuthentication,
    ScimRemoteProvider,
    ScimRemoteProviderProvider,
    ScimRemoteProviderSpec,
    ScimUserAttribute,
)
from .service_provider import (
    ScimBulkConfig,
    ScimFilterConfig,
    ScimPatchConfig,
    ScimServiceProviderConfig,
    ScimServiceProviderConfigProvider,
    ScimServiceProviderSpec,
    ScimSupported,
)

__all__ = [
    "ScimAuthentication",
    "ScimBulkConfig",
    "ScimFilterConfig",
    "ScimPatchConfig",
    "ScimRemoteProvider",
    "ScimRemoteProviderProvider",
    "ScimRemoteProviderSpec",
    "ScimServiceProviderConfig",
    "ScimServiceProviderConfigProvider",
    "ScimServiceProviderSpec",
    "ScimSupported",
    "ScimUserAttribute",
]
