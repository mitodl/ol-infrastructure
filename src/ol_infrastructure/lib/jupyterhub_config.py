"""Shared JupyterHub configuration helpers.

These utilities are consumed by multiple Pulumi application stacks (e.g.
``applications/jupyterhub`` and ``applications/jupyterhub_data``).  Placing
them here avoids cross-project imports, which is an anti-pattern in this
monorepo.
"""

from typing import Any

from pulumi import Output

from ol_infrastructure.components.services.k8s import (
    OLApplicationK8sWebappIngressConfig,
)
from ol_infrastructure.lib.ol_types import AlertTier, Component, K8sGlobalLabels


class InvalidAuthenticatorError(Exception):
    """Raised when an unsupported JupyterHub authenticator class is requested."""

    def __init__(self, authenticator_type: str) -> None:
        """Initialise with the unrecognised authenticator type name."""
        super().__init__(f"Invalid authenticator type: {authenticator_type}")


# Authenticators all have slightly different semantics for which traitlets
# are used from where. This function needs to spit out the entire block.
# At the moment this spits out the hub.config block,
# which we only use for authenticator configuration.
def get_authenticator_config(
    jupyterhub_deployment_config: dict[str, Any],
) -> dict[str, Any]:
    """Return the ``hub.config`` block for the given authenticator type.

    :param jupyterhub_deployment_config: Flat dict of deployment configuration
        values.  The following keys are recognised:

        * ``authenticator_class`` — one of ``"shared-password"``, ``"tmp"``,
          or ``"generic-oauth"`` (default ``"tmp"``).
        * ``admin_users`` — list of admin usernames (default ``[]``).
        * ``allowed_users`` — list of allowed usernames (default ``[]``).
        * ``shared_password`` — required when ``authenticator_class`` is
          ``"shared-password"``.
        * ``keycloak_base_url`` — base URL for Keycloak (default
          ``"https://sso.ol.mit.edu"``); used with ``"generic-oauth"``.
        * ``keycloak_realm`` — Keycloak realm name (default
          ``"ol-data-platform"``); used with ``"generic-oauth"``.
        * ``login_service`` — display name shown on the login button (default
          ``"MIT OL Data Platform"``); used with ``"generic-oauth"``.
        * ``username_claim`` — JWT claim mapped to the JupyterHub username
          (default ``"preferred_username"``); used with ``"generic-oauth"``.
        * ``base_url`` — public HTTPS base URL of this JupyterHub instance
          (e.g. ``"https://nb.data.ol.mit.edu"``); when provided the explicit
          ``oauth_callback_url`` is set so that the redirect_uri sent to the
          identity provider uses ``https://`` even when JupyterHub runs behind
          a TLS-terminating proxy; used with ``"generic-oauth"``.

    :returns: Dict suitable for use as the ``hub.config`` Helm value.
    :raises InvalidAuthenticatorError: If ``authenticator_class`` is not one
        of the recognised values.
    """
    authenticator_type = (
        jupyterhub_deployment_config.get("authenticator_class") or "tmp"
    )
    if authenticator_type not in ["shared-password", "tmp", "generic-oauth"]:
        raise InvalidAuthenticatorError(authenticator_type)

    admin_users_list = jupyterhub_deployment_config.get("admin_users") or []
    allowed_users_list = jupyterhub_deployment_config.get("allowed_users") or []
    auth_conf: dict[str, Any] = {
        "Authenticator": {
            "admin_users": admin_users_list,
            "allowed_users": allowed_users_list,
        }
    }
    if authenticator_type == "shared-password":
        auth_conf["SharedPasswordAuthenticator"] = {
            # Callers read this from config with require_object, which drops the
            # secure marking, so it is wrapped again before reaching Helm values.
            "admin_password": Output.secret(
                jupyterhub_deployment_config.get("shared_password")
            )
        }
        auth_conf["JupyterHub"] = {
            "authenticator_class": "shared-password",
        }
    elif authenticator_type == "tmp":
        auth_conf["JupyterHub"] = {"authenticator_class": "tmp"}
    elif authenticator_type == "generic-oauth":
        keycloak_base_url = (
            jupyterhub_deployment_config.get("keycloak_base_url")
            or "https://sso.ol.mit.edu"
        )
        realm = jupyterhub_deployment_config.get("keycloak_realm") or "ol-data-platform"
        auth_conf["JupyterHub"] = {"authenticator_class": "generic-oauth"}
        auth_conf["GenericOAuthenticator"] = {
            "authorize_url": (
                f"{keycloak_base_url}/realms/{realm}/protocol/openid-connect/auth"
            ),
            "token_url": (
                f"{keycloak_base_url}/realms/{realm}/protocol/openid-connect/token"
            ),
            "userdata_url": (
                f"{keycloak_base_url}/realms/{realm}/protocol/openid-connect/userinfo"
            ),
            "login_service": (
                jupyterhub_deployment_config.get("login_service")
                or "MIT OL Data Platform"
            ),
            "username_claim": (
                jupyterhub_deployment_config.get("username_claim")
                or "preferred_username"
            ),
            "scope": ["openid", "profile", "email"],
            "enable_auth_state": True,
        }
        base_url = jupyterhub_deployment_config.get("base_url")
        if base_url:
            auth_conf["GenericOAuthenticator"]["oauth_callback_url"] = (
                f"{base_url.rstrip('/')}/hub/oauth_callback"
            )
    return auth_conf


def jupyterhub_workload_labels(
    labels: K8sGlobalLabels, serving_alert_tier: AlertTier
) -> dict[str, dict[str, str]]:
    """Label each workload of a JupyterHub Helm release with its role and tier.

    The chart puts every one of these on a pod template (or, for ``singleuser``,
    on the pods KubeSpawner creates) and none on a selector, which is built from
    the chart's own ``component``/``app``/``release`` labels.

    A single user's notebook server dying is that user's restart, so it is
    notify. Placeholder pods and image pullers exist to be evicted or to idle,
    so they are ticket.

    :param labels: The stack's label model.
    :param serving_alert_tier: Tier for the hub and the proxy, the two workloads
        whose loss takes the service down for everyone.
    :returns: Label dicts keyed by chart section: ``hub`` and ``proxy`` for
        their ``labels``, ``user_scheduler`` and ``user_placeholder`` for
        ``scheduling.*.labels``, ``pre_puller`` for ``prePuller.labels`` and
        ``singleuser`` for ``singleuser.extraLabels``.
    :rtype: dict[str, dict[str, str]]
    """
    roles = {
        "hub": (Component.webapp, serving_alert_tier),
        "proxy": (Component.gateway, serving_alert_tier),
        "user_scheduler": (Component.controller, AlertTier.notify),
        "singleuser": (Component.worker, AlertTier.notify),
        "user_placeholder": (Component.worker, AlertTier.ticket),
        "pre_puller": (Component.agent, AlertTier.ticket),
    }
    return {
        section: labels.model_copy(
            update={"component": component, "alert_tier": alert_tier}
        ).model_dump()
        for section, (component, alert_tier) in roles.items()
    }


def proxy_ingress_from_gateway() -> dict[str, Any]:
    """Return ``proxy.chp.networkPolicy`` values that admit only APISIX.

    The chart's default opens the proxy's HTTP port to every pod in the cluster,
    which lets a compromised pod skip the authentication APISIX applies to the
    hub's routes. Pods labeled ``hub.jupyter.org/network-access-proxy-http`` in
    the release's own namespace are still admitted, by a rule the chart always
    renders.

    :returns: The Helm values block.
    :rtype: dict[str, Any]
    """
    gateway = OLApplicationK8sWebappIngressConfig()
    return {
        "allowedIngressPorts": [],
        "ingress": [
            {
                "from": [
                    {
                        "namespaceSelector": {
                            "matchLabels": {
                                "kubernetes.io/metadata.name": gateway.gateway_namespace
                            }
                        },
                        "podSelector": {"matchLabels": gateway.gateway_pod_labels},
                    }
                ],
                "ports": [{"port": "http", "protocol": "TCP"}],
            }
        ],
    }
