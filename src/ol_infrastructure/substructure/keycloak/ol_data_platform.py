"""Keycloak realm definition for the OL Data Platform."""

import json
from collections.abc import Callable

import pulumi_keycloak as keycloak
import pulumi_vault as vault
from pulumi import Config, InvokeOptions, Output, ResourceOptions
from pulumi_aws import iam

from ol_infrastructure.substructure.keycloak.access_forge import (
    create_access_forge_client,
)
from ol_infrastructure.substructure.keycloak.client_policies import (
    ADMIN_API_SCOPE_NAME,
    MANAGED_CLIENT_ARGS,
    PKCE_REQUIRED_CLIENT_ARGS,
    REALM_DEFAULT_OPTIONAL_SCOPES,
    create_client_policies,
)
from ol_infrastructure.substructure.keycloak.org_flows import (
    create_staff_organizations,
)
from ol_infrastructure.substructure.keycloak.passkey_flow import (
    create_passkey_browser_flow,
)
from ol_infrastructure.substructure.keycloak.realm_events import create_realm_events
from ol_infrastructure.substructure.keycloak.ses_smtp import (
    SES_SMTP_HOST,
    STAFF_REALM_SENDER,
)

# StarRocks forwards the user's ID token to the Iceberg REST catalog under
# iceberg.catalog.security=JWT and never refreshes it, and Keycloak expires the ID
# token with the access token. At the realm default of 5m every catalog call fails
# about five minutes into a session. See
# docs/plans/gravitino-keycloak-integration-spec.md D3.
STARROCKS_TOKEN_LIFESPAN_SECONDS = 3600

# eduPersonPrincipalName, e.g. "tmacey@mit.edu".
TOUCHSTONE_EPPN_ATTRIBUTE = "urn:oid:1.3.6.1.4.1.5923.1.1.1.6"
# Shared realm roles whose holders also get the same client role on
# ol-starrocks-client. ol_instructor and ol_researcher are left out.
# ol_instructor: instructors read course data through Superset under instructor
# RLS, and the StarRocks role holds no grants. ol_researcher: access will come
# from dbt-level grants.
STARROCKS_SHARED_REALM_ROLES = frozenset(
    {
        "ol_platform_admin",
        "ol_data_engineer",
        "ol_data_analyst",
        "ol_business_analyst",
        "ol_commerce_operations",
        "ol_learner_support",
    }
)
# The OpenMetadata role each realm role grants. Each value is a client role on
# ol-open_metadata-client, sent in the `roles` claim that OpenMetadata reads at
# login (authorizer useRolesFromProvider). Each name must be an OpenMetadata
# Role, and the claim replaces the roles the user had. The custom roles are
# defined in substructure/open_metadata's access_control.py. The claim is read
# only at login, so the team-keycloak-sync job there also resets every user's
# roles to this mapping each hour. It reads realm roles (client roles would need
# view-clients, which exposes every client secret), so a client role of
# ol-open_metadata-client granted outside these composites is taken away each
# hour until the next login. No realm role maps to "Admin": that job
# clears isAdmin on anyone outside adminPrincipals, so admins come only from
# initialAdmins in applications/open_metadata, and
# ol-platform-admin gets DataEngineer (stewardship comes from the data-platform
# team). ol-instructor is left out. That is not no access: instructors can
# still log in, and like every user they hold DataConsumer through the realm's
# default roles and inherit it from the Organization team.
OPEN_METADATA_ROLE_BY_REALM_ROLE = {
    "ol-platform-admin": "DataEngineer",
    "ol-data-engineer": "DataEngineer",
    "ol-researcher": "DataContributor",
    "ol-data-analyst": "DataConsumer",
    "ol-business-analyst": "DataConsumer",
}
# The OpenMetadata role every user holds through the realm's default roles, and
# the default composite that carries it (Keycloak names it
# default-roles-<realm>). The role reconciler in substructure/open_metadata reads
# effective realm roles, so it maps this composite like the roles above.
OPEN_METADATA_DEFAULT_ROLE = "DataConsumer"
REALM_DEFAULT_ROLES = "default-roles-ol-data-platform"
# The composites of default-roles-<realm> in a realm Keycloak creates.
KEYCLOAK_STOCK_DEFAULT_ROLES = (
    "offline_access",
    "uma_authorization",
    "account/view-profile",
    "account/manage-account",
)


def _starrocks_username_mapper(
    resource_prefix: str,
    realm_id: Output[str],
    client_id: Output[str],
    opts: ResourceOptions,
) -> keycloak.openid.UserPropertyProtocolMapper:
    """Put the Keycloak user id in the client's ``starrocks_username`` claim.

    StarRocks' security integrations and Gravitino name a user by this claim
    (``principal_field``), and the StarRocks group sync and Gravitino reconciler
    write the same value. The user id exists for every account however it logs
    in (Touchstone or passkey), nobody can edit it, and StarRocks accepts it as a
    user name. ``preferred_username`` is an email address, which StarRocks
    refuses, and the old ``saml_uid`` attribute was written only by Touchstone
    logins.
    """
    return keycloak.openid.UserPropertyProtocolMapper(
        f"{resource_prefix}-user-id-mapper",
        name="starrocks-username-user-id",
        realm_id=realm_id,
        client_id=client_id,
        user_property="id",
        claim_name="starrocks_username",
        add_to_id_token=True,
        add_to_access_token=True,
        add_to_userinfo=True,
        opts=opts,
    )


def _starrocks_role_keys_mapper(
    resource_prefix: str,
    realm_id: Output[str],
    client_id: Output[str],
    opts: ResourceOptions,
) -> keycloak.openid.UserClientRoleProtocolMapper:
    """Put the user's ol-starrocks-client roles in the client's ``role_keys`` claim.

    Gravitino reads a user's groups from this claim, and the groups carry the
    governance role names. ``multivalued=True`` matters: Gravitino drops a
    claim that is not a list without saying so.
    """
    return keycloak.openid.UserClientRoleProtocolMapper(
        f"{resource_prefix}-role-keys-mapper",
        claim_name="role_keys",
        realm_id=realm_id,
        add_to_access_token=True,
        add_to_id_token=True,
        add_to_userinfo=True,
        claim_value_type="String",
        client_id=client_id,
        client_id_for_role_mappings="ol-starrocks-client",
        multivalued=True,
        name="starrocks-role-keys",
        opts=opts,
    )


def _openmetadata_roles_mapper(
    resource_prefix: str,
    realm_id: Output[str],
    client_id: Output[str],
    opts: ResourceOptions,
    *,
    add_to_userinfo: bool,
) -> keycloak.openid.UserClientRoleProtocolMapper:
    """Add the user's ol-open_metadata-client roles to the client's tokens."""
    return keycloak.openid.UserClientRoleProtocolMapper(
        f"{resource_prefix}-openmetadata-roles-mapper",
        realm_id=realm_id,
        client_id=client_id,
        name="openmetadata-roles",
        claim_name="roles",
        claim_value_type="String",
        client_id_for_role_mappings="ol-open_metadata-client",
        multivalued=True,
        add_to_id_token=True,
        add_to_access_token=True,
        add_to_userinfo=add_to_userinfo,
        opts=opts,
    )


def _openmetadata_api_mappers(
    resource_prefix: str,
    realm_id: Output[str],
    client_id: Output[str],
    audience: Output[str],
    opts: ResourceOptions,
) -> None:
    """Let the client's ID token be used on OpenMetadata's API as the user.

    OpenMetadata takes a Keycloak token only if its audience names
    ol-open_metadata-client, and reads the user's roles from its `roles` claim,
    taking a missing claim as no roles. So no token should have the audience
    without the claim. Only the ID token gets the audience here, but the claim
    goes in both: Keycloak's default `roles` scope already puts the audience in
    the access token of anyone with an ol-open_metadata-client role.
    """
    roles_mapper = _openmetadata_roles_mapper(
        resource_prefix, realm_id, client_id, opts, add_to_userinfo=False
    )
    keycloak.openid.AudienceProtocolMapper(
        f"{resource_prefix}-openmetadata-audience-mapper",
        realm_id=realm_id,
        client_id=client_id,
        name="openmetadata-audience",
        included_client_audience=audience,
        add_to_id_token=True,
        add_to_access_token=False,
        opts=opts.merge(ResourceOptions(depends_on=[roles_mapper])),
    )


def _gravitino_audience_mapper(
    resource_prefix: str,
    realm_id: Output[str],
    client_id: Output[str],
    audience: Output[str],
    opts: ResourceOptions,
) -> keycloak.openid.AudienceProtocolMapper:
    """Add the Gravitino catalog's audience to both of the client's tokens.

    Gravitino accepts exactly one serviceAudience, so every client whose tokens
    reach it has to carry the same aud value. StarRocks forwards whichever token
    the user logged in with: the ID token on the mysql client-plugin path, an
    access token for service accounts and APISIX. Keycloak appends rather than
    replaces aud, and StarRocks checks aud by containment, so existing StarRocks
    logins are unaffected.
    """
    return keycloak.openid.AudienceProtocolMapper(
        f"{resource_prefix}-gravitino-audience-mapper",
        realm_id=realm_id,
        client_id=client_id,
        name="gravitino-audience",
        included_client_audience=audience,
        add_to_id_token=True,
        add_to_access_token=True,
        opts=opts,
    )


def create_ol_data_platform_realm(  # noqa: C901, PLR0912, PLR0913, PLR0915
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    env_name: str,
    stack_info,
    ses_smtp_key: iam.AccessKey,
    mit_touchstone_cert: str,
    session_secret_for: Callable[[str], str],
    fetch_realm_public_key_partial,
    *,
    openmetadata_clients_enabled: bool,
):
    """Create the OL Data Platform realm and all of its resources."""
    resource_options = ResourceOptions(provider=keycloak_provider)
    keycloak_realm_config = Config("keycloak_realm")
    if stack_info.env_suffix == "production":
        derived_relying_party_id = "sso.ol.mit.edu"
    else:
        derived_relying_party_id = f"sso-{stack_info.env_suffix}.ol.mit.edu"
    ol_data_platform_realm = keycloak.Realm(
        "ol-data-platform",
        access_code_lifespan="30m",
        access_code_lifespan_user_action="15m",
        attributes={
            "business_unit": f"operations-{env_name}",
        },
        display_name="OL Data",
        display_name_html="<b>OL Data</b>",
        enabled=True,
        account_theme="keycloak.v3",
        admin_theme="keycloak.v2",
        login_theme="keycloak.v2",
        email_theme="ol-data-platform",
        registration_email_as_username=True,
        login_with_email_allowed=True,
        duplicate_emails_allowed=False,
        realm="ol-data-platform",
        reset_password_allowed=False,
        verify_email=False,
        web_authn_passwordless_policy={
            "relying_party_entity_name": f"mit-ol-sso-{stack_info.env_suffix}",
            "relying_party_id": derived_relying_party_id,
            "require_resident_key": "Yes",
            "user_verification_requirement": "required",
        },
        password_policy=(  # noqa: S106 # pragma: allowlist secret
            "length(12) and upperCase(1) and lowerCase(1) and digits(1) and "
            "specialChars(1) and notUsername and notEmail and passwordHistory(5) "
            "and forceExpiredPasswordChange(120)"
        ),
        registration_allowed=False,
        security_defenses=keycloak.RealmSecurityDefensesArgs(
            brute_force_detection=keycloak.RealmSecurityDefensesBruteForceDetectionArgs(
                failure_reset_time_seconds=43200,
                max_failure_wait_seconds=900,
                max_login_failures=10,
                minimum_quick_login_wait_seconds=60,
                permanent_lockout=False,
                quick_login_check_milli_seconds=1000,
                wait_increment_seconds=60,
            ),
            headers=keycloak.RealmSecurityDefensesHeadersArgs(
                content_security_policy=(
                    "frame-src 'self'; frame-ancestors 'self'; object-src 'none';"
                ),
                content_security_policy_report_only="",
                strict_transport_security="max-age=31536000; includeSubDomains",
                x_content_type_options="nosniff",
                x_frame_options="DENY",
                x_robots_tag="none",
                x_xss_protection="1; mode=block",
            ),
        ),
        smtp_server=keycloak.RealmSmtpServerArgs(
            auth=keycloak.RealmSmtpServerAuthArgs(
                password=ses_smtp_key.ses_smtp_password_v4,
                username=ses_smtp_key.id,
            ),
            from_=STAFF_REALM_SENDER,
            from_display_name="Identity - OL Data",
            host=SES_SMTP_HOST,
            port="587",
            reply_to="odl-devops@mit.edu",
            reply_to_display_name="Identity - OL Data",
            starttls=True,
        ),
        ssl_required="external",
        offline_session_idle_timeout="168h",
        organizations_enabled=True,
        # Fine-grained admin permissions v2, which openmetadata_team_sync.py
        # uses to grant its service account membership of named groups only.
        # Keycloak 26.8.3 still tests realm-management roles before any
        # permission, with two exceptions: mapping a realm-management role then
        # needs realm-admin (RolePermissionsV2.canMapRealmAdminRole), and
        # listing clients no longer filters by view-clients
        # (ClientsResource.getClientModels).
        admin_permissions_enabled=True,
        sso_session_idle_timeout="2h",
        sso_session_max_lifespan="24h",
        opts=resource_options,
    )

    staff_organizations = create_staff_organizations(
        "ol-data-platform",
        {"MIT": "mit.edu"},
        resource_options.merge(ResourceOptions(depends_on=[ol_data_platform_realm])),
    )

    create_realm_events(
        "ol-data-platform-realm-events",
        realm_id=ol_data_platform_realm.realm,
    )

    # RealmUserProfile replaces the whole profile, so the four attributes
    # and the group restate Keycloak's keycloak-default-user-profile.json.
    _user_and_admin = keycloak.RealmUserProfileAttributePermissionsArgs(
        views=["admin", "user"], edits=["admin", "user"]
    )
    keycloak.RealmUserProfile(
        "ol-data-platform-user-profile",
        realm_id=ol_data_platform_realm.realm,
        attributes=[
            keycloak.RealmUserProfileAttributeArgs(
                name="username",
                display_name="${username}",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length", config={"min": "3", "max": "255"}
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="username-prohibited-characters", config={}
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="up-username-not-idn-homograph", config={}
                    ),
                ],
                permissions=_user_and_admin,
            ),
            keycloak.RealmUserProfileAttributeArgs(
                name="email",
                display_name="${email}",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="email", config={}
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length", config={"max": "255"}
                    ),
                ],
                required_for_roles=["user"],
                permissions=_user_and_admin,
            ),
            *(
                keycloak.RealmUserProfileAttributeArgs(
                    name=name,
                    display_name=f"${{{name}}}",
                    validators=[
                        keycloak.RealmUserProfileAttributeValidatorArgs(
                            name="length", config={"max": "255"}
                        ),
                        keycloak.RealmUserProfileAttributeValidatorArgs(
                            name="person-name-prohibited-characters", config={}
                        ),
                    ],
                    required_for_roles=["user"],
                    permissions=_user_and_admin,
                )
                for name in ("firstName", "lastName")
            ),
        ],
        groups=[
            keycloak.RealmUserProfileGroupArgs(
                name="user-metadata",
                display_header="User metadata",
                display_description="Attributes, which refer to user metadata",
            )
        ],
        opts=resource_options,
    )

    keycloak.RequiredAction(
        "ol-data-verify-email",
        realm_id=ol_data_platform_realm.realm,
        alias="VERIFY_EMAIL",
        default_action=False,
        enabled=False,
        opts=resource_options,
    )

    create_client_policies(
        ol_data_platform_realm.id, "ol-data-platform", resource_options
    )

    # SUPERSET [START] # noqa: ERA001
    ol_data_platform_superset_client = keycloak.openid.Client(
        "ol-data-platform-superset-client",
        name="ol-data-platform-superset-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-superset-client",
        client_secret=keycloak_realm_config.get(
            "ol-data-platform-superset-client-secret"
        ),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=keycloak_realm_config.get_object(
            "ol-data-platform-superset-redirect-uris"
        ),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    ol_data_platform_superset_client_roles = (
        keycloak_realm_config.get_object("ol-data-platform-superset-client-roles") or []
    )
    ol_data_platform_superset_client_role_refs = {}
    for role in ol_data_platform_superset_client_roles:
        role_ref = keycloak.Role(
            f"ol-data-platform-superset-client-{role}",
            name=role,
            realm_id=ol_data_platform_realm.id,
            client_id=ol_data_platform_superset_client.id,
            opts=resource_options,
        )
        ol_data_platform_superset_client_role_refs[role] = role_ref

    vault.generic.Secret(
        "ol-data-platform-superset-client-vault-oidc-credentials",
        path="secret-operations/sso/superset",
        data_json=Output.all(
            url=ol_data_platform_superset_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=ol_data_platform_superset_client.client_id,
            client_secret=ol_data_platform_superset_client.client_secret,
            realm_id=ol_data_platform_superset_client.realm_id,
            realm_name="ol-data-platform",
            realm_public_key=ol_data_platform_superset_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )

    realm_mgmt_client = keycloak.openid.get_client(
        realm_id="ol-data-platform",
        client_id="realm-management",
        opts=InvokeOptions(provider=keycloak_provider),
    )

    # Grant the service account the ol_platform_admin Superset client role so that
    # client_credentials JWTs include it in the role_keys claim (via the
    # UserClientRoleProtocolMapper on the ol_roles scope). Superset's
    # CustomSsoSecurityManager.load_user_jwt syncs roles from role_keys on every
    # JWT request, which maps ol_platform_admin → Admin via AUTH_ROLES_MAPPING.
    if "ol_platform_admin" in ol_data_platform_superset_client_role_refs:
        keycloak.openid.ClientServiceAccountRole(
            "ol-superset-service-account-platform-admin",
            realm_id=ol_data_platform_realm.id,
            service_account_user_id=ol_data_platform_superset_client.service_account_user_id,
            client_id=ol_data_platform_superset_client.id,
            role="ol_platform_admin",
            opts=resource_options.merge(
                ResourceOptions(
                    depends_on=[
                        ol_data_platform_superset_client_role_refs["ol_platform_admin"]
                    ]
                )
            ),
        )

    # Create public client for CLI/interactive OAuth flows (no client secret needed)
    # This allows tools like superset-sup to use browser-based auth without secrets
    ol_data_platform_superset_cli_client = keycloak.openid.Client(
        "ol-data-platform-superset-cli-client",
        name="ol-data-platform-superset-cli-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-superset-cli",
        enabled=True,
        access_type="PUBLIC",  # Public client - no secret required
        standard_flow_enabled=True,  # Authorization code flow
        service_accounts_enabled=False,
        **PKCE_REQUIRED_CLIENT_ARGS,
        # superset-sup listens on this fixed port. A loopback redirect has to
        # match exactly, so there is no wildcard-port entry.
        valid_redirect_uris=["http://localhost:8080/callback"],
        web_origins=["http://localhost:8080"],
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    ol_data_platform_role_keys_openid_client_scope = keycloak.openid.ClientScope(
        "ol-data-platform-role-keys-openid-client-scope",
        realm_id=ol_data_platform_realm.id,
        name="ol_roles",
        description="Scope will map a user's group memberships to a claim",
        include_in_token_scope=True,
        opts=resource_options,
    )

    keycloak.openid.UserClientRoleProtocolMapper(
        "ol-data-platform-role-keys-openid-client-scope-mapper",
        claim_name="role_keys",
        realm_id=ol_data_platform_realm.id,
        add_to_access_token=True,
        add_to_id_token=True,
        add_to_userinfo=True,
        claim_value_type="String",
        client_id_for_role_mappings="ol-superset-client",
        client_scope_id=ol_data_platform_role_keys_openid_client_scope.id,
        multivalued=True,
        name="role_keys",
        opts=resource_options,
    )

    # The realm public key signs every client's tokens, so Superset's JWT auth
    # (JWT_DECODE_AUDIENCE=ol-superset-client) needs its own client id in the
    # `aud` claim to distinguish its tokens from those minted for other realm
    # clients. Keycloak omits the client from `aud` by default, so add it
    # explicitly for all tokens issued through this client, including the
    # service-account client_credentials token used for API access.
    # See https://issues.redhat.com/browse/KEYCLOAK-6638
    keycloak.openid.AudienceProtocolMapper(
        "ol-data-platform-superset-audience-mapper",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_superset_client.id,
        name="audience",
        included_client_audience=ol_data_platform_superset_client.client_id,
        add_to_id_token=True,
        add_to_access_token=True,
        opts=resource_options,
    )

    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-superset-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_superset_client.id,
        default_scopes=[
            "acr",
            "basic",
            "email",
            "ol_roles",
            "profile",
            "roles",
            "web-origins",
        ],
        opts=resource_options,
    )
    # No kc-admin-api: Superset never calls the Keycloak Admin API.
    keycloak.openid.ClientOptionalScopes(
        "ol-data-platform-superset-client-optional-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_superset_client.id,
        optional_scopes=REALM_DEFAULT_OPTIONAL_SCOPES,
        opts=resource_options,
    )

    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-superset-cli-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_superset_cli_client.id,
        default_scopes=[
            "acr",
            "basic",
            "email",
            "ol_roles",
            "profile",
            "roles",
            "web-origins",
        ],
        opts=resource_options,
    )

    # SUPERSET [END] # noqa: ERA001

    # OPENMETADATA [START] # noqa: ERA001
    ol_data_platform_openmetadata_client = keycloak.openid.Client(
        "ol-data-platform-openmetadata-client",
        name="ol-data-platform-openmetadata-client",
        realm_id="ol-data-platform",
        client_id="ol-open_metadata-client",
        client_secret=keycloak_realm_config.get(
            "ol-data-platform-openmetadata-client-secret"
        ),
        enabled=openmetadata_clients_enabled,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=keycloak_realm_config.get_object(
            "ol-data-platform-openmetadata-redirect-uris"
        ),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    ol_data_platform_openmetadata_client_role_refs = {
        role: keycloak.Role(
            f"ol-data-platform-openmetadata-client-{role}",
            name=role,
            realm_id=ol_data_platform_realm.id,
            client_id=ol_data_platform_openmetadata_client.id,
            opts=resource_options,
        )
        for role in sorted(set(OPEN_METADATA_ROLE_BY_REALM_ROLE.values()))
    }
    # OpenMetadata reads a top-level `roles` claim from the ID token it gets at
    # the login callback (AuthenticationCodeFlowHandler.syncRolesFromProvider),
    # and from the access token when a provider token is presented directly
    # (JwtFilter). Keycloak omits the claim for a user with none of these
    # client roles, and OpenMetadata reads that as no roles and removes theirs,
    # which is why every user holds DataConsumer (below). Team membership is not
    # part of this claim.
    _openmetadata_roles_mapper(
        "ol-data-platform",
        ol_data_platform_realm.id,
        ol_data_platform_openmetadata_client.id,
        resource_options,
        add_to_userinfo=True,
    )
    # Every user holds DataConsumer through the realm's default roles, so the
    # claim is never omitted and losing a realm role takes its OpenMetadata
    # role away at the next login. It changes no one's access, because every
    # user already inherits DataConsumer from the Organization team.
    # This resource owns the realm's whole default-role list, so it repeats
    # Keycloak's stock defaults.
    keycloak.DefaultRoles(
        "ol-data-platform-default-roles",
        realm_id=ol_data_platform_realm.id,
        default_roles=[
            *KEYCLOAK_STOCK_DEFAULT_ROLES,
            Output.concat(
                ol_data_platform_openmetadata_client.client_id,
                "/",
                ol_data_platform_openmetadata_client_role_refs[
                    OPEN_METADATA_DEFAULT_ROLE
                ].name,
            ),
        ],
        opts=resource_options,
    )
    vault.generic.Secret(
        "ol-data-platform-openmetadata-client-vault-oidc-credentials",
        path="secret-operations/sso/open_metadata",
        data_json=Output.all(
            url=ol_data_platform_openmetadata_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=ol_data_platform_openmetadata_client.client_id,
            client_secret=ol_data_platform_openmetadata_client.client_secret,
            realm_id=ol_data_platform_openmetadata_client.realm_id,
            realm_name="ol-data-platform",
            realm_public_key=ol_data_platform_openmetadata_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )
    # OPENMETADATA [END] # noqa: ERA001

    # STARROCKS [START] # noqa: ERA001
    ol_data_platform_starrocks_redirect_uris = (
        keycloak_realm_config.get_object("ol-data-platform-starrocks-redirect-uris")
        or []
    )
    ol_data_platform_starrocks_client = keycloak.openid.Client(
        "ol-data-platform-starrocks-client",
        name="ol-data-platform-starrocks-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-starrocks-client",
        client_secret=keycloak_realm_config.get(
            "ol-data-platform-starrocks-client-secret"
        ),
        enabled=True,
        access_type="CONFIDENTIAL",
        # Standard flow for browser-based auth, service accounts for API access
        standard_flow_enabled=bool(ol_data_platform_starrocks_redirect_uris),
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        valid_redirect_uris=ol_data_platform_starrocks_redirect_uris,
        access_token_lifespan=str(STARROCKS_TOKEN_LIFESPAN_SECONDS),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    ol_data_platform_starrocks_client_roles = (
        keycloak_realm_config.get_object("ol-data-platform-starrocks-client-roles")
        or []
    )
    ol_data_platform_starrocks_client_role_refs = {}
    for role in ol_data_platform_starrocks_client_roles:
        role_ref = keycloak.Role(
            f"ol-data-platform-starrocks-client-{role}",
            name=role,
            realm_id=ol_data_platform_realm.id,
            client_id=ol_data_platform_starrocks_client.id,
            opts=resource_options,
        )
        ol_data_platform_starrocks_client_role_refs[role] = role_ref

    # Realm roles are what people get assigned. Each one is a composite of the
    # matching client role on ol-superset-client, for the roles in
    # STARROCKS_SHARED_REALM_ROLES on ol-starrocks-client, and of its
    # OpenMetadata role from OPEN_METADATA_ROLE_BY_REALM_ROLE, so one assignment
    # gives a person that role in each. They are created here, after the
    # clients, because composite_roles needs every set of client role ids. A
    # stack with no StarRocks client roles configured (CI) gets no StarRocks
    # composites.
    realm_roles: dict[str, keycloak.Role] = {}
    for resource_name, realm_role, client_role, description in (
        (
            "ol-platform-admin-role",
            "ol-platform-admin",
            "ol_platform_admin",
            "Full administrative access to all data and platform resources - "
            "maps to superset_admin",
        ),
        (
            "ol-researcher-role",
            "ol-researcher",
            "ol_researcher",
            "Research role with ML capabilities and broad data access - "
            "maps to superset_researcher",
        ),
        (
            "ol-data-engineer-role",
            "ol-data-engineer",
            "ol_data_engineer",
            "Data engineering role with limited production access - "
            "maps to superset_alpha",
        ),
        (
            "ol-data-analyst-role",
            "ol-data-analyst",
            "ol_data_analyst",
            "Data analyst role with read-only access to production data - "
            "maps to superset_gamma",
        ),
        (
            "ol-instructor",
            "ol-instructor",
            "ol_instructor",
            "Instructor role with limited access to educational data",
        ),
        (
            "ol-business-analyst",
            "ol-business-analyst",
            "ol_business_analyst",
            "Business analyst role similar to existing business_intelligence "
            "and finance roles",
        ),
        (
            "ol-commerce-operations",
            "ol-commerce-operations",
            "ol_commerce_operations",
            "Customer service and finance: order and payment lookups. Reads the "
            "orders tables only; held alongside a general role for anything else",
        ),
        (
            "ol-learner-support",
            "ol-learner-support",
            "ol_learner_support",
            "Support staff: learner lookups by email or name. Reads the learner "
            "lookup table only; held alongside a general role for anything else",
        ),
    ):
        realm_roles[realm_role] = keycloak.Role(
            resource_name,
            realm_id=ol_data_platform_realm.id,
            name=realm_role,
            description=description,
            composite_roles=[
                ol_data_platform_superset_client_role_refs[client_role].id,
                *(
                    [ol_data_platform_starrocks_client_role_refs[client_role].id]
                    if ol_data_platform_starrocks_client_role_refs
                    and client_role in STARROCKS_SHARED_REALM_ROLES
                    else []
                ),
                *(
                    [
                        ol_data_platform_openmetadata_client_role_refs[
                            OPEN_METADATA_ROLE_BY_REALM_ROLE[realm_role]
                        ].id
                    ]
                    if realm_role in OPEN_METADATA_ROLE_BY_REALM_ROLE
                    else []
                ),
            ],
            opts=resource_options,
        )

    create_access_forge_client(
        keycloak_provider,
        ol_data_platform_realm,
        realm_management_client_id=realm_mgmt_client.id,
        realm_roles=realm_roles,
        organizations=staff_organizations,
    )

    vault.generic.Secret(
        "ol-data-platform-starrocks-client-vault-oidc-credentials",
        path="secret-operations/sso/starrocks",
        data_json=Output.all(
            url=ol_data_platform_starrocks_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=ol_data_platform_starrocks_client.client_id,
            client_secret=ol_data_platform_starrocks_client.client_secret,
            realm_id=ol_data_platform_starrocks_client.realm_id,
            realm_name="ol-data-platform",
            realm_public_key=ol_data_platform_starrocks_client.realm_id.apply(
                fetch_realm_public_key_partial
            ),
        ).apply(json.dumps),
    )

    # Provision service account with necessary roles for API operations
    # This enables users calling the StarRocks SQL API to have their tokens validated
    # and user details looked up via Keycloak admin API
    for resource_name, role in [
        ("ol-starrocks-service-account-view-realm", "view-realm"),
        ("ol-starrocks-service-account-view-users", "view-users"),
        ("ol-starrocks-service-account-view-clients", "view-clients"),
    ]:
        keycloak.openid.ClientServiceAccountRole(
            resource_name,
            realm_id=ol_data_platform_realm.id,
            service_account_user_id=ol_data_platform_starrocks_client.service_account_user_id,
            client_id=realm_mgmt_client.id,
            role=role,
            opts=resource_options,
        )

    # StarRocks-only realm roles, for someone who should have a StarRocks role
    # without the matching Superset one. The shared ol-* realm roles above are
    # the normal way to grant access.
    if "ol_platform_admin" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-platform-admin-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-admin",
            description="StarRocks administrator with full access",
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_platform_admin"].id
            ],
            opts=resource_options,
        )

    if "ol_data_engineer" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-data-engineer-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-engineer",
            description="StarRocks data engineer with write access",
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_data_engineer"].id
            ],
            opts=resource_options,
        )

    if "ol_data_analyst" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-data-analyst-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-analyst",
            description="StarRocks data analyst with read-only access",
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_data_analyst"].id
            ],
            opts=resource_options,
        )

    if "ol_researcher" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-researcher-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-researcher",
            description=(
                "StarRocks researcher with read-only access to analytics"
                " and research data"
            ),
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_researcher"].id
            ],
            opts=resource_options,
        )

    if "ol_instructor" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-instructor-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-instructor",
            description=(
                "StarRocks instructor role; grants no StarRocks access (instructors"
                " read course data through Superset under instructor RLS)"
            ),
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_instructor"].id
            ],
            opts=resource_options,
        )

    if "ol_business_analyst" in ol_data_platform_starrocks_client_role_refs:
        keycloak.Role(
            "ol-starrocks-business-analyst-composite",
            realm_id=ol_data_platform_realm.id,
            name="ol-starrocks-business-analyst",
            description=(
                "StarRocks business analyst with read-only access to"
                " operational and gold-tier data"
            ),
            composite_roles=[
                ol_data_platform_starrocks_client_role_refs["ol_business_analyst"].id
            ],
            opts=resource_options,
        )

    # Emit StarRocks client roles as a role_keys claim in the JWT so that
    # external tooling and future StarRocks group-provider integration can
    # read the user's StarRocks role without parsing resource_access.<client>.
    keycloak.openid.UserClientRoleProtocolMapper(
        "ol-data-platform-starrocks-role-keys-mapper",
        claim_name="role_keys",
        realm_id=ol_data_platform_realm.id,
        add_to_access_token=True,
        add_to_id_token=True,
        add_to_userinfo=True,
        claim_value_type="String",
        client_id=ol_data_platform_starrocks_client.id,
        client_id_for_role_mappings="ol-starrocks-client",
        multivalued=True,
        name="starrocks-role-keys",
        opts=resource_options,
    )

    # NOTE: the shared "ol_roles" scope is intentionally NOT included here. That
    # scope carries a role_keys mapper for ol-superset-client roles; combining it
    # with the StarRocks role_keys mapper above (which maps ol-starrocks-client
    # roles to the same claim) would put two mappers on the same role_keys claim
    # for this client, and Keycloak would emit only one of them.  The dedicated
    # starrocks-role-keys mapper is a direct client mapper, so it applies without
    # needing the ol_roles scope.
    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-starrocks-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_starrocks_client.id,
        default_scopes=[
            "acr",
            "basic",
            "email",
            "profile",
            "roles",
            "web-origins",
        ],
        opts=resource_options,
    )
    # Optional for the same reason as the Superset client above.
    keycloak.openid.ClientOptionalScopes(
        "ol-data-platform-starrocks-client-optional-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_starrocks_client.id,
        optional_scopes=[*REALM_DEFAULT_OPTIONAL_SCOPES, ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )

    _starrocks_username_mapper(
        "ol-data-platform-starrocks-client",
        ol_data_platform_realm.id,
        ol_data_platform_starrocks_client.id,
        resource_options,
    )

    # Public client for CLI / developer PKCE flows (no client secret required).
    # Used by the starrocks-auth helper script to obtain access tokens for
    # interactive dbt runs and direct mysql connections without exposing the
    # confidential client secret outside of Vault.
    ol_data_platform_starrocks_cli_client = keycloak.openid.Client(
        "ol-data-platform-starrocks-cli-client",
        name="ol-data-platform-starrocks-cli-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-starrocks-cli",
        enabled=True,
        access_type="PUBLIC",
        standard_flow_enabled=True,
        service_accounts_enabled=False,
        **PKCE_REQUIRED_CLIENT_ARGS,
        # bin/starrocks-auth in ol-data-platform listens on this fixed port.
        valid_redirect_uris=["http://localhost:18080/callback"],
        web_origins=["http://localhost:18080"],
        access_token_lifespan=str(STARROCKS_TOKEN_LIFESPAN_SECONDS),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-starrocks-cli-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_starrocks_cli_client.id,
        default_scopes=[
            "acr",
            "basic",
            "email",
            "profile",
            "roles",
            "web-origins",
        ],
        opts=resource_options,
    )
    _starrocks_username_mapper(
        "ol-data-platform-starrocks-cli-client",
        ol_data_platform_realm.id,
        ol_data_platform_starrocks_cli_client.id,
        resource_options,
    )
    # The interactive PKCE path issues through ol-starrocks-cli, so without this
    # mapper role-driven policy downstream of the token (e.g. Gravitino groups)
    # matched nothing for the tokens humans actually arrive with. It projects the
    # same ol-starrocks-client roles as the confidential client's mapper.
    _starrocks_role_keys_mapper(
        "ol-data-platform-starrocks-cli",
        ol_data_platform_realm.id,
        ol_data_platform_starrocks_cli_client.id,
        resource_options,
    )
    # STARROCKS [END] # noqa: ERA001

    # GRAVITINO [START] # noqa: ERA001
    # Bootstrap credential for StarRocks' CREATE EXTERNAL CATALOG. security=JWT
    # alone cannot create the catalog: RESTSessionCatalog.initialize() runs with
    # no user session, so GET /v1/config goes out unauthenticated. This
    # credential is used at catalog init only; every per-user operation carries
    # the end user's own token. Its client id is also the catalog's audience.
    ol_data_platform_gravitino_catalog_client = keycloak.openid.Client(
        "ol-data-platform-gravitino-catalog-client",
        name="ol-data-platform-gravitino-catalog-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-gravitino-catalog",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    # Gravitino service admin, used by the reconciler that creates the metalake,
    # catalog, groups, roles and grants through the management API. Its
    # realm-management roles let it enumerate users and client roles when adding
    # users to the metalake. See gravitino-authorization-spec.md A6-A8 in
    # https://github.com/mitodl/ol-infrastructure/pull/5925
    ol_data_platform_gravitino_admin_client = keycloak.openid.Client(
        "ol-data-platform-gravitino-admin-client",
        name="ol-data-platform-gravitino-admin-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-gravitino-admin",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        **MANAGED_CLIENT_ARGS,
        service_accounts_enabled=True,
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )
    # Optional, not default: a default list would replace the scopes Gravitino
    # reads this token through (preferred_username for the principal, the
    # catalog audience), so the optional set is the one that leaves them alone.
    # The reconciler requests it with scope=kc-admin-api.
    keycloak.openid.ClientOptionalScopes(
        "ol-gravitino-admin-client-optional-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_gravitino_admin_client.id,
        optional_scopes=[*REALM_DEFAULT_OPTIONAL_SCOPES, ADMIN_API_SCOPE_NAME],
        opts=resource_options,
    )
    for resource_name, role in [
        ("ol-gravitino-admin-service-account-view-users", "view-users"),
        ("ol-gravitino-admin-service-account-view-clients", "view-clients"),
    ]:
        keycloak.openid.ClientServiceAccountRole(
            resource_name,
            realm_id=ol_data_platform_realm.id,
            service_account_user_id=ol_data_platform_gravitino_admin_client.service_account_user_id,
            client_id=realm_mgmt_client.id,
            role=role,
            opts=resource_options,
        )

    for vault_name, gravitino_client in (
        ("gravitino-catalog", ol_data_platform_gravitino_catalog_client),
        ("gravitino-admin", ol_data_platform_gravitino_admin_client),
    ):
        vault.generic.Secret(
            f"ol-data-platform-{vault_name}-client-vault-credentials",
            path=f"secret-operations/sso/{vault_name}",
            data_json=Output.all(
                url=gravitino_client.realm_id.apply(
                    lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
                ),
                client_id=gravitino_client.client_id,
                client_secret=gravitino_client.client_secret,
                realm_id=gravitino_client.realm_id,
                realm_name="ol-data-platform",
            ).apply(json.dumps),
        )

    for mapper_name, audience_client in (
        ("starrocks", ol_data_platform_starrocks_client),
        ("starrocks-cli", ol_data_platform_starrocks_cli_client),
        ("gravitino-catalog", ol_data_platform_gravitino_catalog_client),
        ("gravitino-admin", ol_data_platform_gravitino_admin_client),
    ):
        _gravitino_audience_mapper(
            f"ol-data-platform-{mapper_name}",
            ol_data_platform_realm.id,
            audience_client.id,
            ol_data_platform_gravitino_catalog_client.client_id,
            resource_options,
        )
    # GRAVITINO [END] # noqa: ERA001

    # MARIMO [START] # noqa: ERA001
    # ol-marimo-client: used only by JupyterHub GenericOAuthenticator (auth code
    # flow). oauthenticator 17.4.0 (the k8s-hub 4.4.5 image) sends S256 with
    # enable_pkce on by default. Published-notebook routes use
    # ol-marimo-app-client below.
    ol_data_platform_marimo_client = keycloak.openid.Client(
        "ol-data-platform-marimo-client",
        name="ol-data-platform-marimo-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-marimo-client",
        client_secret=keycloak_realm_config.get(
            "ol-data-platform-marimo-client-secret"
        ),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **PKCE_REQUIRED_CLIENT_ARGS,
        service_accounts_enabled=False,
        valid_redirect_uris=[
            "https://nb.data.ol.mit.edu/hub/oauth_callback",
            "https://nb-qa.data.ol.mit.edu/hub/oauth_callback",
            "https://nb-ci.data.ol.mit.edu/hub/oauth_callback",
            "https://nb.data.ol.mit.edu/*",
            "https://nb-qa.data.ol.mit.edu/*",
            "https://nb-ci.data.ol.mit.edu/*",
        ],
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    vault.generic.Secret(
        "ol-data-platform-marimo-client-vault-oidc-credentials",
        path="secret-operations/sso/marimo",
        data_json=Output.all(
            url=ol_data_platform_marimo_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=ol_data_platform_marimo_client.client_id,
            client_secret=ol_data_platform_marimo_client.client_secret,
            secret=session_secret_for("secret-operations/sso/marimo"),
            realm_id=ol_data_platform_marimo_client.realm_id,
            realm_name="ol-data-platform",
        ).apply(json.dumps),
    )

    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-marimo-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_marimo_client.id,
        # No "ol_roles": it writes role_keys from ol-superset-client roles, and
        # two mappers on one claim leave Keycloak emitting only one of them.
        # Nothing in JupyterHub reads role_keys; Gravitino does, below.
        default_scopes=[
            "acr",
            "basic",
            "email",
            "profile",
            "roles",
            "web-origins",
        ],
        opts=resource_options,
    )

    # JupyterHub keeps each user's tokens from this client, and notebooks log in
    # to StarRocks' keycloak_jwt integration with the ID token, which names the
    # user by this claim. StarRocks forwards that token to the Gravitino catalog
    # (ol_governed_lake_<env>), the one catalog the read-only governance roles
    # may read, so it also carries the claims Gravitino reads: the user's
    # ol-starrocks-client roles as role_keys, and the catalog's audience.
    _starrocks_username_mapper(
        "ol-data-platform-marimo-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_client.id,
        resource_options,
    )
    _starrocks_role_keys_mapper(
        "ol-data-platform-marimo-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_client.id,
        resource_options,
    )
    _gravitino_audience_mapper(
        "ol-data-platform-marimo-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_client.id,
        ol_data_platform_gravitino_catalog_client.client_id,
        resource_options,
    )

    # marimo's AI assistant calls OpenMetadata's MCP endpoint with the hub's ID
    # token (ol-data-platform packages/ol-notebook openmetadata_mcp.py).
    _openmetadata_api_mappers(
        "ol-data-platform-marimo-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_client.id,
        ol_data_platform_openmetadata_client.client_id,
        resource_options,
    )

    # ol-marimo-app-client: the APISIX openid-connect client for the published
    # apps host (applications/marimo_data). APISIX forwards the viewer's access
    # token to the app, which logs in to StarRocks with it as the viewer, and
    # StarRocks passes it on to Gravitino, so it carries the same StarRocks and
    # Gravitino claims as ol-marimo-client. It has none for OpenMetadata, which
    # published apps don't call.
    ol_data_platform_marimo_app_client = keycloak.openid.Client(
        "ol-data-platform-marimo-app-client",
        name="ol-data-platform-marimo-app-client",
        realm_id=ol_data_platform_realm.id,
        client_id="ol-marimo-app-client",
        client_secret=keycloak_realm_config.get(
            "ol-data-platform-marimo-app-client-secret"
        ),
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        **PKCE_REQUIRED_CLIENT_ARGS,
        service_accounts_enabled=False,
        # APISIX derives redirect_uri from the request path, so this has to be a
        # wildcard.
        valid_redirect_uris=[
            "https://apps.nb.data.ol.mit.edu/*",
            "https://apps.nb-qa.data.ol.mit.edu/*",
            "https://apps.nb-ci.data.ol.mit.edu/*",
        ],
        # The app's StarRocks connection hands Gravitino the token it logged in
        # with, as with ol-starrocks-client.
        access_token_lifespan=str(STARROCKS_TOKEN_LIFESPAN_SECONDS),
        opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
    )

    vault.generic.Secret(
        "ol-data-platform-marimo-app-client-vault-credentials",
        path="secret-operations/sso/marimo-app",
        data_json=Output.all(
            url=ol_data_platform_marimo_app_client.realm_id.apply(
                lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
            ),
            client_id=ol_data_platform_marimo_app_client.client_id,
            client_secret=ol_data_platform_marimo_app_client.client_secret,
            secret=session_secret_for("secret-operations/sso/marimo-app"),
            realm_id=ol_data_platform_marimo_app_client.realm_id,
            realm_name="ol-data-platform",
        ).apply(json.dumps),
    )

    keycloak.openid.ClientDefaultScopes(
        "ol-data-platform-marimo-app-client-default-scopes",
        realm_id=ol_data_platform_realm.id,
        client_id=ol_data_platform_marimo_app_client.id,
        # No "roles": its audience resolver would add every client the viewer
        # holds roles in to aud (ol-superset-client among them), and author code
        # in an app can read these tokens. role_keys below comes from a direct
        # client mapper and needs no scope.
        default_scopes=[
            "acr",
            "basic",
            "email",
            "profile",
            "web-origins",
        ],
        opts=resource_options,
    )
    # StarRocks' keycloak_jwt integration logs the viewer in by this claim.
    _starrocks_username_mapper(
        "ol-data-platform-marimo-app-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_app_client.id,
        resource_options,
    )
    _starrocks_role_keys_mapper(
        "ol-data-platform-marimo-app-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_app_client.id,
        resource_options,
    )
    _gravitino_audience_mapper(
        "ol-data-platform-marimo-app-client",
        ol_data_platform_realm.id,
        ol_data_platform_marimo_app_client.id,
        ol_data_platform_gravitino_catalog_client.client_id,
        resource_options,
    )
    # MARIMO [END] # noqa: ERA001

    # LABEL STUDIO [START]
    # Label Studio Community has no SSO, so the APISIX openid-connect plugin
    # gates it with this client and annotators sign in to Label Studio itself
    # behind the gateway (see the label_studio application stack).
    # Only stacks that set the redirect URIs (QA, where Label Studio deploys)
    # create the client and its Vault secret.
    ol_data_platform_label_studio_redirect_uris = keycloak_realm_config.get_object(
        "ol-data-platform-label-studio-redirect-uris"
    )
    if ol_data_platform_label_studio_redirect_uris:
        ol_data_platform_label_studio_client = keycloak.openid.Client(
            "ol-data-platform-label-studio-client",
            name="ol-data-platform-label-studio-client",
            realm_id=ol_data_platform_realm.id,
            client_id="ol-label-studio-client",
            enabled=True,
            access_type="CONFIDENTIAL",
            standard_flow_enabled=True,
            service_accounts_enabled=False,
            valid_redirect_uris=ol_data_platform_label_studio_redirect_uris,
            **MANAGED_CLIENT_ARGS,
            opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
        )
        vault.generic.Secret(
            "ol-data-platform-label-studio-client-vault-oidc-credentials",
            path="secret-operations/sso/label-studio",
            data_json=Output.all(
                url=ol_data_platform_label_studio_client.realm_id.apply(
                    lambda realm_id: f"{keycloak_url}/realms/{realm_id}"
                ),
                client_id=ol_data_platform_label_studio_client.client_id,
                client_secret=ol_data_platform_label_studio_client.client_secret,
                secret=session_secret_for("secret-operations/sso/label-studio"),
                realm_id=ol_data_platform_label_studio_client.realm_id,
                realm_name="ol-data-platform",
            ).apply(json.dumps),
        )
    # LABEL STUDIO [END]

    # OL Data Platform Realm - Authentication Flows[START]
    # OL - browser flow [START]
    ol_browser_data_platform_flow = create_passkey_browser_flow(
        ol_data_platform_realm.id,
        "ol-browser-data-platform",
        opts=resource_options,
    )
    # Bind the flow to the ol-data-platform realm for browser login.
    keycloak.authentication.Bindings(
        "ol-data-platform-browser-authentication-binding",
        realm_id=ol_data_platform_realm.id,
        browser_flow=ol_browser_data_platform_flow.alias,
        opts=resource_options,
    )
    # OL Data Platform - browser flow [END]
    # First login flow [START]

    # Does not require email verification or confirmation to connect with existing
    # account.
    ol_data_platform_touchstone_first_login_flow = keycloak.authentication.Flow(
        "ol-data-platform-touchstone-first-login-flow",
        realm_id=ol_data_platform_realm.id,
        alias="ol-data-platform-first-login-flow",
        opts=resource_options,
    )
    ol_data_platform_touchstone_first_login_flow_review_profile = (
        keycloak.authentication.Execution(
            "ol-data-platform-touchstone-first-login-flow-review-profile",
            realm_id=ol_data_platform_realm.id,
            parent_flow_alias=ol_data_platform_touchstone_first_login_flow.alias,
            authenticator="idp-review-profile",
            priority=10,
            requirement="REQUIRED",
            opts=resource_options,
        )
    )
    keycloak.authentication.ExecutionConfig(
        "ol-data-platform-touchstone-first-login-review-profile-config",
        realm_id=ol_data_platform_realm.id,
        execution_id=ol_data_platform_touchstone_first_login_flow_review_profile.id,
        alias="ol-data-platform-review-profile-config",
        config={
            "updateProfileOnFirstLogin": "missing",
        },
        opts=resource_options,
    )
    ol_data_platform_touchstone_user_creation_or_linking_subflow = keycloak.authentication.Subflow(  # noqa: E501
        "ol-data-platform-touchstone-user-creation-or-linking-subflow",
        realm_id=ol_data_platform_realm.id,
        alias="ol-data-platform-touchstone-first-broker-login-user-creation-or-linking",
        parent_flow_alias=ol_data_platform_touchstone_first_login_flow.alias,
        provider_id="basic-flow",
        priority=20,
        requirement="REQUIRED",
        opts=resource_options,
    )
    keycloak.authentication.Execution(
        "ol-data-platform-touchstone-create-user-if-unique",
        realm_id=ol_data_platform_realm.id,
        parent_flow_alias=ol_data_platform_touchstone_user_creation_or_linking_subflow.alias,
        authenticator="idp-create-user-if-unique",
        priority=30,
        requirement="ALTERNATIVE",
        opts=resource_options,
    )
    keycloak.authentication.Execution(
        "ol-data-platform-touchstone-automatically-set-existing-user",
        realm_id=ol_data_platform_realm.id,
        parent_flow_alias=ol_data_platform_touchstone_user_creation_or_linking_subflow.alias,
        authenticator="idp-auto-link",
        requirement="ALTERNATIVE",
        priority=40,
        opts=resource_options,
    )
    # OL - First login flow [END]
    # OL Data Platform Realm - Authentication Flows[END]

    # OL Data Platform - Touchstone SAML [START]
    ol_data_platform_touchstone_saml_identity_provider = keycloak.saml.IdentityProvider(
        "ol-data-platform-touchstone-idp",
        realm=ol_data_platform_realm.id,
        alias="touchstone-idp",
        display_name="MIT Touchstone",
        entity_id=f"{keycloak_url}/realms/ol-data-platform",
        name_id_policy_format="Unspecified",
        force_authn=False,
        post_binding_response=True,
        post_binding_authn_request=True,
        principal_type="ATTRIBUTE",
        principal_attribute=TOUCHSTONE_EPPN_ATTRIBUTE,
        single_sign_on_service_url="https://idp.mit.edu/idp/profile/SAML2/POST/SSO",
        trust_email=True,
        validate_signature=True,
        signing_certificate=mit_touchstone_cert,
        want_assertions_encrypted=True,
        want_assertions_signed=True,
        opts=resource_options,
        first_broker_login_flow_alias=ol_data_platform_touchstone_first_login_flow.alias,
    )
    (
        keycloak.AttributeImporterIdentityProviderMapper(
            "ol-data-platform-touchstone-saml-email-attribute",
            name="ol-data-platform-touchstone-saml-email-attribute",
            realm=ol_data_platform_realm.id,
            attribute_name="mail",
            identity_provider_alias=ol_data_platform_touchstone_saml_identity_provider.alias,
            user_attribute="email",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        ),
    )
    (
        keycloak.AttributeImporterIdentityProviderMapper(
            "ol-data-platform-touchstone-saml-last-name-attribute",
            name="ol-data-platform-touchstone-saml-last-name-attribute",
            realm=ol_data_platform_realm.id,
            attribute_name="sn",
            identity_provider_alias=ol_data_platform_touchstone_saml_identity_provider.alias,
            user_attribute="lastName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        ),
    )
    (
        keycloak.AttributeImporterIdentityProviderMapper(
            "ol-data-platform-touchstone-saml-first-name-attribute",
            name="ol-data-platform-touchstone-saml-first-name-attribute",
            realm=ol_data_platform_realm.id,
            attribute_name="givenName",
            identity_provider_alias=ol_data_platform_touchstone_saml_identity_provider.alias,
            user_attribute="firstName",
            extra_config={
                "syncMode": "INHERIT",
            },
            opts=resource_options,
        ),
    )
    keycloak.AttributeImporterIdentityProviderMapper(
        "ol-data-platform-touchstone-saml-full-name-attribute",
        name="ol-data-platform-touchstone-saml-full-name-attribute",
        realm=ol_data_platform_realm.id,
        attribute_name="displayName",
        identity_provider_alias=ol_data_platform_touchstone_saml_identity_provider.alias,
        user_attribute="fullName",
        extra_config={
            "syncMode": "INHERIT",
        },
        opts=resource_options,
    )
    # OL Data Platform - Touchstone SAML [END]
    return ol_data_platform_realm
