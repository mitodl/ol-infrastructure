"""Valkey (Redis-compatible) cache for the local-dev infra stack."""

import hashlib
from collections.abc import Callable

import pulumi_kubernetes as k8s
from pulumi import Output, ResourceOptions

from bridge.lib.versions import VALKEY_VERSION
from local_dev.ca import LocalCA, thumbprint
from local_dev.program import LOCAL_CA_ISSUER
from local_dev.valkey import (
    VALKEY_HOST,
    VALKEY_NAME,
    VALKEY_NAMESPACE,
    VALKEY_PASSWORD,
    VALKEY_PLAINTEXT_PORT,
    VALKEY_TLS_PORT,
)

CONFIG_DIR = "/etc/valkey"
CONFIG_FILENAME = "valkey.conf"
TLS_DIR = "/etc/valkey-tls"
# Valkey reads its certificate only at startup, so a renewal under a running
# pod goes unnoticed until the old one expires. Long enough that no cluster
# gets there.
CERTIFICATE_DURATION = "43800h"  # five years

VALKEY_CONF = f"""\
port {VALKEY_PLAINTEXT_PORT}
tls-port {VALKEY_TLS_PORT}
tls-cert-file {TLS_DIR}/tls.crt
tls-key-file {TLS_DIR}/tls.key
tls-ca-cert-file {TLS_DIR}/ca.crt
tls-auth-clients no
requirepass {VALKEY_PASSWORD}
"""


def create_cache(
    _k8s: Callable[..., ResourceOptions],
    local_infra_ns: k8s.core.v1.Namespace,
    local_ca: LocalCA,
    local_ca_issuer: k8s.apiextensions.CustomResource,
) -> k8s.apps.v1.StatefulSet:
    """Deploy a single-node Valkey StatefulSet that takes TLS and a password.

    Returns the StatefulSet resource; callers that need the cache as a
    dependency should depend on this resource.
    """
    config = k8s.core.v1.Secret(
        "valkey-config",
        metadata={"name": "valkey-config", "namespace": VALKEY_NAMESPACE},
        string_data=Output.secret({CONFIG_FILENAME: VALKEY_CONF}),
        opts=_k8s(parent=local_infra_ns),
    )

    # Named after the root that signs it. cert-manager doesn't reissue when its
    # CA changes, and Valkey doesn't reread a certificate, so a replaced root
    # has to change the Certificate and roll the pod. A new name does both.
    tls_secret_name = f"valkey-tls-{thumbprint(local_ca.cert_pem.encode())[:8]}"
    certificate = k8s.apiextensions.CustomResource(
        "valkey-certificate",
        api_version="cert-manager.io/v1",
        kind="Certificate",
        metadata={"name": VALKEY_NAME, "namespace": VALKEY_NAMESPACE},
        spec={
            "secretName": tls_secret_name,
            "duration": CERTIFICATE_DURATION,
            "dnsNames": [VALKEY_HOST],
            "issuerRef": {"kind": "ClusterIssuer", "name": LOCAL_CA_ISSUER},
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[local_ca_issuer]),
    )

    valkey_sts = k8s.apps.v1.StatefulSet(
        "valkey",
        metadata={"name": VALKEY_NAME, "namespace": VALKEY_NAMESPACE},
        spec={
            "replicas": 1,
            "selector": {"matchLabels": {"app": "valkey"}},
            "serviceName": VALKEY_NAME,
            "template": {
                "metadata": {
                    "labels": {"app": "valkey"},
                    "annotations": {
                        "checksum/config": hashlib.sha256(
                            VALKEY_CONF.encode()
                        ).hexdigest()
                    },
                },
                "spec": {
                    "containers": [
                        {
                            "name": "valkey",
                            "image": f"valkey/valkey:{VALKEY_VERSION}",
                            "args": [
                                "valkey-server",
                                f"{CONFIG_DIR}/{CONFIG_FILENAME}",
                            ],
                            "ports": [
                                {"containerPort": VALKEY_TLS_PORT},
                                {"containerPort": VALKEY_PLAINTEXT_PORT},
                            ],
                            "resources": {
                                "limits": {"memory": "128Mi"},
                            },
                            "volumeMounts": [
                                {"name": "config", "mountPath": CONFIG_DIR},
                                {"name": "tls", "mountPath": TLS_DIR},
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "config",
                            "secret": {"secretName": config.metadata.name},
                        },
                        {"name": "tls", "secret": {"secretName": tls_secret_name}},
                    ],
                },
            },
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[certificate]),
    )

    k8s.core.v1.Service(
        "valkey-svc",
        metadata={"name": VALKEY_NAME, "namespace": VALKEY_NAMESPACE},
        spec={
            "selector": {"app": "valkey"},
            "ports": [
                {
                    "name": "tls",
                    "port": VALKEY_TLS_PORT,
                    "targetPort": VALKEY_TLS_PORT,
                },
                {
                    "name": "plaintext",
                    "port": VALKEY_PLAINTEXT_PORT,
                    "targetPort": VALKEY_PLAINTEXT_PORT,
                },
            ],
            "clusterIP": "None",  # headless for StatefulSet
        },
        opts=_k8s(parent=valkey_sts),
    )

    return valkey_sts
