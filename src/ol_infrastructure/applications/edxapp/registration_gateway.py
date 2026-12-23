"""Require the registration token at the gateway for LMS account creation.

MITx Online and xPRO create their learners' LMS accounts from their own servers and
send a shared secret in ``X-Access-Token``. edx-platform doesn't check it, and its
``ALLOW_PUBLIC_ACCOUNT_CREATION`` setting refuses the apps' calls along with everyone
else's, so the gateway checks it.
"""

import pulumi_kubernetes as kubernetes
from pulumi import ResourceOptions
from pydantic import BaseModel

from ol_infrastructure.components.services.apisix import (
    OLApisixPluginConfig,
    OLApisixRouteConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SResources,
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
)
from ol_infrastructure.lib.pulumi_helper import StackInfo

REGISTRATION_CONSUMER_NAME = "edxapp-registration"
REGISTRATION_TOKEN_HEADER = "X-Access-Token"  # noqa: S105
REGISTRATION_TOKEN_SECRET_NAME = "registration-access-token"  # noqa: S105  # pragma: allowlist secret
# Every URL edx-platform routes to RegistrationView (user_authn/urls_common.py).
# Studio includes the same URLs, so its hosts need the rule as well. The trailing
# wildcards cover what Django's URL patterns accept past the literal path.
REGISTRATION_PATHS = [
    "/create_account*",
    "/api/user/v1/account/registration*",
    "/api/user/v2/account/registration*",
    "/user_api/v1/account/registration*",
    "/user_api/v2/account/registration*",
]


class RegistrationTokenConfig(BaseModel):
    """Where Vault keeps the token the deployment's app sends."""

    # Relative to the deployment's secret-<env_prefix> mount.
    vault_path: str
    vault_key: str


def registration_route_plugins(namespace: str) -> list[OLApisixPluginConfig]:
    """Build the plugins that admit only the app's registration token.

    :param namespace: Namespace of the ApisixConsumer. The ingress controller
        names the consumer ``<namespace>_<name>``.
    :returns: Plugin configs for the registration route.
    :rtype: list[OLApisixPluginConfig]
    """
    return [
        # key-auth also takes the key from ?apikey=, which would put the token in
        # the access logs, and it has no option to turn that off.
        OLApisixPluginConfig(
            name="fault-injection",
            config={
                "abort": {
                    "http_status": 401,
                    "body": f"{REGISTRATION_TOKEN_HEADER} is required.\n",
                    "vars": [[["http_x_access_token", "!", "~~", "."]]],
                }
            },
        ),
        OLApisixPluginConfig(
            name="key-auth",
            config={"header": REGISTRATION_TOKEN_HEADER, "hide_credentials": True},
        ),
        # key-auth accepts the key of any consumer in the cluster, e.g. Tika's.
        OLApisixPluginConfig(
            name="consumer-restriction",
            config={"whitelist": [f"{namespace}_{REGISTRATION_CONSUMER_NAME}"]},
        ),
    ]


def registration_route_config(
    *,
    route_name: str,
    namespace: str,
    hosts: list[str],
    shared_plugin_config_name: str,
    backend_service_name: str,
) -> OLApisixRouteConfig:
    """Build the route that guards account creation on one service's hosts.

    :param route_name: Name of the rule within its ApisixRoute.
    :param namespace: The deployment's Kubernetes namespace.
    :param hosts: Every host the service answers on, the backend host included.
    :param shared_plugin_config_name: The deployment's shared ApisixPluginConfig.
    :param backend_service_name: The LMS or Studio webapp Service.
    :returns: The route rule, matched ahead of the service's catch-all.
    :rtype: OLApisixRouteConfig
    """
    return OLApisixRouteConfig(
        route_name=route_name,
        priority=20,
        plugins=registration_route_plugins(namespace),
        shared_plugin_config_name=shared_plugin_config_name,
        hosts=hosts,
        paths=REGISTRATION_PATHS,
        backend_service_name=backend_service_name,
        backend_service_port="http",
        backend_resolve_granularity="endpoint",
    )


def create_registration_consumer(
    *,
    token_config: RegistrationTokenConfig,
    namespace: str,
    k8s_global_labels: dict[str, str],
    stack_info: StackInfo,
    vault_k8s_resources: OLVaultK8SResources,
) -> kubernetes.apiextensions.CustomResource:
    """Create the APISIX consumer that holds the registration token.

    :param token_config: Where Vault keeps the token.
    :param namespace: The deployment's Kubernetes namespace.
    :param k8s_global_labels: Labels for the created objects.
    :param stack_info: The stack's environment prefix and suffix.
    :param vault_k8s_resources: The deployment's Vault auth resources.
    :returns: The ApisixConsumer, for the routes to depend on.
    :rtype: kubernetes.apiextensions.CustomResource
    """
    resource_prefix = f"ol-{stack_info.env_prefix}-edxapp-registration"
    token_secret = OLVaultK8SSecret(
        f"{resource_prefix}-token-{stack_info.env_suffix}",
        OLVaultK8SStaticSecretConfig(
            name=REGISTRATION_TOKEN_SECRET_NAME,
            namespace=namespace,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=REGISTRATION_TOKEN_SECRET_NAME,
            labels=k8s_global_labels,
            mount=f"secret-{stack_info.env_prefix}",
            mount_type="kv-v1",
            path=token_config.vault_path,
            # The ingress controller reads a key-auth consumer's key from `key`.
            templates={"key": f'{{{{ get .Secrets "{token_config.vault_key}" }}}}'},
            vaultauth=vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True, depends_on=[vault_k8s_resources]
        ),
    )
    return kubernetes.apiextensions.CustomResource(
        f"{resource_prefix}-consumer-{stack_info.env_suffix}",
        api_version="apisix.apache.org/v2",
        kind="ApisixConsumer",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=REGISTRATION_CONSUMER_NAME,
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec={
            "ingressClassName": "apache-apisix",
            "authParameter": {
                "keyAuth": {"secretRef": {"name": REGISTRATION_TOKEN_SECRET_NAME}},
            },
        },
        opts=ResourceOptions(depends_on=[token_secret]),
    )
