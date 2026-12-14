"""Keycloak operator and instance for core infrastructure.

Provisions:
  - Keycloak Operator (official keycloak-k8s-resources manifests)
  - Keycloak CustomResource (CR) instance backed by the shared CNPG cluster
  - APISIX routing (ApisixRoute + ApisixTls) for the Keycloak hostname

The olapps realm is created separately in the apps-infra stack.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pulumi_kubernetes as k8s
import requests
import yaml as pyyaml
from pulumi import Alias, ResourceOptions

from ol_infrastructure.lib.k8s_crds import keycloak_operator_crd_urls


@dataclass
class IdentityCoreResources:
    """Resources created by the identity-core module."""

    operator_crds: k8s.yaml.v2.ConfigGroup
    operator: k8s.yaml.v2.ConfigGroup
    instance: k8s.apiextensions.CustomResource
    admin_secret: k8s.core.v1.Secret


def create_identity_core(  # noqa: PLR0913
    _k8s: Callable[..., ResourceOptions],
    k8s_provider: k8s.Provider,  # noqa: ARG001
    local_infra_ns: k8s.core.v1.Namespace,
    apisix_release: k8s.helm.v3.Release,
    tls_secret: k8s.core.v1.Secret,
    keycloak_operator_version: str,
    keycloak_image: str,
    keycloak_hostname: str,
    keycloak_url: str,  # noqa: ARG001
    root_domain: str,  # noqa: ARG001
    db_cluster: k8s.apiextensions.CustomResource,
) -> IdentityCoreResources:
    """Deploy Keycloak operator, instance, and routes (no realm).

    ``keycloak_image`` must be a pre-built (``kc.sh build`` already run) image
    with the OL theme and SPI jars in ``/opt/keycloak/providers``; the instance
    starts it with ``--optimized``. Any image built from
    ``local-dev/keycloak/Dockerfile`` qualifies, as does the published
    ``mitodl/keycloak`` the core stack defaults to.
    """
    kc_base = (
        "https://raw.githubusercontent.com/keycloak/"
        f"keycloak-k8s-resources/{keycloak_operator_version}/kubernetes"
    )

    # CRDs first — cluster-scoped, no namespace patching needed.
    operator_crds = k8s.yaml.v2.ConfigGroup(
        "keycloak-operator-crds",
        files=keycloak_operator_crd_urls(kc_base),
        opts=_k8s(parent=local_infra_ns, delete_before_replace=False),
    )

    # Fetch the operator deployment manifest and patch namespace to local-infra
    # before passing to ConfigGroup (yaml.v2 dropped transformations support).
    resp = requests.get(f"{kc_base}/kubernetes.yml", timeout=30)
    resp.raise_for_status()
    kc_resources = [doc for doc in pyyaml.safe_load_all(resp.text) if doc is not None]
    for doc in kc_resources:
        if doc.get("metadata") and doc["kind"] not in (
            "ClusterRole",
            "ClusterRoleBinding",
            "CustomResourceDefinition",
        ):
            doc["metadata"]["namespace"] = "local-infra"

    operator = k8s.yaml.v2.ConfigGroup(
        "keycloak-operator",
        objs=kc_resources,
        opts=_k8s(
            parent=local_infra_ns,
            delete_before_replace=False,
            depends_on=[operator_crds],
        ),
    )

    admin_secret = k8s.core.v1.Secret(
        "keycloak-admin-secret",
        metadata={
            "name": "keycloak-admin-credentials",
            "namespace": "local-infra",
        },
        string_data={
            "username": "admin",
            "password": "admin",  # pragma: allowlist secret
        },
        opts=_k8s(parent=local_infra_ns),
    )

    # Note: instance explicitly depends on the database cluster being ready.
    # The pg-app-credentials secret is created in the core stack (database.py),
    # so we need to ensure the cluster is ready before attempting to create
    # the Keycloak instance.
    instance = k8s.apiextensions.CustomResource(
        "keycloak-instance",
        api_version="k8s.keycloak.org/v2beta1",
        kind="Keycloak",
        metadata={
            "name": "keycloak",
            "namespace": "local-infra",
        },
        spec={
            "instances": 1,
            "image": keycloak_image,
            # The image is pre-built (kc.sh build was run during Docker build).
            # startOptimized=True uses that build; False would re-run kc.sh build
            # on every pod start (slow). The image already has organization baked
            # in, so we do NOT set features.enabled here — that would cause a
            # build-time options mismatch and crash with --optimized.
            "startOptimized": True,
            "hostname": {
                "hostname": f"https://{keycloak_hostname}",
            },
            "http": {
                "httpEnabled": True,
                "tlsSecret": "local-dev-tls",  # pragma: allowlist secret
            },
            # KC 26: use proxy.headers instead of the deprecated KC_PROXY env var.
            "proxy": {"headers": "xforwarded"},
            "db": {
                "vendor": "postgres",
                "host": "local-pg-rw.local-infra.svc.cluster.local",
                "port": 5432,
                "database": "keycloak",
                "usernameSecret": {
                    "name": "pg-app-credentials",
                    "key": "username",
                },
                "passwordSecret": {
                    "name": "pg-app-credentials",
                    "key": "password",
                },
            },
            "bootstrapAdmin": {
                "user": {
                    "secret": "keycloak-admin-credentials"  # pragma: allowlist secret
                },
            },
            "ingress": {"enabled": False},  # Routed through APISIX.
            "additionalOptions": [
                # Use local cache instead of Infinispan for single-instance
                # deployments. Infinispan is designed for clustered HA setups
                # and requires significant memory for distributed state.
                # Local cache disables clustering and reduces memory footprint
                # by ~40-50%, from ~1700Mi requests to ~800-1000Mi.
                # Appropriate for local development and testing only.
                {"name": "cache", "value": "local"},
                # Reduce embedded cache entry limits to match local dev
                # workload sizes. Default values are sized for production
                # with many concurrent users. Local dev typically has fewer
                # entries, reducing pre-allocation waste.
                {"name": "cache-embedded-keys-max-count", "value": "1000"},
                {
                    "name": "cache-embedded-client-sessions-max-count",
                    "value": "1000",
                },
                {
                    "name": "cache-embedded-authorization-max-count",
                    "value": "1000",
                },
                # Explicitly select the OL freemarker login SPI. The image
                # ships two custom implementations; without this the
                # jcputney freemarker override is used by default and
                # causes an NPE in KC 26.5.
                {"name": "spi-login--provider", "value": "ol-freemarker"},
                # Prevent Infinispan sticky-session cookies from destabilising
                # single-instance deployments.
                {
                    "name": (
                        "spi-sticky-session-encoder-infinispan-should-attach-route"
                    ),
                    "value": "false",
                },
                {
                    "name": "spi-email-smtp-host",
                    "value": "mailpit.local-infra.svc.cluster.local",
                },
                {"name": "spi-email-smtp-port", "value": "1025"},
                {"name": "spi-email-smtp-auth", "value": "false"},
                {"name": "spi-email-smtp-ssl", "value": "false"},
                {"name": "spi-email-smtp-starttls", "value": "false"},
                # scim-for-keycloak. The jar is baked into the image, but the
                # plugin only serves its admin backend once these are set, and
                # the apps-infra stack configures the outbound SCIM providers
                # through that backend. Same values as the deployed stacks in
                # applications/keycloak/__main__.py. No license key: the image
                # carries the enterprise build, whose EnterpriseMetaInfoExtender
                # makes the key a free-version-only requirement.
                #
                # The admin backend compares the request URL against the
                # configured Keycloak URL; the host reaches it through APISIX on
                # a different port than the CR advertises, so an exact match
                # fails.
                {
                    "name": "spi-realm-restapi-extension-scim-admin-url-check",
                    "value": "no-context-path",
                },
                # Lets admin-cli password-grant tokens reach the admin backend,
                # so kc-admin.sh-style scripts can read the SCIM config without
                # a browser session.
                {
                    "name": "spi-realm-restapi-extension-scim-accept-admin-cli-login",
                    "value": "true",
                },
                # Serves the plugin's own admin console from the welcome page,
                # which is where provisioning attempts and the replay queue are
                # visible. The plugin logs a warning when this is not "scim".
                {"name": "spi-theme-welcome-theme", "value": "scim"},
            ],
            # Without a CPU request Keycloak gets the smallest CPU share on its
            # node and the gateway's token exchange (3s by default, 10s on
            # mitxonline's login routes here) times out whenever the LMS or
            # Studio is busy. The operator's default liveness tolerance (3
            # misses, 10s apart, each with a 1s timeout) then restarts it under
            # the same load, and a restart costs ~1.5 cores and every sign-in
            # until it is back. failureThreshold 12 at the operator's default
            # 10s period gives it two minutes.
            "resources": {
                "requests": {"cpu": "500m"},
                "limits": {"memory": "2Gi"},
            },
            "livenessProbe": {"failureThreshold": 12},
            "env": [
                # Image has OTel compiled in at build time. Without a
                # receiver, SDK init timeouts destabilise the pod.
                {"name": "OTEL_SDK_DISABLED", "value": "true"},
                {"name": "KC_HOSTNAME_STRICT", "value": "false"},
            ],
        },
        opts=_k8s(
            parent=local_infra_ns,
            depends_on=[operator, admin_secret, db_cluster],
        ).merge(
            # Same CRD storage, so the apiVersion change is a state identity
            # change only; without the alias Pulumi would replace the instance.
            ResourceOptions(
                aliases=[Alias(type_="kubernetes:k8s.keycloak.org/v2alpha1:Keycloak")]
            )
        ),
    )

    # APISIX routing for the Keycloak hostname.
    k8s.apiextensions.CustomResource(
        "keycloak-apisix-route",
        api_version="apisix.apache.org/v2",
        kind="ApisixRoute",
        metadata={"name": "keycloak-route", "namespace": "local-infra"},
        spec={
            "ingressClassName": "apache-apisix",
            "http": [
                {
                    "name": "keycloak",
                    "match": {
                        "hosts": [keycloak_hostname],
                        "paths": ["/*"],
                    },
                    "backends": [
                        {"serviceName": "keycloak-service", "servicePort": 8080}
                    ],
                    "plugins": [
                        {
                            "name": "proxy-rewrite",
                            "enable": True,
                            "config": {"scheme": "http"},
                        }
                    ],
                }
            ],
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[apisix_release, instance]),
    )

    k8s.apiextensions.CustomResource(
        "keycloak-apisix-tls",
        api_version="apisix.apache.org/v2",
        kind="ApisixTls",
        metadata={"name": "keycloak-tls", "namespace": "local-infra"},
        spec={
            "ingressClassName": "apache-apisix",
            "hosts": [keycloak_hostname],
            "secret": {"name": "local-dev-tls", "namespace": "local-infra"},
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[apisix_release, tls_secret]),
    )

    return IdentityCoreResources(
        operator_crds=operator_crds,
        operator=operator,
        instance=instance,
        admin_secret=admin_secret,
    )
