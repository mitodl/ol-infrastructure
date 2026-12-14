"""Reaching the lakehouse StarRocks FE from pods in the data cluster."""

import pulumi_kubernetes as kubernetes
from pulumi import Output, StackReference


def fe_host_alias(
    starrocks_stack: StackReference, resource_name: str
) -> tuple[Output[str], Output[str]]:
    """Return the FE certificate's name and the in-cluster FE Service's ClusterIP.

    The FE certificate names ``starrocks:domain``, not the in-cluster Service,
    and ol_notebook verifies TLS against ``STARROCKS_HOST``. So a pod dials the
    certificate's name, and a hostAliases entry points that name at the FE
    Service's ClusterIP. The ClusterIP is read when the calling stack is
    applied, so a re-created FE Service needs that stack applied again; until
    then connections fail rather than going elsewhere, since the old address is
    unassigned or another Service's, which can't present the FE certificate.
    A published marimo app keeps the address it was published with in its
    MarimoNotebook, so after that each app also has to be published again.

    CI's StarRocks has neither TLS nor the keycloak_jwt integration
    (ssl_enabled and oidc_enabled are false there), so a CI notebook can't log
    in; the client plugin refuses to send a token without TLS.

    :param starrocks_stack: Reference to the ``applications/starrocks`` stack.
    :param resource_name: Pulumi name for the looked-up FE Service.
    :returns: The certificate's host name and the Service's ClusterIP.
    :rtype: tuple[Output[str], Output[str]]
    """
    fe_service = kubernetes.core.v1.Service.get(
        resource_name,
        starrocks_stack.require_output("fe_mysql_internal_host").apply(
            lambda host: "/".join(reversed(host.split(".")[:2]))
        ),
    )
    return (
        starrocks_stack.require_output("fe_tls_server_name"),
        fe_service.spec.cluster_ip,
    )
