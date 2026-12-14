"""Protocol mappers shared by the deployed realms and the local-dev realm."""

import pulumi
import pulumi_keycloak as keycloak


def create_identity_provider_claim_mapper(
    realm_id: pulumi.Input[str],
    client_scope_id: pulumi.Input[str],
    opts: pulumi.ResourceOptions | None = None,
) -> keycloak.openid.UserSessionNoteProtocolMapper:
    """Expose the IdP a session logged in through as the identity_provider claim.

    The claim means "this session logged in through an IdP", not "the account has
    a linked IdP". Keycloak sets the identity_provider user session note on every
    broker login, first or returning
    (IdentityBrokerService.finishBrokerAuthentication), and when a session links
    an IdP; it is never removed for the life of the session. A session that only
    ever used a password has no claim. Userinfo only: the gateways read it from
    X-Userinfo, and a copy in each token would grow the session cookie.

    :param realm_id: The realm the client scope belongs to.
    :param client_scope_id: The client scope that carries the claim.
    :param opts: Resource options, e.g. an explicit provider.
    :returns: The protocol mapper.
    :rtype: keycloak.openid.UserSessionNoteProtocolMapper
    """
    return keycloak.openid.UserSessionNoteProtocolMapper(
        "identity-provider-session-note-mapper",
        realm_id=realm_id,
        client_scope_id=client_scope_id,
        name="identity-provider-session-note-mapper",
        session_note="identity_provider",
        claim_name="identity_provider",
        claim_value_type="String",
        add_to_id_token=False,
        add_to_access_token=False,
        add_to_userinfo=True,
        opts=opts,
    )
