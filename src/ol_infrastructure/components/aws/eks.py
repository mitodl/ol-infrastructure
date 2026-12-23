import json
from typing import Any, ClassVar, Literal

import pulumi
import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
from pydantic import (
    BaseModel,
    ConfigDict,
    PositiveInt,
    field_validator,
    model_validator,
)

from ol_infrastructure.lib.aws.iam_helper import (
    eks_network_perimeter_policy_arn,
    eks_network_perimeter_policy_document,
    oidc_trust_policy_template,
)
from ol_infrastructure.lib.ol_types import AWSBase


class OLEKSGatewayRouteConfig(BaseModel):
    backend_service_name: str | None
    backend_service_namespace: str | None
    backend_service_port: int | None
    filters: list[dict[str, Any]] = []
    # The API server stores an omitted or null `matches` as this default, so
    # sending null made every deploy plan an update back to null.
    matches: list[dict[str, Any]] = [{"path": {"type": "PathPrefix", "value": "/"}}]
    listener_name: str
    hostnames: list[str]
    name: str
    port: int

    @field_validator("hostnames")
    @classmethod
    def de_dupe_hostnames(cls, hostnames: list[str]) -> list[str]:
        # Just to be safe
        return list(set(hostnames))


class OLEKSGatewayListenerConfig(BaseModel):
    name: str
    hostname: str
    port: int
    protocol: Literal["HTTPS", "HTTP"] = "HTTPS"
    tls_mode: Literal["Passthrough", "Terminate"] = "Terminate"
    certificate_secret_name: str | None
    certificate_secret_namespace: str | None = ""

    @model_validator(mode="after")
    def check_tls_config(self):
        if self.protocol == "HTTPS" and (
            not self.certificate_secret_name or not self.certificate_secret_namespace
        ):
            msg = (
                "If protocol is HTTPS then certificate_secret_name and "
                "certificate_secret_namespace must be supplied."
            )
            raise ValueError(msg)
        return self


class OLEKSGatewayConfig(BaseModel):
    annotations: dict[str, str] | None = None
    cert_issuer: str | None = None
    cert_issuer_class: Literal["cluster-issuer", "issuer", "external"] | None = (
        "cluster-issuer"
    )
    gateway_class_name: str = "traefik"
    gateway_name: str
    http_redirect: bool = True
    labels: dict[str, str] | None = None
    namespace: str
    listeners: list[OLEKSGatewayListenerConfig] = []
    routes: list[OLEKSGatewayRouteConfig] = []

    @model_validator(mode="after")
    def check_cert_issuer(self):
        if self.cert_issuer_class == "external" and self.cert_issuer:
            msg = "cert_issuer should be unspecified if cert_issuer_class is external"
            raise ValueError(msg)
        if (
            self.cert_issuer_class in ["cluster-issuer", "issuer"]
            and not self.cert_issuer
        ):
            msg = "cert_issuer must be set if using cert_issuer_class:"
            " cluster-issuer or issuer"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def check_listener_route_name(self):
        listener_names = [listener_config.name for listener_config in self.listeners]
        for route_config in self.routes:
            if route_config.listener_name not in listener_names:
                msg = f"listener_name : {route_config.listener_name}"
                " in route : {route_config.name} is not defined"
                raise ValueError(msg)
        return self

    @field_validator("gateway_class_name")
    @classmethod
    def check_gateway_class(cls, gateway_class_name: str) -> str:
        if gateway_class_name != "traefik":
            msg = "Only the 'traefik' gateway class is supported at this time."
            raise ValueError(msg)
        return gateway_class_name

    @field_validator("routes")
    @classmethod
    def check_routes(
        cls, routes: list[OLEKSGatewayRouteConfig]
    ) -> list[OLEKSGatewayRouteConfig]:
        if not routes:
            msg = "At least one route must be supplied."
            raise ValueError(msg)
        return routes

    @field_validator("listeners")
    @classmethod
    def check_listeners(
        cls, listeners: list[OLEKSGatewayListenerConfig]
    ) -> list[OLEKSGatewayListenerConfig]:
        if not listeners:
            msg = "At least one listener must be supplied."
            raise ValueError(msg)
        return listeners


class OLEKSGateway(pulumi.ComponentResource):
    gateway: kubernetes.apiextensions.CustomResource = None
    routes: ClassVar[list[kubernetes.apiextensions.CustomResource]] = []

    def __init__(
        self,
        name: str,
        gateway_config: OLEKSGatewayConfig,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            "ol:infrastructure:aws:eks:OLEKSGateway",
            name,
            None,
            opts,
        )

        if gateway_config.cert_issuer and gateway_config.cert_issuer_class in [
            "issuer",
            "cluster-issuer",
        ]:
            if gateway_config.annotations is None:
                gateway_config.annotations = {}
            gateway_config.annotations[
                f"cert-manager.io/{gateway_config.cert_issuer_class}"
            ] = gateway_config.cert_issuer

        # Create a generic HTTP route that always redirects to HTTPS
        if gateway_config.http_redirect:
            hostname_set = set()
            for route_config in gateway_config.routes:
                for hostname in route_config.hostnames:
                    hostname_set.add(hostname)

            kubernetes.apiextensions.CustomResource(
                f"{gateway_config.gateway_name}-http-redirect-httproute-resource",
                api_version="gateway.networking.k8s.io/v1",
                kind="HTTPRoute",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=f"{gateway_config.gateway_name}-http-redirect",
                    labels=gateway_config.labels,
                    annotations=gateway_config.annotations,
                    namespace=gateway_config.namespace,
                ),
                spec={
                    "parentRefs": [
                        {
                            "name": gateway_config.gateway_name,
                            "sectionName": "http",
                            "kind": "Gateway",
                            "group": "gateway.networking.k8s.io",
                            "port": 8000,
                        },
                    ],
                    "hostnames": sorted([*hostname_set]),  # sorted to avoid stack churn
                    "rules": [
                        {
                            "filters": [
                                {
                                    "type": "RequestRedirect",
                                    "requestRedirect": {
                                        "scheme": "https",
                                    },
                                },
                            ],
                        },
                    ],
                },
                opts=pulumi.ResourceOptions(parent=self).merge(opts),
            )

        for route_config in gateway_config.routes:
            # Build the rule configuration
            rule = {
                "filters": route_config.filters,
                "matches": route_config.matches,
            }

            # Only add backendRefs if backend service is specified
            # (RequestRedirect filters don't need a backend)
            if route_config.backend_service_name is not None:
                rule["backendRefs"] = [
                    {
                        "name": route_config.backend_service_name,
                        "namespace": route_config.backend_service_namespace,
                        "kind": "Service",
                        "port": route_config.backend_service_port,
                    }
                ]

            https_route_spec = {
                "parentRefs": [
                    {
                        "name": gateway_config.gateway_name,
                        "sectionName": route_config.listener_name,
                        "kind": "Gateway",
                        "group": "gateway.networking.k8s.io",
                        "port": route_config.port,
                    },
                ],
                "hostnames": route_config.hostnames,
                "rules": [rule],
            }

            route_resource = kubernetes.apiextensions.CustomResource(
                f"{gateway_config.gateway_name}-{route_config.name}-httproute-resource",
                api_version="gateway.networking.k8s.io/v1",
                kind="HTTPRoute",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=route_config.name,
                    labels=gateway_config.labels,
                    annotations=gateway_config.annotations,
                    namespace=gateway_config.namespace,
                ),
                spec=https_route_spec,
                opts=pulumi.ResourceOptions(parent=self).merge(opts),
            )
            self.routes.append(route_resource)

        listeners = []
        for listener_config in gateway_config.listeners:
            listener = {
                "name": listener_config.name,
                "allowedRoutes": {
                    "namespaces": {
                        "from": "Same",
                    }
                },
                "hostname": listener_config.hostname,
                "port": listener_config.port,
                "protocol": listener_config.protocol,
            }
            if listener_config.protocol == "HTTPS":
                listener["tls"] = {
                    "mode": listener_config.tls_mode,
                    "certificateRefs": [
                        {
                            "group": "",
                            "kind": "Secret",
                            "name": listener_config.certificate_secret_name,
                            "namespace": listener_config.certificate_secret_namespace,
                        },
                    ],
                }
            listeners.append(listener)

        self.gateway = kubernetes.apiextensions.CustomResource(
            f"{gateway_config.gateway_name}-{gateway_config.gateway_class_name}-gateway-resource",
            api_version="gateway.networking.k8s.io/v1",
            kind="Gateway",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=gateway_config.gateway_name,
                labels=gateway_config.labels,
                annotations=gateway_config.annotations,
                namespace=gateway_config.namespace,
            ),
            spec={
                "gatewayClassName": gateway_config.gateway_class_name,
                "listeners": listeners,
            },
            opts=pulumi.ResourceOptions(parent=self).merge(opts),
        )


def cluster_network_perimeter_policy_arn(
    cluster_stack: pulumi.StackReference,
) -> pulumi.Output[str]:
    """Return the perimeter policy exported by an EKS cluster stack.

    For a trust role whose ``cluster_name`` is not the real cluster name (it is
    also the role name prefix, e.g. ``data-Production`` or a role in one cluster
    named after another), so the policy ARN can't be derived from it.

    :param cluster_stack: The EKS stack of the cluster the role trusts.
    :returns: The policy ARN.
    :rtype: pulumi.Output[str]
    """
    return cluster_stack.require_output("network_perimeter")["policy_arn"]


def cluster_network_perimeter_policy_document(
    cluster_stack: pulumi.StackReference,
    presigned_s3_object_arns: list[str],
) -> pulumi.Output[str]:
    """Return a perimeter policy document for a role that presigns S3 URLs.

    The cluster's shared perimeter policy denies every call from outside the
    VPC, which breaks presigned URLs that browsers use. A role that hands them
    out gets its own policy from this document instead, which leaves only those
    objects readable from outside.

    :param cluster_stack: The EKS stack of the cluster the role trusts.
    :param presigned_s3_object_arns: Objects the role presigns URLs for.
    :returns: The policy document as JSON.
    :rtype: pulumi.Output[str]
    """
    perimeter = cluster_stack.require_output("network_perimeter")
    return pulumi.Output.all(perimeter["source_ips"], perimeter["vpc_id"]).apply(
        lambda args: json.dumps(
            eks_network_perimeter_policy_document(
                source_ips=args[0],
                vpc_id=args[1],
                presigned_s3_object_arns=presigned_s3_object_arns,
            )
        )
    )


class OLEKSTrustRoleConfig(AWSBase):
    account_id: str | PositiveInt
    cluster_name: str | pulumi.Output[str]
    cluster_identities: pulumi.Output
    description: str
    policy_operator: Literal["StringEquals", "StringLike"]
    role_name: str
    service_account_identifier: str | list[str] | None = None
    service_account_name: str | list[str] | None = None
    service_account_namespace: str | None = None
    # Maximum duration (seconds) for STS sessions issued via AssumeRoleWithWebIdentity.
    # AWS default is 3600 (1 hour); maximum is 43200 (12 hours).
    # Long-running pipeline workloads (e.g. large S3 bulk-loads) may need more than
    # 1 hour.  Set this to 43200 for Dagster or similar batch-processing deployments.
    max_session_duration: int = 3600
    # Set by the cluster's own EKS stack, which creates the perimeter policy in
    # the same update, and by roles whose cluster_name is not the real cluster
    # name (see cluster_network_perimeter_policy_arn). Otherwise the policy is
    # looked up by the ARN derived from cluster_name.
    network_perimeter_policy_arn: pulumi.Output[str] | None = None
    # For a role that presigns S3 download URLs: its own perimeter policy, from
    # cluster_network_perimeter_policy_document, in place of the shared one.
    network_perimeter_policy_document: pulumi.Output[str] | None = None
    model_config = ConfigDict(arbitrary_types_allowed=True)

    @model_validator(mode="after")
    def check_network_perimeter_args(self):
        if self.network_perimeter_policy_arn and self.network_perimeter_policy_document:
            msg = (
                "Specify network_perimeter_policy_arn OR "
                "network_perimeter_policy_document, not both."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def check_service_account_args(self):
        if self.service_account_identifier and (
            self.service_account_name or self.service_account_namespace
        ):
            msg = "Only service_account_identifier OR (service_account_name "
            "AND service_account_namespace) should be specified."
            raise ValueError(msg)
        if not self.service_account_identifier and (
            not self.service_account_name or not self.service_account_namespace
        ):
            msg = "Both service_account_name and service_account_namespace "
            "should be specified."
            raise ValueError(msg)
        # Validate service_account_identifier format(s)
        identifiers = (
            [self.service_account_identifier]
            if isinstance(self.service_account_identifier, str)
            else self.service_account_identifier or []
        )
        for identifier in identifiers:
            if not identifier.startswith("system:serviceaccount:"):
                msg = "If specifying service_account_identifier "
                "it should start with 'system:serviceaccount'"
                raise ValueError(msg)
        return self


class OLEKSTrustRole(pulumi.ComponentResource):
    """Component resource to create an IAM Trust Role that can be associated with a K8S
    service account
    """

    role: aws.iam.Role = None

    def __init__(
        self,
        name: str,
        role_config: OLEKSTrustRoleConfig,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            "ol:infrastructure:aws:eks:OLEKSTrustRole",
            name,
            None,
            opts,
        )

        # Build service account identifier(s)
        if role_config.service_account_identifier:
            service_account_identifiers = role_config.service_account_identifier
        else:
            # Convert service account name(s) to identifier(s)
            # Note: validation ensures service_account_name is not None here
            sa_name = role_config.service_account_name
            if sa_name is None:
                msg = (
                    "service_account_name must be provided when "
                    "service_account_identifier is not"
                )
                raise ValueError(msg)
            service_account_names: list[str] = (
                [sa_name] if isinstance(sa_name, str) else sa_name
            )
            service_account_identifiers = [
                f"system:serviceaccount:{role_config.service_account_namespace}:{sa_name}"
                for sa_name in service_account_names
            ]

        def create_role(
            cluster_name: str,
        ) -> tuple[aws.iam.Role, aws.iam.RolePolicyAttachment]:
            role = aws.iam.Role(
                f"{cluster_name}-{role_config.role_name}-trust-role",
                name=f"{cluster_name}-{role_config.role_name}-trust-role"[:63],
                path=f"/ol-infrastructure/eks/{cluster_name}/",
                assume_role_policy=role_config.cluster_identities.apply(
                    lambda ids: oidc_trust_policy_template(
                        oidc_identifier=ids[0]["oidcs"][0]["issuer"],
                        account_id=str(role_config.account_id),
                        k8s_service_account_identifier=service_account_identifiers,
                        operator=role_config.policy_operator,
                    )
                ),
                description=role_config.description,
                max_session_duration=role_config.max_session_duration,
                tags=role_config.tags,
                opts=pulumi.ResourceOptions(parent=self).merge(opts),
            )
            # The cluster's EKS stack creates the perimeter policies. Looking the
            # policy up fails the preview of a stack whose cluster stack has not
            # created them yet, instead of failing partway through an update.
            if role_config.network_perimeter_policy_document:
                perimeter_policy_arn = aws.iam.Policy(
                    f"{cluster_name}-{role_config.role_name}-trust-role-network-perimeter-policy",
                    name=f"{cluster_name}-{role_config.role_name}-network-perimeter"[
                        :128
                    ],
                    path=f"/ol-infrastructure/eks/{cluster_name}/",
                    description=(
                        f"Deny calls by the {role_config.role_name} role from "
                        "outside the cluster's VPC, except reads of objects it "
                        "presigns URLs for."
                    ),
                    policy=role_config.network_perimeter_policy_document,
                    tags=role_config.tags,
                    opts=pulumi.ResourceOptions(parent=role),
                ).arn
            else:
                perimeter_policy_arn = (
                    role_config.network_perimeter_policy_arn
                    or aws.iam.get_policy_output(
                        arn=eks_network_perimeter_policy_arn(
                            str(role_config.account_id), cluster_name
                        )
                    ).arn
                )
            perimeter_attachment = aws.iam.RolePolicyAttachment(
                f"{cluster_name}-{role_config.role_name}-trust-role-network-perimeter",
                policy_arn=perimeter_policy_arn,
                role=role.name,
                opts=pulumi.ResourceOptions(parent=role),
            )
            return role, perimeter_attachment

        role_and_perimeter = pulumi.Output.from_input(role_config.cluster_name).apply(
            create_role
        )
        self.role = role_and_perimeter.apply(lambda created: created[0])
        self.network_perimeter_attachment = role_and_perimeter.apply(
            lambda created: created[1]
        )
