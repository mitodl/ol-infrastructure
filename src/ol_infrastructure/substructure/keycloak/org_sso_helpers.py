from enum import StrEnum
from typing import Annotated, Any, Literal

import pulumi
import pulumi_keycloak as keycloak
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from ol_infrastructure.substructure.keycloak.oidc_helpers import (
    load_oidc_discovery,
    oidc_identity_provider_args_from_discovery,
)
from ol_infrastructure.substructure.keycloak.saml_helpers import (
    SAML_FRIENDLY_NAMES,
    extract_saml_metadata,
    generate_pulumi_args_dict,
    get_saml_attribute_mappers,
    load_saml_metadata,
)

# idp_alias accepts any case ([A-Za-z0-9_-]) but must not contain spaces or
# special characters that would break Keycloak API paths or Pulumi resource names.
# The original-case value is preserved so that existing Pulumi resource names remain
# stable; callers are responsible for ensuring aliases are unique independent of case
# (Keycloak treats aliases case-insensitively).
_IdpAlias = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$", min_length=1)]


class NameIdFormat(StrEnum):
    unspecified = "Unspecified"
    email = "Email"
    persistent = "Persistent"
    transient = "Transient"


class AttributeFormat(StrEnum):
    basic = "ATTRIBUTE_FORMAT_BASIC"
    uri = "ATTRIBUTE_FORMAT_URI"


class OrgConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    org_domains: list[str]
    org_name: str
    org_alias: str
    learn_domain: str
    attribute_format: AttributeFormat = AttributeFormat.basic
    realm_id: str | pulumi.Output[str]
    resource_options: pulumi.ResourceOptions


class SamlIdpConfig(BaseModel):
    """Configuration for a SAML identity provider, decoupled from org creation."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    idp_alias: (
        _IdpAlias  # Keycloak alias for the IdP; also used for Pulumi resource names
    )
    idp_display_name: str  # Human-readable display name shown on the login page
    keycloak_url: str
    first_login_flow: keycloak.authentication.Flow
    realm_id: str | pulumi.Output[str]
    resource_options: pulumi.ResourceOptions
    # The URL is set as the IdP's metadataDescriptorUrl in Keycloak and fetched
    # on every run. Give the XML too (a saved copy of what the URL serves) so
    # the stack stays deployable while the partner's endpoint is down.
    org_saml_metadata_url: str | None = None
    org_saml_metadata_xml: str | None = None
    name_id_format: NameIdFormat = NameIdFormat.unspecified
    principal_type: Literal["SUBJECT", "ATTRIBUTE", "FRIENDLY_ATTRIBUTE"] = "SUBJECT"
    principal_attribute: str | None = None
    mapper_attribute_format: AttributeFormat = AttributeFormat.uri
    attribute_map: dict[str, str] | None = None
    attribute_name_map: dict[str, str] | None = (
        None  # Map using attribute_name instead of attribute_friendly_name
    )
    mapper_extra_config: dict[str, dict[str, str]] | None = (
        None  # Per-attribute extra config overrides
    )
    # Override metadata-extracted values
    single_sign_on_service_url: str | None = None  # Override SSO URL from metadata
    single_logout_service_url: str | None = None  # Override SLO URL from metadata
    signing_certificate: str | None = None  # Override signing certificate from metadata
    want_assertions_encrypted: bool = False
    want_assertions_signed: bool | None = None  # Optional, no default
    # Sign AuthnRequests; also publishes the realm signing cert in SP metadata
    want_authn_requests_signed: bool | None = None
    post_binding_authn_request: bool = (
        True  # Use POST binding for auth requests by default
    )
    login_hint: bool = True  # Optional, no default
    authn_context_comparison_type: str | None = (
        None  # Optional, comparison type for authn context
    )
    realm_name: str = "olapps"  # Used to construct the SP entity_id
    # Org email domain routed to this IdP, or "ANY" for all of the org's
    # domains. Set a specific domain when the org has more than one IdP.
    org_domain: str = "ANY"

    @model_validator(mode="after")
    def ensure_principal_types(self):
        if self.principal_type == "ATTRIBUTE" and self.principal_attribute is None:
            msg = (
                "If using an attribute as the principal type you must set the "
                "principal attribute."
            )
            raise ValueError(msg)
        if not self.org_saml_metadata_url and not self.org_saml_metadata_xml:
            msg = (
                "Either org_saml_metadata_url or org_saml_metadata_xml must be provided"
            )
            raise ValueError(msg)
        return self


# MITx Online's staff dashboard edits an olapps organization's name and
# description in Keycloak. The provider replaces an organization whose name
# changes, and a replace deletes it with all of its members, so the next `up`
# after a rename recreated the org under an ID MITx Online doesn't know
# (https://github.com/mitodl/hq/issues/14912). Pulumi sets both on create and
# leaves them to the dashboard after that.
DASHBOARD_OWNED_ORG_FIELDS = ["name", "description"]


def dashboard_owned_org_options(
    opts: pulumi.ResourceOptions,
) -> pulumi.ResourceOptions:
    """Return opts for an olapps organization whose name the dashboard owns.

    :param opts: The resource options the organization would otherwise use.
    :returns: Those options, ignoring changes to the dashboard-owned fields.
    :rtype: pulumi.ResourceOptions
    """
    return pulumi.ResourceOptions.merge(
        opts, pulumi.ResourceOptions(ignore_changes=DASHBOARD_OWNED_ORG_FIELDS)
    )


def create_org_for_learn(org_config: OrgConfig) -> keycloak.Organization:
    return keycloak.Organization(
        f"ol-apps-{org_config.org_alias}-organization",
        domains=[
            keycloak.organization.OrganizationDomainArgs(name=org_domain, verified=True)
            for org_domain in org_config.org_domains
        ],
        enabled=True,
        description=org_config.org_name,
        name=org_config.org_name,
        alias=org_config.org_alias.lower(),
        redirect_url=f"https://{org_config.learn_domain}/dashboard/organization/{org_config.org_alias.lower()}",
        realm=org_config.realm_id,
        attributes={"slug": org_config.org_alias},
        opts=dashboard_owned_org_options(org_config.resource_options),
    )


def _org_routing_args(
    keycloak_org: keycloak.Organization, org_domain: str
) -> dict[str, Any]:
    """Build the IdP arguments that link it to an org and route logins to it.

    Keycloak 26.8 stores the email-domain redirect on the org's domains, each
    of which routes to one IdP. Against 26.8 the provider rejects the redirect
    on an IdP whose org has no domains, and rejects a second IdP claiming a
    domain that already routes elsewhere. So the redirect is on only when the
    org has domains, and an org with more than one IdP has to give each a
    distinct ``org_domain``.

    ``org_domain`` is also the only email domain Keycloak accepts from users
    who arrive through that IdP, so an IdP pinned to one domain turns away a
    first login whose email is in another of the org's domains.

    :param keycloak_org: The organization the IdP is linked to.
    :param org_domain: One of the org's domains, or "ANY" for all of them.
    :returns: Keyword arguments for a SAML or OIDC ``IdentityProvider``.
    :rtype: dict[str, Any]
    """
    return {
        "org_domain": org_domain,
        "org_redirect_mode_email_matches": keycloak_org.domains.apply(bool),
        "organization_id": keycloak_org.id,
    }


def onboard_saml_org(  # noqa: C901
    saml_config: SamlIdpConfig,
    org: OrgConfig | keycloak.Organization,
) -> None:
    """Create a SAML IdP and link it to an org.

    Pass an OrgConfig to create the org, or an existing keycloak.Organization
    to attach a second IdP to an org that was already created.
    """
    keycloak_org = (
        org if isinstance(org, keycloak.Organization) else create_org_for_learn(org)
    )
    resource_alias = (
        saml_config.idp_alias
    )  # Original case; used for Pulumi resource names
    keycloak_alias = (
        saml_config.idp_alias.lower()
    )  # Lowercase; used for Keycloak API alias field

    metadata = load_saml_metadata(
        saml_config.org_saml_metadata_url, saml_config.org_saml_metadata_xml
    )
    saml_metadata = extract_saml_metadata(metadata)
    saml_args = generate_pulumi_args_dict(saml_metadata)

    # Apply overrides if provided
    if saml_config.single_sign_on_service_url is not None:
        saml_args["single_sign_on_service_url"] = saml_config.single_sign_on_service_url
    if saml_config.single_logout_service_url is not None:
        saml_args["single_logout_service_url"] = saml_config.single_logout_service_url
    if saml_config.signing_certificate is not None:
        saml_args["signing_certificate"] = saml_config.signing_certificate

    mappers = get_saml_attribute_mappers(
        metadata,
        keycloak_alias,
        saml_config.attribute_map,
        saml_config.attribute_name_map,
        saml_config.mapper_extra_config,
    )

    # Build extra_config based on whether URL or XML is provided
    extra_config = {}
    if saml_config.org_saml_metadata_url:
        extra_config = {
            "metadataDescriptorUrl": saml_config.org_saml_metadata_url,
            "useMetadataDescriptorUrl": True,
        }

    # Build kwargs conditionally to avoid passing None values
    idp_kwargs = {
        "alias": keycloak_alias,
        "display_name": saml_config.idp_display_name,
        "entity_id": f"{saml_config.keycloak_url}/realms/{saml_config.realm_name}",
        "first_broker_login_flow_alias": saml_config.first_login_flow.alias,
        "hide_on_login_page": True,
        "name_id_policy_format": saml_config.name_id_format,
        **_org_routing_args(keycloak_org, saml_config.org_domain),
        "post_binding_authn_request": saml_config.post_binding_authn_request,
        "post_binding_response": True,
        "principal_type": saml_config.principal_type,
        "principal_attribute": saml_config.principal_attribute,
        "realm": saml_config.realm_id,
        "login_hint": saml_config.login_hint,
        "sync_mode": "FORCE",
        "trust_email": True,
        "validate_signature": True,
        "want_assertions_encrypted": saml_config.want_assertions_encrypted,
        "opts": saml_config.resource_options,
        "extra_config": extra_config,
        **saml_args,
    }

    # Only add want_assertions_signed if explicitly set
    if saml_config.want_assertions_signed is not None:
        idp_kwargs["want_assertions_signed"] = saml_config.want_assertions_signed
    if saml_config.want_authn_requests_signed is not None:
        idp_kwargs["want_authn_requests_signed"] = (
            saml_config.want_authn_requests_signed
        )

    if saml_config.login_hint is not None:
        idp_kwargs["login_hint"] = saml_config.login_hint

    if saml_config.authn_context_comparison_type is not None:
        idp_kwargs["authn_context_comparison_type"] = (
            saml_config.authn_context_comparison_type
        )

    org_idp = keycloak.saml.IdentityProvider(
        f"ol-apps-{resource_alias}-saml-idp",
        **idp_kwargs,
    )
    for attr, args in mappers.items():
        keycloak.AttributeImporterIdentityProviderMapper(
            f"map-{resource_alias}-saml-{attr}-attribute",
            realm=saml_config.realm_id,
            identity_provider_alias=org_idp.alias,
            **args,
            opts=saml_config.resource_options,
        )
    if not mappers:
        for attr, friendly_names in SAML_FRIENDLY_NAMES.items():
            for friendly_name in friendly_names:
                keycloak.AttributeImporterIdentityProviderMapper(
                    f"map-{resource_alias}-saml-{friendly_name}-attribute",
                    realm=saml_config.realm_id,
                    attribute_friendly_name=friendly_name,
                    identity_provider_alias=org_idp.alias,
                    user_attribute=attr,
                    extra_config={
                        "syncMode": "INHERIT",
                        "attribute.name.format": saml_config.mapper_attribute_format,
                    },
                    opts=saml_config.resource_options,
                )


def onboard_saml_idp(saml_config: SamlIdpConfig) -> None:  # noqa: C901
    """Create a SAML IdP without org linkage.

    Use this for realm-level IdPs that are not tied to a Keycloak organization,
    e.g. a primary IdP in a realm that does not have organizations enabled.
    """
    resource_alias = saml_config.idp_alias
    keycloak_alias = saml_config.idp_alias.lower()

    metadata = load_saml_metadata(
        saml_config.org_saml_metadata_url, saml_config.org_saml_metadata_xml
    )
    saml_metadata = extract_saml_metadata(metadata)
    saml_args = generate_pulumi_args_dict(saml_metadata)

    if saml_config.single_sign_on_service_url is not None:
        saml_args["single_sign_on_service_url"] = saml_config.single_sign_on_service_url
    if saml_config.single_logout_service_url is not None:
        saml_args["single_logout_service_url"] = saml_config.single_logout_service_url
    if saml_config.signing_certificate is not None:
        saml_args["signing_certificate"] = saml_config.signing_certificate

    mappers = get_saml_attribute_mappers(
        metadata,
        keycloak_alias,
        saml_config.attribute_map,
        saml_config.attribute_name_map,
        saml_config.mapper_extra_config,
    )

    extra_config = {}
    if saml_config.org_saml_metadata_url:
        extra_config = {
            "metadataDescriptorUrl": saml_config.org_saml_metadata_url,
            "useMetadataDescriptorUrl": True,
        }

    idp_kwargs = {
        "alias": keycloak_alias,
        "display_name": saml_config.idp_display_name,
        "entity_id": f"{saml_config.keycloak_url}/realms/{saml_config.realm_name}",
        "first_broker_login_flow_alias": saml_config.first_login_flow.alias,
        "name_id_policy_format": saml_config.name_id_format,
        "post_binding_authn_request": saml_config.post_binding_authn_request,
        "post_binding_response": True,
        "principal_type": saml_config.principal_type,
        "principal_attribute": saml_config.principal_attribute,
        "realm": saml_config.realm_id,
        "login_hint": saml_config.login_hint,
        "sync_mode": "FORCE",
        "trust_email": True,
        "validate_signature": True,
        "want_assertions_encrypted": saml_config.want_assertions_encrypted,
        "opts": saml_config.resource_options,
        "extra_config": extra_config,
        **saml_args,
    }

    if saml_config.want_assertions_signed is not None:
        idp_kwargs["want_assertions_signed"] = saml_config.want_assertions_signed
    if saml_config.want_authn_requests_signed is not None:
        idp_kwargs["want_authn_requests_signed"] = (
            saml_config.want_authn_requests_signed
        )
    if saml_config.authn_context_comparison_type is not None:
        idp_kwargs["authn_context_comparison_type"] = (
            saml_config.authn_context_comparison_type
        )

    org_idp = keycloak.saml.IdentityProvider(
        f"{resource_alias}-saml-idp",
        **idp_kwargs,
    )
    for attr, args in mappers.items():
        keycloak.AttributeImporterIdentityProviderMapper(
            f"map-{resource_alias}-saml-{attr}-attribute",
            realm=saml_config.realm_id,
            identity_provider_alias=org_idp.alias,
            **args,
            opts=saml_config.resource_options,
        )
    if not mappers:
        for attr, friendly_names in SAML_FRIENDLY_NAMES.items():
            for friendly_name in friendly_names:
                keycloak.AttributeImporterIdentityProviderMapper(
                    f"map-{resource_alias}-saml-{friendly_name}-attribute",
                    realm=saml_config.realm_id,
                    attribute_friendly_name=friendly_name,
                    identity_provider_alias=org_idp.alias,
                    user_attribute=attr,
                    extra_config={
                        "syncMode": "INHERIT",
                        "attribute.name.format": saml_config.mapper_attribute_format,
                    },
                    opts=saml_config.resource_options,
                )


class OIDCIdpConfig(BaseModel):
    """Configuration for an OIDC identity provider, decoupled from org creation."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    idp_alias: (
        _IdpAlias  # Keycloak alias for the IdP; also used for Pulumi resource names
    )
    idp_display_name: str  # Human-readable display name shown on the login page
    org_oidc_metadata_url: str
    # A saved copy of the discovery document, used when the URL doesn't answer.
    org_oidc_discovery_json: str | None = None
    first_login_flow: keycloak.authentication.Flow
    realm_id: str | pulumi.Output[str]
    resource_options: pulumi.ResourceOptions
    client_id: str
    client_secret: str | None = None
    extra_config: dict[str, str] | None = None  # Merged in, takes precedence
    # Org email domain routed to this IdP, or "ANY" for all of the org's
    # domains. Set a specific domain when the org has more than one IdP.
    org_domain: str = "ANY"


def onboard_oidc_org(
    oidc_config: OIDCIdpConfig,
    org: OrgConfig | keycloak.Organization,
) -> keycloak.oidc.IdentityProvider:
    """Create an OIDC IdP and link it to an org.

    Pass an OrgConfig to create the org, or an existing keycloak.Organization
    to attach a second IdP to an org that was already created.

    Returns the created IdentityProvider so callers can attach
    identity_provider_alias-scoped resources, e.g.
    AttributeImporterIdentityProviderMapper, with a real Pulumi dependency
    edge instead of a bare alias string.

    :raises OidcDiscoveryError: the discovery document is
        inaccessible/unparseable and there is no saved copy, the provider is
        missing required scopes (openid, email, profile), or it doesn't
        support the selected client-auth method (client_secret_basic when
        oidc_config.client_secret is set, private_key_jwt otherwise) -- this
        fails the deploy rather than silently dropping the IdP resource.
    """
    keycloak_org = (
        org if isinstance(org, keycloak.Organization) else create_org_for_learn(org)
    )
    resource_alias = (
        oidc_config.idp_alias
    )  # Original case; used for Pulumi resource names
    keycloak_alias = (
        oidc_config.idp_alias.lower()
    )  # Lowercase; used for Keycloak API alias field

    oidc_idp_arg_map = oidc_identity_provider_args_from_discovery(
        load_oidc_discovery(
            oidc_config.org_oidc_metadata_url, oidc_config.org_oidc_discovery_json
        ),
        oidc_config.org_oidc_metadata_url,
        client_secret=oidc_config.client_secret,
    )
    # Caller-supplied extra_config is merged first (lowest precedence) so it
    # can add new keys (e.g. Board Infinity's PKCE settings) but can never
    # override the helper-owned/validated ones that follow -- in particular
    # clientAuthMethod, which oidc_identity_provider_args_from_discovery
    # already validated against the discovery doc. Letting a caller clobber
    # that would silently produce an IdP that can't exchange codes.
    oidc_idp_arg_map["extra_config"] = (
        (oidc_config.extra_config or {})
        | {"jwtX509HeadersEnabled": "true"}
        | oidc_idp_arg_map.get("extra_config", {})
    )
    oidc_idp_arg_map["login_hint"] = True  # Preserve existing login_hint configuration
    return keycloak.oidc.IdentityProvider(
        f"ol-apps-{resource_alias}-oidc-idp",
        alias=keycloak_alias,
        client_id=oidc_config.client_id,
        first_broker_login_flow_alias=oidc_config.first_login_flow.alias,
        realm=oidc_config.realm_id,
        display_name=oidc_config.idp_display_name,
        enabled=True,
        sync_mode="FORCE",
        hide_on_login_page=True,
        validate_signature=True,
        trust_email=True,
        opts=oidc_config.resource_options,
        **_org_routing_args(keycloak_org, oidc_config.org_domain),
        **oidc_idp_arg_map,
    )
