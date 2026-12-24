"""Keycloak realm definition for OL applications."""

import json
from collections.abc import Callable
from pathlib import Path

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import Config, InvokeOptions, Output, ResourceOptions

from bridge.lib.constants import LEARN_AI_OIDC_VAULT_PATH
from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
    MANAGED_CLIENT_ARGS,
    PKCE_REQUIRED_CLIENT_ARGS,
    create_client_policies,
)
from ol_infrastructure.substructure.keycloak.client_scopes import (
    create_identity_provider_claim_mapper,
)
from ol_infrastructure.substructure.keycloak.jupyterhub import (
    create_jupyterhub_client,
)
from ol_infrastructure.substructure.keycloak.learner_records import (
    create_learner_records_clients,
    parse_learner_records_clients,
)
from ol_infrastructure.substructure.keycloak.ol_memory import (
    create_ol_memory_resources,
)
from ol_infrastructure.substructure.keycloak.org_flows import (
    create_organization_browser_flows,
    create_organization_first_broker_login_flows,
    create_organization_scope,
)
from ol_infrastructure.substructure.keycloak.org_sso_helpers import (
    NameIdFormat,
    OIDCIdpConfig,
    OrgConfig,
    SamlIdpConfig,
    create_org_for_learn,
    dashboard_owned_org_options,
    onboard_oidc_org,
    onboard_saml_org,
)
from ol_infrastructure.substructure.keycloak.registration_flow import (
    create_recaptcha_registration_flow,
)

# Saved copies of partner IdPs' SAML metadata and OIDC discovery documents. An
# IdP with a URL is built from the live document; its copy is the fallback that
# keeps the stack deployable while that partner's endpoint is down. Refresh a
# copy when a run warns that it differs from the live document.
SAVED_IDP_METADATA_DIR = Path(__file__).parent.joinpath("files/olapps")

# Default scopes for the service-account clients that call the Admin API, before
# kc-admin-api is added. ClientDefaultScopes replaces the whole set, and Keycloak
# rejects a token request naming a scope the client lacks (invalid_scope), so
# these keep what the apps request (e.g. mitxonline's "openid profile email").
# service_account is left out: it is not a default scope in this realm.
SERVICE_ACCOUNT_DEFAULT_SCOPES = [
    "acr",
    "basic",
    "email",
    "profile",
    "roles",
    "web-origins",
]


def _saved_idp_metadata(filename: str) -> str:
    return SAVED_IDP_METADATA_DIR.joinpath(filename).read_text()


def create_olapps_realm(  # noqa: C901, PLR0912, PLR0913, PLR0915
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    env_name: str,
    stack_info,
    mailgun_email_password: str,
    mailgun_email_username: str,
    mailgun_email_host: str,
    mit_touchstone_cert: str,
    session_secret_for: Callable[[str], str],
    fetch_realm_public_key_partial,
):
    """Create the OL Apps realm and all of its resources."""
    resource_options = ResourceOptions(provider=keycloak_provider)
    keycloak_realm_config = Config("keycloak_realm")
    captcha_domain = "www.recaptcha.net"
    mitlearn_domain = keycloak_realm_config.require("learn_domain")
    # The shared memory service (applications/hindsight) runs in QA and
    # Production, not CI.
    # Off, the token exchange setting is left unmanaged rather than written as
    # false, so environments without the service see no change.
    ol_memory_enabled = (
        keycloak_realm_config.get_bool("olapps-ol-memory-enabled") or False
    )
    ol_apps_realm = keycloak.Realm(
        "olapps",
        # Labeled "Client Login Timeout" in the admin console's Tokens tab
        # (Keycloak renamed accessCodeLifespan in the UI, the underlying API
        # field is unchanged). This is the TTL for the intermediate OAuth
        # `code` between issuance and its machine-to-machine redemption for
        # a token at a token endpoint -- a server-to-server exchange with no
        # user interaction, normally completing in well under a second. Per
        # AbstractOAuth2IdentityProvider.generateToken(), Keycloak also
        # reuses this same value as the `exp` claim on the private_key_jwt
        # client assertions it sends to external OIDC IdPs when brokering
        # login. Raising it re-widens that assertion's validity window and
        # can cause some IdPs, which enforce a stricter freshness check on
        # that claim, to reject the assertion with `invalid_client: Client
        # assertion verification failed`.
        access_code_lifespan="5m",
        access_code_lifespan_user_action="15m",
        attributes={
            "business_unit": f"operations-{env_name}",
            # Verify-email links otherwise fall back to
            # access_code_lifespan_user_action (15m). Scoped to this token type
            # so password-reset and email-change links stay short.
            "actionTokenGeneratedByUserLifespan.verify-email": str(24 * 60 * 60),
            # Where the login theme sends someone who has finished a flow it
            # cannot return them from -- confirming an email change from their
            # inbox arrives with no client session, so Keycloak has no
            # application to offer. Read by the ol-keycloak SPI's
            # OLSettingsBean, which substitutes "#" when this is unset, and
            # rendered as the "Back to MIT Learn" link on info.ftl.
            "olCanonicalHomeUrl": f"https://{mitlearn_domain}/",
        },
        display_name="MIT Learn",
        display_name_html="<b>MIT Learn</b>",
        enabled=True,
        # Both are declared because the provider cannot clear a theme: it omits
        # an empty theme from the PUT and Keycloak keeps the stored value, so a
        # theme saved once from the admin console showed up as a removal on
        # every apply that never took effect. ol-keycloakify builds no admin
        # theme, so the admin console stays on the server default.
        account_theme="ol-learn",
        admin_theme="keycloak.v2",
        email_theme=keycloak_realm_config.get("olapps_email_theme") or "ol",
        login_theme="ol-learn",
        duplicate_emails_allowed=False,
        otp_policy=keycloak.RealmOtpPolicyArgs(
            algorithm="HmacSHA256",
            digits=6,
            initial_counter=2,
            look_ahead_window=1,
            period=30,
            type="totp",
        ),
        realm="olapps",
        registration_allowed=True,
        reset_password_allowed=True,
        login_with_email_allowed=True,
        registration_email_as_username=True,
        verify_email=True,
        password_policy=(  # noqa: S106 # pragma: allowlist secret
            "length(8) and notUsername and notEmail"
        ),
        security_defenses=keycloak.RealmSecurityDefensesArgs(
            brute_force_detection=keycloak.RealmSecurityDefensesBruteForceDetectionArgs(
                failure_reset_time_seconds=43200,
                max_failure_wait_seconds=3600,
                max_login_failures=10,
                max_temporary_lockouts=1,
                minimum_quick_login_wait_seconds=60,
                permanent_lockout=True,
                quick_login_check_milli_seconds=700,
                wait_increment_seconds=300,
            ),
            headers=keycloak.RealmSecurityDefensesHeadersArgs(
                content_security_policy=(
                    f"frame-src 'self' https://{captcha_domain}; frame-ancestors 'self'; object-src 'none';"  # noqa: E501
                ),
                content_security_policy_report_only="",
                strict_transport_security="max-age=31536000; includeSubDomains",
                x_content_type_options="nosniff",
                x_frame_options=f"https://{captcha_domain}",
                x_robots_tag="none",
                x_xss_protection="1; mode=block",
            ),
        ),
        smtp_server=keycloak.RealmSmtpServerArgs(
            auth=keycloak.RealmSmtpServerAuthArgs(
                password=mailgun_email_password,
                username=mailgun_email_username,
            ),
            from_=mailgun_email_username,
            from_display_name="MIT Learn",
            host=mailgun_email_host,
            port="465",
            ssl=True,
            starttls=False,
        ),
        ssl_required="external",
        offline_session_idle_timeout="168h",
        organizations_enabled=True,
        sso_session_idle_timeout="336h",
        sso_session_max_lifespan="336h",
        opts=resource_options,
    )

    keycloak.RealmEvents(
        "realmEvents",
        realm_id=ol_apps_realm.realm,
        events_enabled=True,
        admin_events_enabled=True,
        admin_events_details_enabled=True,
        events_listeners=["jboss-logging"],
        opts=resource_options,
    )

    keycloak.RequiredAction(
        "ol-apps-configure-totp",
        realm_id=ol_apps_realm.realm,
        alias="CONFIGURE_TOTP",
        default_action=False,
        enabled=True,
        opts=resource_options,
    )

    keycloak.RequiredAction(
        "ol-apps-verify-email",
        realm_id=ol_apps_realm.realm,
        alias="VERIFY_EMAIL",
        default_action=True,
        enabled=True,
        opts=resource_options,
    )

    keycloak.RequiredAction(
        "ol-apps-update-email",
        realm_id=ol_apps_realm.realm,
        alias="UPDATE_EMAIL",
        default_action=False,
        enabled=True,
        opts=resource_options,
    )

    keycloak.RequiredAction(
        "ol-apps-update-password",
        realm_id=ol_apps_realm.realm,
        alias="UPDATE_PASSWORD",
        default_action=False,
        enabled=True,
        opts=resource_options,
    )

    create_client_policies(ol_apps_realm.id, "olapps", resource_options)

    keycloak.RealmUserProfile(
        "olapps-user-profile",
        realm_id=ol_apps_realm.realm,
        attributes=[
            keycloak.RealmUserProfileAttributeArgs(
                name="fullName",
                display_name="${fullName}",
                validators=[
                    # SCIM sends fullName to mitxonline's User.name, which
                    # holds 255 characters; a longer name fails the update.
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"max": "255"},
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="person-name-prohibited-characters", config={}
                    ),
                ],
                required_for_roles=["user"],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="email",
                display_name="${email}",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="email",
                        config={},
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"max": "255"},
                    ),
                ],
                required_for_roles=["user"],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="username",
                display_name="${username}",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"min": "3", "max": "255"},
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="username-prohibited-characters", config={}
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="up-username-not-idn-homograph", config={}
                    ),
                ],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="firstName",
                display_name="${firstName}",
                group="legal-address",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"max": "255"},
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="person-name-prohibited-characters", config={}
                    ),
                ],
                required_for_roles=[],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="lastName",
                display_name="${lastName}",
                group="legal-address",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"max": "255"},
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="person-name-prohibited-characters", config={}
                    ),
                ],
                required_for_roles=[],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="emailOptIn",
                display_name="${emailOptIn}",
                # ol-learn-scim declares emailOptIn as an integer, and
                # scim-for-keycloak validates each PATCH locally before sending it.
                # One user holding "false" fails that validation, which aborts and
                # rolls back the whole retry run for the provider.
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="options",
                        config={
                            "options": json.dumps(["0", "1"], separators=(",", ":"))
                        },
                    ),
                ],
                required_for_roles=[],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin", "user"], edits=["admin", "user"]
                ),
            ),
            # customerId/customerName: the contract for B2B-partner "which
            # of the partner's own downstream customers does this user
            # belong to" attribution claims (what blarghmatey originally
            # asked about). Populated via IdP-broker attribute mappers, not
            # user input, so these are admin-only and never required --
            # most users have no value here at all. Accepted shape, and the
            # `length` validators below enforcing it:
            #   customerId:   non-empty string, <=255 chars. An opaque
            #                 identifier owned by the partner (may be a
            #                 UUID, a slug, a database key, etc.) -- no
            #                 character-set constraint, since we don't
            #                 control its format. Matches the 255-char
            #                 bound already used for email/username above.
            #   customerName: string, <=512 chars, human-readable (e.g.
            #                 "Springfield High School").
            # Per Apply7 (the current source of both claims): "customer"
            # means one of *their* downstream customers -- a school or
            # institution using Apply7's platform -- not Apply7 itself and
            # not an MIT Learn concept.
            #
            # This is the standard contract for this kind of claim: any
            # future OIDC/SAML partner sending an equivalent attribution
            # claim should populate these same two attributes in this same
            # shape, rather than each partner inventing its own. Only add a
            # new, separately-named attribute if a partner's claim doesn't
            # actually fit this shape (e.g. a structured/non-string value,
            # or a genuinely different concept than "which downstream
            # customer of the partner").
            keycloak.RealmUserProfileAttributeArgs(
                name="customerId",
                display_name="${customerId}",
                group="user-metadata",
                required_for_roles=[],
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"min": "1", "max": "255"},
                    ),
                ],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin"], edits=["admin"]
                ),
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="customerName",
                display_name="${customerName}",
                group="user-metadata",
                required_for_roles=[],
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length",
                        config={"max": "512"},
                    ),
                ],
                permissions=keycloak.RealmUserProfileAttributePermissionsArgs(
                    views=["admin"], edits=["admin"]
                ),
            ),
        ],
        groups=[
            keycloak.RealmUserProfileGroupArgs(
                name="user-metadata",
                display_header="User metadata",
                display_description="Attributes, which refer to user metadata",
            ),
            keycloak.RealmUserProfileGroupArgs(
                name="legal-address",
                display_header="Legal Address",
                display_description="User's legal address",
            ),
        ],
    )

    ol_apps_profile_client_scope = keycloak.openid.ClientScope(
        "ol-profile-client-scope",
        name="ol-profile",
        realm_id=ol_apps_realm.id,
    )

    keycloak.openid.UserAttributeProtocolMapper(
        "email-optin-mapper",
        realm_id=ol_apps_realm.id,
        client_scope_id=ol_apps_profile_client_scope.id,
        name="email-optin-mapper",
        user_attribute="emailOptIn",
        claim_name="email_optin",
    )
    keycloak.openid.UserAttributeProtocolMapper(
        "fullname-mapper",
        realm_id=ol_apps_realm.id,
        client_scope_id=ol_apps_profile_client_scope.id,
        name="fullname-mapper",
        user_attribute="fullName",
        claim_name="name",
    )
    create_identity_provider_claim_mapper(
        realm_id=ol_apps_realm.id,
        client_scope_id=ol_apps_profile_client_scope.id,
    )

    # Learn AI [START]
    olapps_learn_ai_client = keycloak.openid.Client(
        "olapps-learn-ai-client",
        name="ol-learn-ai-client",
        realm_id="olapps",
        client_id="ol-learn-ai-client",
        client_secret=keycloak_realm_config.get("olapps-learn-ai-client-secret"),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=False,
        standard_token_exchange_enabled=ol_memory_enabled or None,
        valid_redirect_uris=keycloak_realm_config.get_object(
            "olapps-learn-ai-redirect-uris"
        ),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-learn-ai-client-default-scopes",
        realm_id="olapps",
        client_id=olapps_learn_ai_client.id,
        default_scopes=[
            "acr",
            "email",
            "profile",
            "roles",
            "web-origins",
            "ol-profile",
            "organization",
        ],
    )
    olapps_learn_ai_client_roles = (
        keycloak_realm_config.get_object("olapps-learn-ai-client-roles") or []
    )
    for role in olapps_learn_ai_client_roles:
        keycloak.Role(
            f"olapps-learn-ai-client-{role}",
            name=role,
            realm_id="olapps",
            client_id=olapps_learn_ai_client.id,
            opts=resource_options,
        )
    learn_ai_vault_path = f"secret-operations/{LEARN_AI_OIDC_VAULT_PATH}"
    vault.generic.Secret(
        "olapps-learn-ai-client-vault-oidc-credentials",
        path=learn_ai_vault_path,
        data_json=Output.all(
            url=olapps_learn_ai_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=olapps_learn_ai_client.client_id,
            client_secret=olapps_learn_ai_client.client_secret,
            # The gateway on learn-ai's own host encrypts its session with this.
            # Its tokens are then issued to ol-learn-ai-client, which can
            # exchange them for memory tokens as their azp.
            secret=session_secret_for(learn_ai_vault_path),
            realm_id=olapps_learn_ai_client.realm_id,
            realm_name="olapps",
            realm_public_key=olapps_learn_ai_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )
    # Learn AI [END]

    create_jupyterhub_client(
        realm_id=ol_apps_realm.realm,
        hosts=keycloak_realm_config.require_object("olapps-jupyterhub-hosts"),
        keycloak_url=keycloak_url,
        session_secret_for=session_secret_for,
        fetch_realm_public_key=fetch_realm_public_key_partial,
        resource_options=resource_options,
    )

    ol_memory_scopes = (
        create_ol_memory_resources(
            realm_id=ol_apps_realm.id,
            learn_ai_client=olapps_learn_ai_client,
            resource_options=resource_options,
        )
        if ol_memory_enabled
        else None
    )

    # OL ANALYTICS API [START]
    # ol-analytics-api is the B2B multi-tenant analytics gateway serving MIT
    # Learn's org-manager dashboard. It lives in the olapps realm (not
    # alongside dagster/opik in ol-platform-engineering) because its
    # b2b_dashboard tenant auth checks require the "organization" claim in
    # X-Userinfo, and only olapps has create_organization_scope() wired up
    # (see org_flows.py). Follows the olapps-learn-ai-client pattern.
    #
    # Guarded like MIT LEARN below: ol-analytics-api has no CI deployment (see
    # applications/ol_analytics_api/__main__.py), so Pulumi.CI.yaml never
    # defines olapps-ol-analytics-api-client-secret/-redirect-uris. Without
    # this guard, `pulumi up` against the CI keycloak stack would create a
    # CONFIDENTIAL client with a null secret and null valid_redirect_uris.
    learner_records_clients = parse_learner_records_clients(
        keycloak_realm_config.get_object("olapps-learner-records-clients")
    )
    if not keycloak_realm_config.get("olapps-ol-analytics-api-client-secret"):
        if learner_records_clients:
            msg = (
                "olapps-learner-records-clients is set but "
                "olapps-ol-analytics-api-client-secret is not, so those clients "
                "would silently not be created"
            )
            raise ValueError(msg)
    else:
        olapps_ol_analytics_api_client = keycloak.openid.Client(
            "olapps-ol-analytics-api-client",
            name="ol-analytics-api-client",
            realm_id="olapps",
            client_id="ol-analytics-api-client",
            client_secret=keycloak_realm_config.get(
                "olapps-ol-analytics-api-client-secret"
            ),
            enabled=True,
            access_type="CONFIDENTIAL",
            standard_flow_enabled=True,
            service_accounts_enabled=False,
            **PKCE_REQUIRED_CLIENT_ARGS,
            valid_redirect_uris=keycloak_realm_config.get_object(
                "olapps-ol-analytics-api-redirect-uris"
            ),
            opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
        )
        keycloak.openid.ClientDefaultScopes(
            "olapps-ol-analytics-api-client-default-scopes",
            realm_id="olapps",
            client_id=olapps_ol_analytics_api_client.id,
            default_scopes=[
                "acr",
                "email",
                "profile",
                "roles",
                "web-origins",
                "ol-profile",
                "organization",
            ],
        )
        vault.generic.Secret(
            "olapps-ol-analytics-api-client-vault-oidc-credentials",
            path="secret-operations/sso/ol-analytics-api",
            data_json=Output.all(
                url=olapps_ol_analytics_api_client.realm_id.apply(
                    lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
                ),
                client_id=olapps_ol_analytics_api_client.client_id,
                client_secret=olapps_ol_analytics_api_client.client_secret,
                secret=session_secret_for("secret-operations/sso/ol-analytics-api"),
                realm_id=olapps_ol_analytics_api_client.realm_id,
                realm_name="olapps",
                realm_public_key=olapps_ol_analytics_api_client.realm_id.apply(
                    fetch_realm_public_key_partial
                ),
            ).apply(json.dumps),
        )
        # Machine-to-machine clients for the learner-records tenant, one per
        # contracted integration. See learner_records.py.
        create_learner_records_clients(
            realm_id=ol_apps_realm.id,
            realm_name="olapps",
            api_client_id=olapps_ol_analytics_api_client.client_id,
            clients=learner_records_clients,
            keycloak_url=keycloak_url,
            opts=resource_options,
        )
    # OL ANALYTICS API [END]

    # The clients other modules reference, by clientId: the realm's inbound SCIM
    # server admits these (scim.py).
    olapps_clients: dict[str, keycloak.openid.Client] = {}

    # MIT LEARN [START]
    if keycloak_realm_config.get("olapps-mitlearn-client-secret"):
        olapps_mitlearn_client = keycloak.openid.Client(
            "olapps-mitlearn-client",
            name="ol-mitlearn-client",
            realm_id="olapps",
            client_id="ol-mitlearn-client",
            client_secret=keycloak_realm_config.get("olapps-mitlearn-client-secret"),
            enabled=True,
            access_type="CONFIDENTIAL",
            standard_flow_enabled=True,
            **MANAGED_CLIENT_ARGS,
            service_accounts_enabled=False,
            # Not PKCE_REQUIRED_CLIENT_ARGS yet. Masai School sends its learners
            # to Keycloak's authorize endpoint with this client, kc_idp_hint and
            # no code_challenge (mitodl/hq#12760), from a link in its own system;
            # Board Infinity was given the same link (mitodl/hq#13793). Once
            # pkce_code_challenge_method is set on this client, with or without
            # the marker, Keycloak rejects those requests and those logins fail.
            # The upGrad and Apply7 IdPs below also log in through direct
            # kc_idp_hint links; which client those use is unchecked.
            # mitxonline#4119's IdP login_url builds the same link when
            # B2B_IDP_LOGIN_CLIENT_ID is this client. Move the partners to a
            # mit-learn redirect that sends a challenge (witan task
            # tk-serve-partner-kc-idp-hint-logins-from-per-partne-89e73f) before
            # adding PKCE_REQUIRED_CLIENT_ARGS. mit-learn's AccountActionStartView
            # sends S256 since mit-learn#4167.
            valid_redirect_uris=keycloak_realm_config.get_object(
                "olapps-mitlearn-client-redirect-uris"
            ),
            web_origins=["+"],
            opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
        )
        olapps_clients["ol-mitlearn-client"] = olapps_mitlearn_client
        keycloak.openid.ClientDefaultScopes(
            "olapps-mitlearn-client-default-scopes",
            realm_id="olapps",
            client_id=olapps_mitlearn_client.id,
            default_scopes=[
                "acr",
                "email",
                "profile",
                "roles",
                "web-origins",
                "ol-profile",
                "organization",
                # This client's secret is shared by several apps, so it never
                # gets memory tokens itself. Its tokens name the clients that
                # exchange them for memory tokens instead.
                *(
                    [
                        ol_memory_scopes.learn_ai_audience.name,
                        ol_memory_scopes.mitlearn_memory_audience.name,
                    ]
                    if ol_memory_scopes
                    else []
                ),
            ],
        )
        olapps_mitlearn_client_roles = keycloak_realm_config.get_object(
            "olapps-mitlearn-client-roles"
        )
        if olapps_mitlearn_client_roles:
            for role in olapps_mitlearn_client_roles:
                keycloak.Role(
                    f"olapps-mitlearn-client-{role}",
                    name=role,
                    realm_id="olapps",
                    client_id=olapps_mitlearn_client.id,
                    opts=resource_options,
                )
        vault.generic.Secret(
            "olapps-mitlearn-client-vault-oidc-credentials",
            path="secret-operations/sso/mitlearn",
            data_json=Output.all(
                url=olapps_mitlearn_client.realm_id.apply(
                    lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
                ),
                client_id=olapps_mitlearn_client.client_id,
                client_secret=olapps_mitlearn_client.client_secret,
                # Encrypts the shared MIT Learn session (LearnSession.vault_path)
                # and the other sessions whose gateways use this client.
                secret=session_secret_for("secret-operations/sso/mitlearn"),
                realm_id=olapps_mitlearn_client.realm_id,
                realm_name="olapps",
                realm_public_key=olapps_mitlearn_client.realm_id.apply(
                    fetch_realm_public_key_partial
                ),
            ).apply(json.dumps),
        )

        # Service account client for MIT Learn's use of the Keycloak Admin API.
        # Kept separate from ol-mitlearn-client, which is the browser-flow client
        # APISIX authenticates with and has no service account.
        #
        # Learn uses it to read a user's federated identities (to tell whether
        # they authenticate through an external IdP, and so cannot change their
        # email or password in Learn) and to push email opt-in changes onto the
        # Keycloak user.
        olapps_mitlearn_admin_client = keycloak.openid.Client(
            "olapps-mitlearn-admin-client",
            name="mitlearn-admin-client",
            realm_id=ol_apps_realm.id,
            client_id="mitlearn-admin-client",
            enabled=True,
            access_type="CONFIDENTIAL",
            standard_flow_enabled=False,
            **MANAGED_CLIENT_ARGS,
            service_accounts_enabled=True,
            valid_redirect_uris=[],
            opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
        )
        # Service account only, so kc-admin-api is a default scope (the Admin
        # API audience required since Keycloak 26.8.2).
        keycloak.openid.ClientDefaultScopes(
            "olapps-mitlearn-admin-client-default-scopes",
            realm_id=ol_apps_realm.id,
            client_id=olapps_mitlearn_admin_client.id,
            default_scopes=[*SERVICE_ACCOUNT_DEFAULT_SCOPES, ADMIN_API_SCOPE_NAME],
            opts=resource_options,
        )
        mitlearn_realm_management_client = keycloak.openid.get_client(
            realm_id=ol_apps_realm.id,
            client_id="realm-management",
            opts=InvokeOptions(provider=keycloak_provider),
        )
        # Least privilege: view/query users is what reading federated identities
        # needs, manage-users is what writing the email opt-in attribute needs.
        # The realm-wide view-realm/manage-realm roles are deliberately omitted.
        for resource_name, role in [
            ("olapps-mitlearn-admin-client-view-users-role", "view-users"),
            ("olapps-mitlearn-admin-client-query-users-role", "query-users"),
            ("olapps-mitlearn-admin-client-manage-users-role", "manage-users"),
        ]:
            keycloak.openid.ClientServiceAccountRole(
                resource_name,
                realm_id=ol_apps_realm.id,
                service_account_user_id=olapps_mitlearn_admin_client.service_account_user_id,
                client_id=mitlearn_realm_management_client.id,
                role=role,
                opts=resource_options,
            )
        vault.generic.Secret(
            "olapps-mitlearn-admin-client-vault-credentials",
            # Flat, like every other client entry under secret-operations/sso/
            # (including the marimo/marimo-app pair). Note this is a sibling of
            # sso/mitlearn rather than a child, so mitlearn_policy.hcl grants
            # read on it explicitly — the sso/mitlearn/* glob does not match it.
            path="secret-operations/sso/mitlearn-admin",
            data_json=Output.all(
                url=olapps_mitlearn_admin_client.realm_id.apply(
                    lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
                ),
                client_id=olapps_mitlearn_admin_client.client_id,
                client_secret=olapps_mitlearn_admin_client.client_secret,
                realm_id=olapps_mitlearn_admin_client.realm_id,
                realm_name="olapps",
            ).apply(json.dumps),
        )
    # MIT LEARN [END]

    # OPEN DISCUSSIONS [START]
    olapps_open_discussions_client = keycloak.openid.Client(
        "olapps-open-discussions-client",
        name="ol-open-discussions-client",
        realm_id="olapps",
        client_id="ol-open-discussions-client",
        client_secret=keycloak_realm_config.get(
            "olapps-open-discussions-client-secret"
        ),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=False,
        valid_redirect_uris=keycloak_realm_config.get_object(
            "olapps-open-discussions-client-redirect-uris"
        ),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    vault.generic.Secret(
        "olapps-open-discussions-client-vault-oidc-credentials",
        path="secret-operations/sso/open-discussions",
        data_json=Output.all(
            url=olapps_open_discussions_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=olapps_open_discussions_client.client_id,
            client_secret=olapps_open_discussions_client.client_secret,
            realm_id=olapps_open_discussions_client.realm_id,
            realm_name="olapps",
            realm_public_key=olapps_open_discussions_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )
    # OPEN DISCUSSIONS [END]

    # MITXONLINE SCIM [START]
    olapps_mitxonline_client = keycloak.openid.Client(
        "olapps-mitxonline-client",
        name="ol-mitxonline-client",
        realm_id="olapps",
        client_id="ol-mitxonline-client",
        client_secret=keycloak_realm_config.get("olapps-mitxonline-client-secret"),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=keycloak_realm_config.require_object(
            "olapps-mitxonline-client-redirect-uris"
        ),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    olapps_clients["ol-mitxonline-client"] = olapps_mitxonline_client
    vault.generic.Secret(
        "olapps-mitxonline-client-vault-oidc-credentials",
        path="secret-mitxonline/keycloak-scim",
        data_json=Output.all(
            url=olapps_mitxonline_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=olapps_mitxonline_client.client_id,
            client_secret=olapps_mitxonline_client.client_secret,
            realm_id=olapps_mitxonline_client.realm_id,
            realm_name="olapps",
            realm_public_key=olapps_mitxonline_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )

    # MITXONLINE SCIM [END]

    # MITXONLINE B2B [START]
    # This client is used by MITx Online for B2B provisioning via the Keycloak
    # Admin API: organizations, the identity providers they are linked to, and
    # the drift reconciler. mitxonline-b2b-membership-client below is for adding
    # a user to an organization on an enrollment request, so that these roles
    # can come off the per-request path once mitxonline reads it.
    olapps_mitxonline_b2b_client = keycloak.openid.Client(
        "olapps-mitxonline-b2b-client",
        name="mitxonline-b2b-client",
        realm_id=ol_apps_realm.id,
        client_id="mitxonline-b2b-client",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=[],
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    # Service account only, so kc-admin-api is a default scope (the Admin API
    # audience required since Keycloak 26.8.2). mitxonline requests "openid
    # profile email" (KEYCLOAK_ADMIN_CLIENT_SCOPES).
    keycloak.openid.ClientDefaultScopes(
        "olapps-mitxonline-b2b-client-default-scopes",
        realm_id=ol_apps_realm.id,
        client_id=olapps_mitxonline_b2b_client.id,
        default_scopes=[*SERVICE_ACCOUNT_DEFAULT_SCOPES, ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )

    # Get realm-management client to assign roles
    realm_management_client = keycloak.openid.get_client(
        realm_id=ol_apps_realm.id,
        client_id="realm-management",
        opts=InvokeOptions(provider=keycloak_provider),
    )

    # Checked against the Keycloak 26.8.1 admin resources:
    # - Organization create/read/update/delete and the organization half of the
    #   member and IdP-link endpoints go through OrganizationPermissions, which
    #   accepts manage-organizations (manage-realm is not needed).
    # - IdP create/update/delete, mappers, identity-provider/import-config and
    #   the IdP half of org<->IdP linking need manage-identity-providers. Reads
    #   accept either IdP role; view-identity-providers is listed so the read
    #   scope is visible here. The one exception is setting
    #   allowAdminRoleMapping on an IdP, which 26.8 restricts to manage-realm;
    #   MITx Online never sets it.
    # - Adding or removing an organization member also calls
    #   auth.users().requireManage(user), which only manage-users satisfies.
    #   This realm does not enable admin permissions (FGAP), so the grant is
    #   realm-wide.
    # - GET /admin/realms (MITx Online's realm check) lists a realm when the
    #   caller holds any realm-management role; without view-realm the entry
    #   carries only the realm name, which is all the check reads.
    for resource_name, role in [
        ("olapps-mitxonline-b2b-client-view-users-role", "view-users"),
        ("olapps-mitxonline-b2b-client-query-users-role", "query-users"),
        (
            "olapps-mitxonline-b2b-client-manage-organizations-role",
            "manage-organizations",
        ),
        ("olapps-mitxonline-b2b-client-manage-users-role", "manage-users"),
        (
            "olapps-mitxonline-b2b-client-view-identity-providers-role",
            "view-identity-providers",
        ),
        (
            "olapps-mitxonline-b2b-client-manage-identity-providers-role",
            "manage-identity-providers",
        ),
    ]:
        keycloak.openid.ClientServiceAccountRole(
            resource_name,
            realm_id=ol_apps_realm.id,
            service_account_user_id=olapps_mitxonline_b2b_client.service_account_user_id,
            client_id=realm_management_client.id,
            role=role,
            opts=resource_options,
        )

    vault.generic.Secret(
        "olapps-mitxonline-b2b-client-vault-credentials",
        path="secret-mitxonline/keycloak-admin-b2b",
        data_json=Output.all(
            url=olapps_mitxonline_b2b_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=olapps_mitxonline_b2b_client.client_id,
            client_secret=olapps_mitxonline_b2b_client.client_secret,
            realm_id=olapps_mitxonline_b2b_client.realm_id,
            realm_name="olapps",
        ).apply(json.dumps),
    )

    # MITx Online adds a user to an organization while handling an enrollment
    # code, through OrganizationMemberResource.addMember(). That calls
    # auth.orgs().requireManage(organization), which manage-organizations
    # satisfies, and auth.users().requireManage(user), which only manage-users
    # does. The user is not a member yet, so FGAP v2 cannot narrow the second
    # check to the organization. GET /admin/realms (the client's realm check)
    # lists any realm the caller holds a realm-management role in.
    olapps_mitxonline_b2b_membership_client = keycloak.openid.Client(
        "olapps-mitxonline-b2b-membership-client",
        name="mitxonline-b2b-membership-client",
        realm_id=ol_apps_realm.id,
        client_id="mitxonline-b2b-membership-client",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=[],
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-mitxonline-b2b-membership-client-default-scopes",
        realm_id=ol_apps_realm.id,
        client_id=olapps_mitxonline_b2b_membership_client.id,
        # Same KEYCLOAK_ADMIN_CLIENT_SCOPES request as the b2b client above.
        default_scopes=[*SERVICE_ACCOUNT_DEFAULT_SCOPES, ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )
    for role in ("manage-organizations", "manage-users"):
        keycloak.openid.ClientServiceAccountRole(
            f"olapps-mitxonline-b2b-membership-client-{role}-role",
            realm_id=ol_apps_realm.id,
            service_account_user_id=olapps_mitxonline_b2b_membership_client.service_account_user_id,
            client_id=realm_management_client.id,
            role=role,
            opts=resource_options,
        )

    vault.generic.Secret(
        "olapps-mitxonline-b2b-membership-client-vault-credentials",
        path="secret-mitxonline/keycloak-admin-b2b-membership",
        data_json=Output.all(
            url=olapps_mitxonline_b2b_membership_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=olapps_mitxonline_b2b_membership_client.client_id,
            client_secret=olapps_mitxonline_b2b_membership_client.client_secret,
        ).apply(json.dumps),
    )

    # MITXONLINE B2B [END]

    # OLAPPS REALM- First login flow [START]

    # Does not require email verification or confirmation to connect with existing
    # account.
    ol_first_login_flow = create_organization_first_broker_login_flows(
        ol_apps_realm.id, "olapps", opts=resource_options
    )
    # OL - First login flow [END]

    # OL - browser flow [START]
    # username-form -> ol-auth-username-password-form
    ol_browser_flow = create_organization_browser_flows(
        ol_apps_realm.id, "olapps", opts=resource_options
    )
    # OL - browser flow [END]
    # OL - registration flow [START]
    ol_registration_flow, ol_registration_recaptcha_config = (
        create_recaptcha_registration_flow(
            ol_apps_realm.id,
            "ol-registration",
            recaptcha_site_key=keycloak_realm_config.require_secret("captcha_site_key"),
            recaptcha_secret_key=keycloak_realm_config.require_secret(
                "captcha_secret_key"
            ),
            opts=resource_options,
        )
    )
    # OL - registration flow [END]
    keycloak.authentication.Bindings(
        "ol-apps-flow-bindings",
        realm_id=ol_apps_realm.id,
        browser_flow=ol_browser_flow.alias,
        first_broker_login_flow=ol_first_login_flow.alias,
        registration_flow=ol_registration_flow.alias,
        opts=resource_options.merge(
            ResourceOptions(depends_on=[ol_registration_recaptcha_config])
        ),
    )
    # Ensure organization scope is present
    create_organization_scope(ol_apps_realm.id, "olapps", resource_options)
    # Touchstone SAML [START]
    mit_mail_domains = [
        "broad.mit.edu",
        "cag.csail.mit.edu",
        "csail.mit.edu",
        "education.mit.edu",
        "ll.mit.edu",
        "math.mit.edu",
        "med.mit.edu",
        "media.mit.edu",
        "mit.edu",
        "mitimco.mit.edu",
        "mtl.mit.edu",
        "professional.mit.edu",
        "sloan.mit.edu",
        "smart.mit.edu",
        "solve.mit.edu",
        "wi.mit.edu",
    ]
    ol_apps_mit_org = keycloak.organization.Organization(
        "ol-apps-mit-organization",
        opts=dashboard_owned_org_options(resource_options),
        domains=[
            keycloak.organization.OrganizationDomainArgs(name=mit_domain, verified=True)
            for mit_domain in mit_mail_domains
        ],
        description="Massachusetts Institute of Technology",
        enabled=True,
        name="MIT",
        alias="mit",
        attributes={"slug": "MIT"},
        redirect_url=f"https://{mitlearn_domain}/dashboard/organization/mit",
        realm=ol_apps_realm.id,
    )

    ol_apps_touchstone_saml_identity_provider = keycloak.saml.IdentityProvider(
        "touchstone-idp",
        realm=ol_apps_realm.id,
        alias="touchstone-idp",
        display_name="MIT Touchstone",
        entity_id=f"{keycloak_url}/realms/olapps",
        name_id_policy_format="Unspecified",
        force_authn=False,
        post_binding_response=True,
        post_binding_authn_request=True,
        principal_type="ATTRIBUTE",
        principal_attribute="urn:oid:1.3.6.1.4.1.5923.1.1.1.6",
        single_sign_on_service_url="https://idp.mit.edu/idp/profile/SAML2/POST/SSO",
        trust_email=True,
        validate_signature=True,
        signing_certificate=mit_touchstone_cert,
        want_assertions_encrypted=True,
        want_assertions_signed=True,
        opts=resource_options,
        first_broker_login_flow_alias=ol_first_login_flow.alias,
        org_domain="ANY",
        organization_id=ol_apps_mit_org.id,
        org_redirect_mode_email_matches=True,
        hide_on_login_page=True,
    )

    keycloak.AttributeImporterIdentityProviderMapper(
        "map-touchstone-saml-email-attribute",
        realm=ol_apps_realm.id,
        attribute_friendly_name="mail",
        identity_provider_alias=ol_apps_touchstone_saml_identity_provider.alias,
        user_attribute="email",
        extra_config={
            "syncMode": "INHERIT",
        },
        opts=resource_options,
    )
    keycloak.AttributeImporterIdentityProviderMapper(
        "map-touchstone-saml-last-name-attribute",
        realm=ol_apps_realm.id,
        attribute_friendly_name="sn",
        identity_provider_alias=ol_apps_touchstone_saml_identity_provider.alias,
        user_attribute="lastName",
        extra_config={
            "syncMode": "INHERIT",
        },
        opts=resource_options,
    )
    keycloak.AttributeImporterIdentityProviderMapper(
        "map-touchstone-saml-first-name-attribute",
        realm=ol_apps_realm.id,
        attribute_friendly_name="givenName",
        identity_provider_alias=ol_apps_touchstone_saml_identity_provider.alias,
        user_attribute="firstName",
        extra_config={
            "syncMode": "INHERIT",
        },
        opts=resource_options,
    )
    keycloak.AttributeImporterIdentityProviderMapper(
        "map-touchstone-saml-full-name-attribute",
        realm=ol_apps_realm.id,
        attribute_friendly_name="displayName",
        identity_provider_alias=ol_apps_touchstone_saml_identity_provider.alias,
        user_attribute="fullName",
        extra_config={
            "syncMode": "INHERIT",
        },
        opts=resource_options,
    )
    keycloak.HardcodedAttributeIdentityProviderMapper(
        "map-touchstone-email-opt-in-attribute",
        name="email-opt-in-default",
        realm=ol_apps_realm.id,
        identity_provider_alias=ol_apps_touchstone_saml_identity_provider.alias,
        attribute_name="emailOptIn",
        attribute_value="1",
        user_session=False,
        extra_config={
            "syncMode": "INHERIT",
        },
    )
    # Touchstone SAML [END]

    # B2B Organizations [BEGIN]
    create_org_for_learn(
        OrgConfig(
            org_domains=["moira-mit.edu"],
            org_name="MIT Moira",
            org_alias="moira",
            learn_domain=mitlearn_domain,
            realm_id=ol_apps_realm.id,
            resource_options=resource_options,
        )
    )

    create_org_for_learn(
        OrgConfig(
            org_domains=["company-x.mit.edu"],
            org_name="Company X",
            org_alias="company-x",
            learn_domain=mitlearn_domain,
            realm_id=ol_apps_realm.id,
            resource_options=resource_options,
        )
    )

    # A fake partner with the same Organization -> SAML IdP -> mappers shape as
    # the production onboardings below, so the move of per-org resources out of
    # Pulumi state can be rehearsed somewhere other than production partner SSO.
    # Delete once the rehearsal runbook is written up.
    if stack_info.env_suffix == "qa":
        # Handover step 1: retain the whole cluster (org, IdP, mappers) so that
        # removing this block later drops it from state and leaves it in the
        # realm. Must be deployed, and retainOnDelete visible in the stack
        # export, before the block is removed.
        rehearsal_resource_options = resource_options.merge(
            ResourceOptions(retain_on_delete=True)
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="handover-rehearsal",
                idp_display_name="Handover Rehearsal (QA only)",
                org_saml_metadata_url="https://sso.ol.mit.edu/realms/olapps/protocol/saml/descriptor",
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=rehearsal_resource_options,
            ),
            org=OrgConfig(
                org_domains=["handover-rehearsal.mit.edu"],
                org_name="Handover Rehearsal",
                org_alias="handover-rehearsal",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=rehearsal_resource_options,
            ),
        )

    if stack_info.env_suffix == "production":
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="HHC",
                idp_display_name="Hartford Health Care",
                org_saml_metadata_url="https://adfs.hhchealth.org/federationmetadata/2007-06/federationmetadata.xml",
                org_saml_metadata_xml=_saved_idp_metadata("hhc_metadata.xml"),
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                principal_type="ATTRIBUTE",
                principal_attribute="http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
            ),
            org=OrgConfig(
                org_domains=["hhchealth.org"],
                org_name="Hartford Health Care",
                org_alias="HHC",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="NTUA",
                idp_display_name="National Technical University of Athens",
                org_saml_metadata_url="https://login.ntua.gr/metadata-signed.xml",
                org_saml_metadata_xml=_saved_idp_metadata("ntua_metadata.xml"),
                principal_type="ATTRIBUTE",
                principal_attribute="urn:oid:1.3.6.1.4.1.5923.1.1.1.6",
                name_id_format=NameIdFormat.transient,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "urn:oid:1.3.6.1.4.1.5923.1.1.1.6",
                    "firstName": "urn:oid:2.5.4.42",
                    "lastName": "urn:oid:2.5.4.4",
                    "fullName": "urn:oid:2.5.4.3",
                },
                # Override the SSO URL from metadata
                single_sign_on_service_url="https://login.ntua.gr/idp/profile/SAML2/Redirect/SSO",
                want_assertions_encrypted=True,
                want_assertions_signed=False,
                login_hint=False,
                post_binding_authn_request=False,
                authn_context_comparison_type="exact",
            ),
            org=OrgConfig(
                org_domains=[
                    "ntua.gr",
                    "mail.ntua.gr",
                    "chemeng.ntua.gr",
                    "cs.ntua.gr",
                    "noc.ntua.gr",
                ],
                org_name="National Technical University of Athens",
                org_alias="NTUA",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="CEIDE",
                idp_display_name="Coordinación de Evaluación, Innovación y Desarrollo Educativos, UNAM",  # noqa: E501
                org_saml_metadata_xml=_saved_idp_metadata("ceide_metadata.xml"),
                principal_type="ATTRIBUTE",
                principal_attribute="Email",
                name_id_format=NameIdFormat.unspecified,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_map={
                    "email": "Email",
                    "firstName": "Given Name",
                    "lastName": "Surname",
                    "fullName": "Display Name",
                },
            ),
            org=OrgConfig(
                org_domains=["ceide.unam.mx"],
                org_name="Coordinación de Evaluación, Innovación y Desarrollo Educativos, UNAM",  # noqa: E501
                org_alias="CEIDE",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="SEU",
                idp_display_name="Georgian National University Seu",
                org_saml_metadata_url="https://emis1.seu.edu.ge/saml/metadata",
                org_saml_metadata_xml=_saved_idp_metadata("seu_metadata.xml"),
                principal_type="ATTRIBUTE",
                principal_attribute="urn:oid:0.9.2342.19200300.100.1.3",
                name_id_format=NameIdFormat.email,
                single_sign_on_service_url="https://emis1.seu.edu.ge/saml/sso/mit",
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_map={
                    "email": "urn:oid:0.9.2342.19200300.100.1.3",
                    "firstName": "firstName",
                    "lastName": "lastName",
                    "fullName": "displayName",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=True,
            ),
            org=OrgConfig(
                org_domains=["seu.edu.ge"],
                org_name="Georgian National University Seu",
                org_alias="SEU",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="IBSU",
                idp_display_name="International Black Sea University",
                org_saml_metadata_url="https://emis.ibsu.edu.ge/saml/metadata",
                org_saml_metadata_xml=_saved_idp_metadata("ibsu_metadata.xml"),
                principal_type="ATTRIBUTE",
                principal_attribute="urn:oid:0.9.2342.19200300.100.1.3",
                name_id_format=NameIdFormat.email,
                single_sign_on_service_url="https://emis.ibsu.edu.ge/saml/sso/mit",
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_map={
                    "email": "urn:oid:0.9.2342.19200300.100.1.3",
                    "firstName": "firstName",
                    "lastName": "lastName",
                    "fullName": "displayName",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=True,
            ),
            org=OrgConfig(
                org_domains=["ibsu.edu.ge"],
                org_name="International Black Sea University",
                org_alias="IBSU",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="UKM",
                idp_display_name="Universiti Kebangsaan Malaysia",
                org_saml_metadata_url="https://sso.ukm.my/saml2/idp/metadata.php",
                # Copied from metadata.php on 2026-11-03, after UKM rotated its
                # signing cert (the new one is valid from 2026-10-24). The copy
                # before that was a Wayback Machine capture from 2025-07-29.
                org_saml_metadata_xml=_saved_idp_metadata("ukm_metadata.xml"),
                # UKM gave one value per field for "attribute name and friendly
                # name", so the plain name (SimpleSAMLphp's basic format) is
                # the identifier; matching on the Name attribute works whether
                # or not a FriendlyName is also sent.
                principal_type="ATTRIBUTE",
                principal_attribute="mail",
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "mail",
                    "fullName": "displayName",
                },
                mapper_extra_config={
                    attr: {"attribute.name.format": "ATTRIBUTE_FORMAT_BASIC"}
                    for attr in ("email", "fullName")
                },
                # UKM asked for a signing certificate in our SP metadata;
                # Keycloak publishes one only when it signs AuthnRequests.
                want_authn_requests_signed=True,
            ),
            org=OrgConfig(
                org_domains=[
                    "ukm.edu.my",
                    "siswa.ukm.edu.my",
                    "ppukm.ukm.edu.my",
                ],
                org_name="Universiti Kebangsaan Malaysia",
                org_alias="UKM",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        istanbul_aydin_org = create_org_for_learn(
            OrgConfig(
                org_domains=[
                    "aydin.edu.tr",
                    "stu.aydin.edu.tr",
                ],
                org_name="Istanbul Aydin University",
                org_alias="Istanbul_Aydin",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            )
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="istanbul_aydin_staff",
                org_domain="aydin.edu.tr",
                idp_display_name="Istanbul Aydin University - Staff",
                org_saml_metadata_url="https://login.microsoftonline.com/dafbbeb4-3113-49c7-bce6-faeb84139bf6/federationmetadata/2007-06/federationmetadata.xml?appid=3b4d02b1-8482-4837-b8c4-2db32d8a93ee",
                org_saml_metadata_xml=_saved_idp_metadata(
                    "istanbul_aydin_staff_metadata.xml"
                ),
                principal_type="SUBJECT",
                principal_attribute="user.email",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
                    "firstName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname",
                    "lastName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname",
                    "fullName": "http://schemas.microsoft.com/identity/claims/displayname",
                },
                want_assertions_encrypted=True,
                want_assertions_signed=True,
            ),
            org=istanbul_aydin_org,
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="istanbul_aydin_students",
                org_domain="stu.aydin.edu.tr",
                idp_display_name="Istanbul Aydin University - Students",
                org_saml_metadata_url="https://login.microsoftonline.com/1220f94e-b228-4761-9501-da9e83e540ac/federationmetadata/2007-06/federationmetadata.xml?appid=d134d48b-ca70-46fd-a008-ab83b9a565fe",
                org_saml_metadata_xml=_saved_idp_metadata(
                    "istanbul_aydin_students_metadata.xml"
                ),
                principal_type="SUBJECT",
                principal_attribute="user.email",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
                    "firstName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname",
                    "lastName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname",
                    "fullName": "http://schemas.microsoft.com/identity/claims/displayname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=istanbul_aydin_org,
        )
        cyprus_aydin_org = create_org_for_learn(
            OrgConfig(
                org_domains=[
                    "cau.edu.tr",
                    "stu.cau.edu.tr",
                ],
                org_name="Cyprus Aydin University",
                org_alias="Cyprus_Aydin",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            )
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="cyprus_aydin_staff",
                org_domain="cau.edu.tr",
                idp_display_name="Cyprus Aydin University - Staff",
                org_saml_metadata_url="https://login.microsoftonline.com/b250b687-5037-48da-a6d7-7471164c4b43/federationmetadata/2007-06/federationmetadata.xml?appid=09b2e0c2-79e9-4498-bf8f-560a6647d53d",
                org_saml_metadata_xml=_saved_idp_metadata(
                    "cyprus_aydin_staff_metadata.xml"
                ),
                principal_type="SUBJECT",
                principal_attribute="user.mail",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
                    "firstName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname",
                    "lastName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname",
                    "fullName": "http://schemas.microsoft.com/identity/claims/displayname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=cyprus_aydin_org,
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="cyprus_aydin_students",
                org_domain="stu.cau.edu.tr",
                idp_display_name="Cyprus Aydin University - Students",
                org_saml_metadata_url="https://login.microsoftonline.com/7b2d4163-41c3-478f-8911-e9117b736dfb/federationmetadata/2007-06/federationmetadata.xml?appid=59324ddf-cc35-40c2-a91b-fa7c0def6e78",
                org_saml_metadata_xml=_saved_idp_metadata(
                    "cyprus_aydin_students_metadata.xml"
                ),
                principal_type="SUBJECT",
                principal_attribute="user.mail",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
                    "firstName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname",
                    "lastName": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname",
                    "fullName": "http://schemas.microsoft.com/identity/claims/displayname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=cyprus_aydin_org,
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="University_Of_Dubai",
                idp_display_name="University Of Dubai",
                org_saml_metadata_url="https://login.microsoftonline.com/5813cc51-31c7-4d29-a1be-fc6cb1b77e1c/federationmetadata/2007-06/federationmetadata.xml?appid=cbe26906-056e-49b5-92c3-a01836310582",
                org_saml_metadata_xml=_saved_idp_metadata(
                    "university_of_dubai_metadata.xml"
                ),
                principal_type="SUBJECT",
                principal_attribute="user.mail",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "user.mail",
                    "firstName": "user.givenname",
                    "lastName": "user.surname",
                    "fullName": "user.displayname",
                    "username": "user.userprincipalname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=OrgConfig(
                org_domains=["ud.ac.ae"],
                org_name="University Of Dubai",
                org_alias="University_Of_Dubai",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="RobCol",
                idp_display_name="American Robert College of Istanbul",
                org_saml_metadata_url="https://login.microsoftonline.com/d4bc61be-6893-44c0-8f85-a6e62e5bebee/federationmetadata/2007-06/federationmetadata.xml?appid=90601514-0347-4331-99cc-e2947959d287",
                org_saml_metadata_xml=_saved_idp_metadata("robcol_metadata.xml"),
                principal_type="SUBJECT",
                principal_attribute="user.mail",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                attribute_name_map={
                    "email": "user.mail",
                    "firstName": "user.givenname",
                    "lastName": "user.surname",
                    "fullName": "user.displayname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=OrgConfig(
                org_domains=["robcol.k12.tr"],
                org_name="American Robert College of Istanbul",
                org_alias="RobCol",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="SLB",
                idp_display_name="SLB",
                org_saml_metadata_url="https://login.microsoftonline.com/41ff26dc-250f-4b13-8981-739be8610c21/federationmetadata/2007-06/federationmetadata.xml?appid=2315aa57-e3f2-40ab-8ac9-2b2fb03b9f70",
                org_saml_metadata_xml=_saved_idp_metadata("slb_metadata.xml"),
                principal_type="SUBJECT",
                login_hint=False,
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                # Claim names as SLB submitted them; fullName is left unmapped
                # because they listed the UPN for it.
                attribute_name_map={
                    "email": "user.givenname",
                    "firstName": "user.userprincipalname",
                    "lastName": "user.surname",
                },
                want_assertions_encrypted=False,
                want_assertions_signed=False,
            ),
            org=OrgConfig(
                org_domains=["slb.com"],
                org_name="SLB",
                org_alias="SLB",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                # Imported from an org created outside Pulumi with alias "SLB";
                # Keycloak refuses to change an org's alias once set.
                resource_options=resource_options.merge(
                    ResourceOptions(ignore_changes=["alias"])
                ),
            ),
        )
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="UCV",
                idp_display_name="Universidad Cesar Vallejo",
                org_saml_metadata_xml=_saved_idp_metadata("ucv_metadata.xml"),
                # Google Workspace SAML reliably provides NameID as email.
                # Use SUBJECT to avoid login failures when custom attributes
                # like "Email" are not included in the assertion.
                principal_type="SUBJECT",
                name_id_format=NameIdFormat.email,
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                # UCV currently releases only user.mail in the assertion.
                attribute_name_map={
                    "email": "user.mail",
                },
            ),
            org=OrgConfig(
                org_domains=["ucvvirtual.edu.pe"],
                org_name="Universidad Cesar Vallejo",
                org_alias="UCV",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        create_org_for_learn(
            OrgConfig(
                org_domains=["ttt-mit.edu"],
                org_name="Train the Trainer",
                org_alias="TTT",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            )
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="DUTH",
                idp_display_name="Democritus University of Thrace",
                org_oidc_metadata_url="https://sso.duth.gr/realms/main/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("duth_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="mit-learn",
            ),
            org=OrgConfig(
                org_domains=[
                    "duth.gr",
                    "admin.duth.gr",
                    "af.duth.gr",
                    "affil.duth.gr",
                    "agro.duth.gr",
                    "arch.duth.gr",
                    "bscc.duth.gr",
                    "chem.duth.gr",
                    "civil.duth.gr",
                    "cs.duth.gr",
                    "econ.duth.gr",
                    "edu.duth.gr",
                    "ee.duth.gr",
                    "eled.duth.gr",
                    "eng.duth.gr",
                    "env.duth.gr",
                    "fmenr.duth.gr",
                    "he.duth.gr",
                    "helit.duth.gr",
                    "hs.duth.gr",
                    "law.duth.gr",
                    "mbg.duth.gr",
                    "med.duth.gr",
                    "mst.duth.gr",
                    "neclir.duth.gr",
                    "nurs.duth.gr",
                    "ores.duth.gr",
                    "ot.duth.gr",
                    "phyed.duth.gr",
                    "physics.duth.gr",
                    "pme.duth.gr",
                    "polsci.duth.gr",
                    "psed.duth.gr",
                    "psy.duth.gr",
                    "sci.duth.gr",
                    "socadm.duth.gr",
                    "sp.duth.gr",
                    "sw.duth.gr",
                    "vo.duth.gr",
                    "xan.duth.gr",
                ],
                org_name="Democritus University of Thrace",
                org_alias="DUTH",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="HAEF",
                idp_display_name="Hellenic American Educational Foundation",
                org_oidc_metadata_url="https://login.microsoftonline.com/35a07f23-c5cb-4b42-81ad-10d269586c9a/v2.0/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("haef_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="1b380514-33ff-4dca-a26f-ddd0600b2f02",
            ),
            org=OrgConfig(
                org_domains=["athenscollege.edu.gr"],
                org_name="Hellenic American Educational Foundation",
                org_alias="HAEF",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="NUST",
                idp_display_name="Namibia University of Science and Technology",
                org_oidc_metadata_url="https://login.microsoftonline.com/d5cf20c2-4a84-4902-a3e6-c4a3190ea239/v2.0/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("nust_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="a5c7a2f3-47ce-4e3c-b4ce-fe79b86660b7",
            ),
            org=OrgConfig(
                org_domains=[
                    "nust.na",
                    "students.nust.na",
                    "namibiaust.onmicrosoft.com",
                ],
                org_name="Namibia University of Science and Technology",
                org_alias="NUST",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="UPGRAD",
                idp_display_name="upGrad",
                org_oidc_metadata_url="https://idp.upgrad.com/realms/upgrad/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "upgrad_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="ira-frontend",
            ),
            org=OrgConfig(
                # Keycloak rejects an org with no domain (or an empty domain
                # string), but upGrad users log in via a direct kc_idp_hint
                # link, not domain-based home-realm discovery, so this value
                # doesn't gate which email domains (e.g. gmail.com) can log in.
                org_domains=[],
                org_name="upGrad",
                org_alias="UPGRAD",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="DYNIDEAS",
                idp_display_name="Dynamic Ideas, LLC.",
                org_oidc_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "google_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="393621505200-fb5rhjqvvmdodn5jdjdv1h1fbpk6rgq7.apps.googleusercontent.com",
                client_secret=keycloak_realm_config.require("dynideas_client_secret"),
            ),
            org=OrgConfig(
                org_domains=["dynideas.com"],
                org_name="Dynamic Ideas, LLC.",
                org_alias="DYNIDEAS",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="VELTISTON",
                idp_display_name="Veltiston AI",
                org_oidc_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "google_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="393621505200-fb5rhjqvvmdodn5jdjdv1h1fbpk6rgq7.apps.googleusercontent.com",
                client_secret=keycloak_realm_config.require("dynideas_client_secret"),
            ),
            org=OrgConfig(
                org_domains=["veltiston.ai"],
                org_name="Veltiston AI",
                org_alias="VELTISTON",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="UCR",
                idp_display_name="Universidad de Costa Rica",
                org_oidc_metadata_url="https://sso.ucr.ac.cr/realms/UCR/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("ucr_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="MIT-Learn-sso",
            ),
            org=OrgConfig(
                org_domains=["ucr.ac.cr"],
                org_name="Universidad de Costa Rica",
                org_alias="UCR",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="USEK",
                idp_display_name="Holy Spirit University of Kaslik",
                org_oidc_metadata_url="https://login.microsoftonline.com/06d0a2c4-59b9-4cf8-a36a-9190f22cd1f6/v2.0/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("usek_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="52ef5b83-479c-4bd6-9979-ee56e0aeaa15",
            ),
            org=OrgConfig(
                org_domains=[
                    "usek.edu.lb",
                    "net.usek.edu.lb",
                ],
                org_name="Holy Spirit University of Kaslik",
                org_alias="USEK",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="UBSU",
                idp_display_name="University of Business and Science",
                org_oidc_metadata_url="https://sso.ubsu.uz/o/.well-known/openid-configuration/",
                org_oidc_discovery_json=_saved_idp_metadata("ubsu_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="WvSYK1VfnDG1vSepxtC2o011CkuQvL4GaddAzmZc",
                client_secret=keycloak_realm_config.require("ubsu-client-secret"),
            ),
            org=OrgConfig(
                org_domains=[
                    "ubsu.uz",
                ],
                org_name="University of Business and Science",
                org_alias="UBSU",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )

        # MASAI SCHOOL [START]
        # Masai School authenticates us via private_key_jwt (no client secret
        # issued); they validate our assertions against our realm's live
        # JWKS, so omitting client_secret here is required, not optional, to
        # get onboard_oidc_org to configure private_key_jwt auth.
        onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="MASAI",
                idp_display_name="Masai School",
                org_oidc_metadata_url="https://admissions-api.masaischool.com/oidc/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "masai_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="mit-learn",
            ),
            org=OrgConfig(
                # Same as upGrad: Masai School users log in via a direct
                # kc_idp_hint link, not domain-based home-realm discovery,
                # so no domain is needed to gate access.
                org_domains=[],
                org_name="Masai School",
                org_alias="MASAI",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        # MASAI SCHOOL [END]

        apply7_oidc_identity_provider = onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="APPLY7",
                idp_display_name="Apply7",
                org_oidc_metadata_url="https://keycloak.apply7.cn/realms/mit-learn/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "apply7_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="mit-learn",
            ),
            org=OrgConfig(
                # Same as upGrad/Masai School: Apply7 users log in via a
                # direct kc_idp_hint link, not domain-based home-realm
                # discovery, so no domain is needed to gate access.
                org_domains=[],
                org_name="Apply7",
                org_alias="APPLY7",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        # customer_id/customer_name claims identifying which of Apply7's
        # own downstream customers (a school/institution on their platform)
        # a given user belongs to -- see the customerId/customerName
        # attribute definitions above for the full explanation of what
        # "customer" means here. Requires customerId/customerName to be
        # declared (admin-only) on the realm's user profile above --
        # otherwise Keycloak silently drops attribute-importer writes to
        # undeclared ("unmanaged") user attributes.
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-apply7-oidc-customer-id-attribute",
            realm=ol_apps_realm.id,
            claim_name="customer_id",
            identity_provider_alias=apply7_oidc_identity_provider.alias,
            user_attribute="customerId",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-apply7-oidc-customer-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="customer_name",
            identity_provider_alias=apply7_oidc_identity_provider.alias,
            user_attribute="customerName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )

        # BOARD INFINITY [START]
        # Same private_key_jwt pattern as Masai School (no client_secret ->
        # onboard_oidc_org configures private_key_jwt automatically, verified
        # against their discovery doc's token_endpoint_auth_methods_supported).
        # Board Infinity additionally requires PKCE S256 on every client,
        # confirmed by their discovery doc's code_challenge_methods_supported;
        # that's not a first-class field on this provider's IdentityProvider
        # resource, so it goes through extra_config.
        board_infinity_oidc_identity_provider = onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="BOARDINFINITY",
                idp_display_name="Board Infinity",
                org_oidc_metadata_url="https://platform.boardinfinity.com/auth-api/oidc/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata(
                    "boardinfinity_oidc_discovery.json"
                ),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="mit-learn",
                extra_config={
                    "pkceEnabled": "true",
                    "pkceMethod": "S256",
                },
            ),
            org=OrgConfig(
                # Same as upGrad/Masai School/Apply7: learners reach MIT
                # Learn via a direct kc_idp_hint link from Board Infinity's
                # own student panel, using personal email addresses, so
                # domain-based home-realm discovery can't route them --
                # no domain is needed to gate access.
                org_domains=[],
                org_name="Board Infinity",
                org_alias="BOARDINFINITY",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        # Board Infinity's ID token carries name, given_name and family_name.
        # Without these the first-broker-login review-profile step (set to
        # "missing") finds fullName/firstName/lastName empty and shows the
        # "Update Account Information" form.
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-boardinfinity-oidc-full-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="name",
            identity_provider_alias=board_infinity_oidc_identity_provider.alias,
            user_attribute="fullName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-boardinfinity-oidc-first-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="given_name",
            identity_provider_alias=board_infinity_oidc_identity_provider.alias,
            user_attribute="firstName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-boardinfinity-oidc-last-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="family_name",
            identity_provider_alias=board_infinity_oidc_identity_provider.alias,
            user_attribute="lastName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        # BOARD INFINITY [END]

        # ISFT ORG [START]
        # Same private_key_jwt + PKCE S256 pattern as Board Infinity; their
        # discovery doc offers only private_key_jwt for token endpoint auth.
        isft_oidc_identity_provider = onboard_oidc_org(
            OIDCIdpConfig(
                idp_alias="ISFT",
                idp_display_name=(
                    "International School of Finance Technology and Science"
                ),
                org_oidc_metadata_url="https://sso.isft.uz/.well-known/openid-configuration",
                org_oidc_discovery_json=_saved_idp_metadata("isft_oidc_discovery.json"),
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                client_id="mit-learn",
                extra_config={
                    "pkceEnabled": "true",
                    "pkceMethod": "S256",
                },
            ),
            org=OrgConfig(
                # Unlike Board Infinity, ISFT staff sign in with their
                # institutional @isft.uz address, so the domain routes them
                # here and limits this IdP to asserting isft.uz emails.
                org_domains=["isft.uz"],
                org_name="International School of Finance Technology and Science",
                org_alias="ISFT",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-isft-oidc-full-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="name",
            identity_provider_alias=isft_oidc_identity_provider.alias,
            user_attribute="fullName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-isft-oidc-first-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="given_name",
            identity_provider_alias=isft_oidc_identity_provider.alias,
            user_attribute="firstName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-isft-oidc-last-name-attribute",
            realm=ol_apps_realm.id,
            claim_name="family_name",
            identity_provider_alias=isft_oidc_identity_provider.alias,
            user_attribute="lastName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        # ISFT ORG [END]
        onboard_saml_org(
            SamlIdpConfig(
                idp_alias="IGOT",
                idp_display_name="iGOT Karmayogi Bharat",
                # IGOT supplied its UAT realm's descriptor; copied 2026-12-07.
                org_saml_metadata_url="https://portal.uat.karmayogibharat.net/auth/realms/sunbird/protocol/saml/descriptor",
                org_saml_metadata_xml=_saved_idp_metadata("igot_metadata.xml"),
                # Every learner's email is <uuid>@karmayogi.com, so it is a
                # stable identifier.
                principal_type="ATTRIBUTE",
                principal_attribute="email",
                keycloak_url=keycloak_url,
                realm_id=ol_apps_realm.id,
                first_login_flow=ol_first_login_flow,
                resource_options=resource_options,
                # IGOT keeps no separate first and last name, only fullName.
                attribute_name_map={
                    "email": "email",
                    "fullName": "fullName",
                },
                mapper_extra_config={
                    attr: {"attribute.name.format": "ATTRIBUTE_FORMAT_BASIC"}
                    for attr in ("email", "fullName")
                },
                # The IdP's metadata sets WantAuthnRequestsSigned="true".
                want_authn_requests_signed=True,
                # Keycloak IdPs sign only the response by default; IGOT has
                # to turn on "Sign assertions" on its client for us.
                want_assertions_signed=True,
            ),
            org=OrgConfig(
                org_domains=["karmayogi.com"],
                org_name="iGOT Karmayogi Bharat",
                org_alias="IGOT",
                learn_domain=mitlearn_domain,
                realm_id=ol_apps_realm.id,
                resource_options=resource_options,
            ),
        )

    # B2B Organizations [END]

    if stack_info.env_suffix in ["ci", "qa"]:
        # OL-DEV-FAKE-TOUCHSTONE [START] # noqa: ERA001
        ol_apps_dev_fake_touchstone_ci_identity_provider = (
            keycloak.saml.IdentityProvider(
                "fake-touchstone",
                realm=ol_apps_realm.id,
                alias="fake-touchstone",
                display_name="Fake Touchstone",
                entity_id=f"{keycloak_url}/realms/olapps",
                name_id_policy_format="Unspecified",
                force_authn=False,
                post_binding_response=True,
                post_binding_authn_request=True,
                principal_type="SUBJECT",
                single_sign_on_service_url=keycloak_realm_config.get(
                    "fake_touchstone_single_sign_on_service_url"
                ),
                trust_email=True,
                validate_signature=True,
                signing_certificate=keycloak_realm_config.get(
                    "fake_touchstone_sig_cert"
                ),
                want_assertions_encrypted=True,
                want_assertions_signed=True,
                opts=resource_options,
                first_broker_login_flow_alias=ol_first_login_flow.alias,
                hide_on_login_page=False,
                gui_order="60",
            )
        )
        (
            keycloak.AttributeImporterIdentityProviderMapper(
                f"map-fake-touchstone-{stack_info.env_suffix}-saml-email-attribute",
                realm=ol_apps_realm.id,
                attribute_name="email",
                identity_provider_alias=ol_apps_dev_fake_touchstone_ci_identity_provider.alias,
                user_attribute="email",
                extra_config={
                    "syncMode": "INHERIT",
                },
                opts=resource_options,
            ),
        )
        (
            keycloak.AttributeImporterIdentityProviderMapper(
                f"map-fake-touchstone-{stack_info.env_suffix}-saml-last-name-attribute",
                realm=ol_apps_realm.id,
                attribute_name="sn",
                identity_provider_alias=ol_apps_dev_fake_touchstone_ci_identity_provider.alias,
                user_attribute="lastName",
                extra_config={
                    "syncMode": "INHERIT",
                },
                opts=resource_options,
            ),
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            f"map-fake-touchstone-{stack_info.env_suffix}-saml-first-name-attribute",
            realm=ol_apps_realm.id,
            attribute_name="givenName",
            identity_provider_alias=ol_apps_dev_fake_touchstone_ci_identity_provider.alias,
            user_attribute="firstName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        # OL-DEV-FAKE-TOUCHSTONE [END] # noqa: ERA001
        # OKTA-DEV [START] # noqa: ERA001
        ol_apps_okta_saml_identity_provider = keycloak.saml.IdentityProvider(
            "okta-test",
            realm=ol_apps_realm.id,
            alias="okta-test",
            display_name="Okta test",
            post_binding_logout=False,
            post_binding_response=True,
            backchannel_supported=False,
            entity_id=f"{keycloak_url}/realms/olapps",
            authn_context_comparison_type="exact",
            sync_mode="IMPORT",
            single_sign_on_service_url=keycloak_realm_config.get(
                "okta_single_sign_on_service_url"
            ),
            want_assertions_signed=False,
            gui_order="50",
            validate_signature=False,
            hide_on_login_page=False,
            signing_certificate=keycloak_realm_config.get("okta_sig_cert"),
            name_id_policy_format="Email",
            want_assertions_encrypted=False,
            post_binding_authn_request=True,
            force_authn=False,
            principal_type="SUBJECT",
            first_broker_login_flow_alias=ol_first_login_flow.alias,
            opts=resource_options,
        )
        (
            keycloak.AttributeImporterIdentityProviderMapper(
                "map-okta-email-attribute",
                realm=ol_apps_realm.id,
                attribute_name="email",
                identity_provider_alias=ol_apps_okta_saml_identity_provider.alias,
                user_attribute="email",
                extra_config={
                    "syncMode": "INHERIT",
                },
                opts=resource_options,
            ),
        )
        (
            keycloak.AttributeImporterIdentityProviderMapper(
                "map-okta-last-name-attribute",
                realm=ol_apps_realm.id,
                attribute_name="lastName",
                identity_provider_alias=ol_apps_okta_saml_identity_provider.alias,
                user_attribute="lastName",
                extra_config={
                    "syncMode": "INHERIT",
                },
                opts=resource_options,
            ),
        )
        keycloak.AttributeImporterIdentityProviderMapper(
            "map-okta-first-name-attribute",
            realm=ol_apps_realm.id,
            attribute_name="firstName",
            identity_provider_alias=ol_apps_okta_saml_identity_provider.alias,
            user_attribute="firstName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        )
        # OKTA-DEV [END] # noqa: ERA001

    return ol_apps_realm, olapps_clients
