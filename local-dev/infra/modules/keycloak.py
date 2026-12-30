"""
Keycloak olapps realm for local development.

Mirrors the production olapps.py structure but:
  - Skips Vault secrets (stores OIDC credentials as plain k8s Secrets instead)
  - Skips production SAML/OIDC org federation (real MIT Touchstone, B2B orgs)
  - Includes fake-touchstone and okta-test IdPs (same as CI/QA branch)
  - Skips all Vault-dependent resources

Test users (admin / student / prof, password localdev123) are NOT created
here — the Keycloak provider does not manage individual users. They are
seeded by local-dev/scripts/kc-seed-users.sh, which the root Tiltfile runs
automatically (the "kc-seed-users" resource) after this realm is applied.
"""

import json
from http import HTTPStatus
from typing import NamedTuple

import httpx2
import pulumi_keycloak as keycloak
import pulumi_kubernetes as k8s
from pulumi import InvokeOptions, Output, ResourceOptions

from bridge.lib.constants import oidc_secret_data
from ol_infrastructure.substructure.keycloak.client_scopes import (
    create_identity_provider_claim_mapper,
)
from ol_infrastructure.substructure.keycloak.org_flows import (
    create_organization_browser_flows,
    create_organization_first_broker_login_flows,
)

# The session.secret every gateway OIDC Secret carries. It has to be one value
# across Secrets: mit-learn's routes and mitxonline's /mitxonline/* routes on
# api.learn.<domain> read different Secrets but decrypt one shared session
# cookie.
LOCAL_OIDC_SESSION_SECRET = "local-dev-oidc-session-secret-32chars!"  # noqa: S105  # pragma: allowlist secret

OLAPPS_REALM = "olapps"
ADMIN_API_TIMEOUT_SECONDS = 30


class OlappsRealm(NamedTuple):
    """The olapps realm and the clients other modules need to reference."""

    realm: keycloak.Realm
    # scim_sync's client, which keycloak_scim.py authorizes on the realm's
    # inbound SCIM server.
    mitxonline_client: keycloak.openid.Client


def live_realm_import_id(
    keycloak_url: str, realm: str, admin_username: str, admin_password: str
) -> str | None:
    """Return ``realm`` as an import ID if Keycloak already has it, else None.

    A realm create that Keycloak applies but Pulumi never records (the POST
    times out, or the run is killed before the response lands) leaves a realm
    the stack does not own, and every later create fails with 409 "Realm
    already exists". Importing adopts that realm instead. Pulumi skips the
    import for a resource its state already holds under the same ID, so the
    caller can pass this on every run.

    :param keycloak_url: Base URL of the Keycloak server.
    :param realm: Realm name, which is also the realm's Pulumi import ID.
    :param admin_username: Master realm admin user.
    :param admin_password: Password for ``admin_username``.
    :returns: ``realm`` when it exists in Keycloak, otherwise None.
    :rtype: str | None
    """
    # verify=False for the same reason as the provider's
    # tls_insecure_skip_verify: the local-dev root is not in Python's
    # trust store.
    with httpx2.Client(
        base_url=keycloak_url,
        verify=False,
        timeout=ADMIN_API_TIMEOUT_SECONDS,
    ) as client:
        token = (
            client.post(
                "/realms/master/protocol/openid-connect/token",
                data={
                    "client_id": "admin-cli",
                    "grant_type": "password",
                    "username": admin_username,
                    "password": admin_password,
                },
            )
            .raise_for_status()
            .json()["access_token"]
        )
        response = client.get(
            f"/admin/realms/{realm}", headers={"Authorization": f"Bearer {token}"}
        )
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None
    response.raise_for_status()
    return realm


def create_olapps_dev_realm(  # noqa: PLR0913, PLR0915
    keycloak_provider: keycloak.Provider,
    keycloak_url: str,
    k8s_provider: k8s.Provider,
    mitlearn_client_secret: Output,
    learn_ai_client_secret: Output,
    mitxonline_client_secret: Output,
    unified_ecommerce_client_secret: Output,
    ovs_client_secret: Output,
    ocw_studio_client_secret: Output,
    *,
    root_domain: str,
    realm_import_id: str | None,
    verify_email: bool = True,
    enabled_apps: tuple[str, ...] = (),
) -> OlappsRealm:
    """
    Create the olapps Keycloak realm for local development.

    Provisions all clients and stores OIDC credentials as plain k8s Secrets
    (no Vault dependency). The realm mirrors production configuration but omits
    production-only IdPs. Email verification is configurable via the
    ``verify_email`` argument (defaults to enabled, mirroring production).

    All client hostnames derive from ``root_domain``, which must match the
    domain the APISIX routes and the TLS certificate were built from.

    ``realm_import_id`` is :func:`live_realm_import_id`'s result; when set, the
    realm resource adopts the live realm instead of creating it.

    :returns: The realm resource, for callers that need to order work after it,
        and the clients other modules configure access for.
    :rtype: OlappsRealm
    """
    kc_opts = ResourceOptions(provider=keycloak_provider)
    k8s_opts = ResourceOptions(provider=k8s_provider)

    # -------------------------------------------------------------------------
    # Realm
    # -------------------------------------------------------------------------

    realm = keycloak.Realm(
        "olapps",
        # Kept in sync with the production olapps realm (see the comment on
        # this field in substructure/keycloak/olapps.py): Keycloak reuses
        # this value as the `exp` claim on private_key_jwt client assertions
        # sent to brokered IdPs, so it shouldn't be raised without checking
        # that mirrored comment first.
        access_code_lifespan="5m",
        access_code_lifespan_user_action="15m",
        attributes={
            "business_unit": "operations-local",
            # Mirrors substructure/keycloak/olapps.py: without it, verify-email
            # links fall back to access_code_lifespan_user_action (15m).
            "actionTokenGeneratedByUserLifespan.verify-email": str(24 * 60 * 60),
        },
        display_name="MIT Learn",
        display_name_html="<b>MIT Learn</b>",
        enabled=True,
        email_theme="ol-learn",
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
        realm=OLAPPS_REALM,
        registration_allowed=True,
        reset_password_allowed=True,
        login_with_email_allowed=True,
        registration_email_as_username=True,
        # Mirrors production; Mailpit captures the verification email locally.
        # Override locally via the verify_email Pulumi config (see __main__.py).
        verify_email=verify_email,
        password_policy=(  # pragma: allowlist secret  # noqa: S106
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
                    "frame-src 'self'; frame-ancestors 'self'; object-src 'none';"
                ),
                content_security_policy_report_only="",
                strict_transport_security="max-age=31536000; includeSubDomains",
                x_content_type_options="nosniff",
                x_frame_options="SAMEORIGIN",
                x_robots_tag="none",
                x_xss_protection="1; mode=block",
            ),
        ),
        # Use Mailpit for local SMTP. No auth needed — omitting auth block
        # entirely avoids a provider panic when empty credentials are passed.
        smtp_server=keycloak.RealmSmtpServerArgs(
            from_=f"noreply@{root_domain}",
            from_display_name="MIT Learn Local",
            host="mailpit.local-infra.svc.cluster.local",
            port="1025",
            ssl=False,
            starttls=False,
        ),
        ssl_required="external",
        offline_session_idle_timeout="168h",
        organizations_enabled=True,
        sso_session_idle_timeout="336h",
        sso_session_max_lifespan="336h",
        opts=kc_opts.merge(ResourceOptions(import_=realm_import_id)),
    )

    keycloak.RealmEvents(
        "realmEvents",
        realm_id=realm.realm,
        events_enabled=True,
        admin_events_enabled=True,
        admin_events_details_enabled=True,
        events_listeners=["jboss-logging"],
        opts=kc_opts,
    )

    for alias, default in [
        ("CONFIGURE_TOTP", False),
        ("VERIFY_EMAIL", verify_email),
        ("UPDATE_EMAIL", False),
        ("UPDATE_PASSWORD", False),
    ]:
        keycloak.RequiredAction(
            f"ol-apps-{alias.lower().replace('_', '-')}",
            realm_id=realm.realm,
            alias=alias,
            default_action=default,
            enabled=True,
            opts=kc_opts,
        )

    # -------------------------------------------------------------------------
    # User Profile (mirrors production)
    # -------------------------------------------------------------------------

    keycloak.RealmUserProfile(
        "olapps-user-profile",
        realm_id=realm.realm,
        attributes=[
            keycloak.RealmUserProfileAttributeArgs(
                name="fullName",
                display_name="${fullName}",
                validators=[
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length", config={"max": "512"}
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
                        name="email", config={}
                    ),
                    keycloak.RealmUserProfileAttributeValidatorArgs(
                        name="length", config={"max": "255"}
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
                        name="length", config={"min": "3", "max": "255"}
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
                        name="length", config={"max": "255"}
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
                        name="length", config={"max": "255"}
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
                # Same validator as the production olapps realm: the SCIM
                # providers send emailOptIn as an integer, and scim-for-keycloak
                # validates each PATCH locally, so one non-integer value aborts
                # the provider's whole retry run.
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
        opts=kc_opts,
    )

    # -------------------------------------------------------------------------
    # ol-profile client scope + attribute mappers
    # -------------------------------------------------------------------------

    ol_profile_scope = keycloak.openid.ClientScope(
        "ol-profile-client-scope",
        name="ol-profile",
        realm_id=realm.realm,
        opts=kc_opts,
    )

    keycloak.openid.UserAttributeProtocolMapper(
        "email-optin-mapper",
        realm_id=realm.realm,
        client_scope_id=ol_profile_scope.id,
        name="email-optin-mapper",
        user_attribute="emailOptIn",
        claim_name="email_optin",
        opts=kc_opts,
    )
    keycloak.openid.UserAttributeProtocolMapper(
        "fullname-mapper",
        realm_id=realm.realm,
        client_scope_id=ol_profile_scope.id,
        name="fullname-mapper",
        user_attribute="fullName",
        claim_name="name",
        opts=kc_opts,
    )
    create_identity_provider_claim_mapper(
        realm_id=realm.realm,
        client_scope_id=ol_profile_scope.id,
        opts=kc_opts,
    )

    # -------------------------------------------------------------------------
    # Auth flows (same as production)
    # -------------------------------------------------------------------------

    ol_first_login_flow = create_organization_first_broker_login_flows(
        realm.realm, "olapps", opts=kc_opts
    )
    ol_browser_flow = create_organization_browser_flows(
        realm.realm, "olapps", opts=kc_opts
    )

    keycloak.authentication.Bindings(
        "ol-apps-flow-bindings",
        realm_id=realm.realm,
        browser_flow=ol_browser_flow.alias,
        first_broker_login_flow=ol_first_login_flow.alias,
        opts=kc_opts,
    )

    # Keycloak 26 auto-creates the "organization" client scope (and its mapper)
    # when organizations_enabled=True on the realm. Skip create_organization_scope
    # to avoid a 409 Conflict on the first pulumi apply.

    # -------------------------------------------------------------------------
    # Clients + k8s Secrets (replacing Vault secrets)
    # -------------------------------------------------------------------------

    DEFAULT_SCOPES = [
        "acr",
        "email",
        "profile",
        "roles",
        "web-origins",
        "ol-profile",
        # "role_list" is intentionally omitted: it is a SAML-protocol client
        # scope, and keycloak.openid.ClientDefaultScopes only accepts
        # openid-connect scopes — including it fails with
        # "validation error: scope role_list does not exist".
        # KC 26 auto-attaches "organization" as an optional scope when
        # organizations_enabled=True — adding it as default causes 409 Conflict.
    ]

    def _make_oidc_secret(
        resource_name: str,
        namespace: str,
        secret_name: str,
        client: keycloak.openid.Client,
        client_secret_value: Output,
    ) -> k8s.core.v1.Secret:
        """Create the Secret an APISIX openid-connect plugin reads via secretRef.

        It carries the keys oidc_secret_data returns, the same ones deployed
        stacks' VSO templates write from Vault (see OLApisixOIDCResources):
        client_id, client_secret, realm, discovery and session.secret. The
        ingress controller merges these over the route's inline plugin config,
        so the routes do not repeat them. session.secret is lua-resty-session's
        cookie encryption key; every Secret carries LOCAL_OIDC_SESSION_SECRET so
        every ol-mitlearn-oidc copy agrees (mit-learn's routes write the
        Learn cookie, mitxonline's /mitxonline/* proxy route reads it).
        """
        return k8s.core.v1.Secret(
            resource_name,
            metadata={"name": secret_name, "namespace": namespace},
            string_data=Output.all(
                client_id=client.client_id,
                client_secret=client_secret_value,
                realm=client.realm_id,
            ).apply(
                lambda args: oidc_secret_data(
                    {
                        "client_id": args["client_id"],
                        "client_secret": args["client_secret"],
                        "realm_name": args["realm"],
                        "url": f"{keycloak_url}/realms/{args['realm']}",
                        "secret": LOCAL_OIDC_SESSION_SECRET,
                    },
                    include_session_secret=True,
                )
            ),
            opts=k8s_opts,
        )

    # --- Unified Ecommerce ---
    ue_client = keycloak.openid.Client(
        "olapps-unified-ecommerce-client",
        name="ol-unified-ecommerce-client",
        realm_id=realm.realm,
        client_id="ol-unified-ecommerce-client",
        client_secret=unified_ecommerce_client_secret,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        implicit_flow_enabled=False,
        service_accounts_enabled=False,
        valid_redirect_uris=[f"https://unified-ecommerce.{root_domain}/*"],
        valid_post_logout_redirect_uris=[f"https://unified-ecommerce.{root_domain}/*"],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-ue-default-scopes",
        realm_id=realm.realm,
        client_id=ue_client.id,
        default_scopes=DEFAULT_SCOPES,
        opts=kc_opts,
    )
    _make_oidc_secret(
        "oidc-secret-unified-ecommerce",
        "local-infra",
        "ol-unified-ecommerce-oidc",
        ue_client,
        unified_ecommerce_client_secret,
    )

    # --- Learn AI ---
    # ol-learn-ai-client mirrors the deployed realm, where learn-ai exchanges
    # tokens as this client (see substructure/keycloak/ol_memory.py) and its own
    # host signs in through it (sso/learn-ai). Locally both of learn-ai's route
    # groups use the mit-learn client below.
    learn_ai_client = keycloak.openid.Client(
        "olapps-learn-ai-client",
        name="ol-learn-ai-client",
        realm_id=realm.realm,
        client_id="ol-learn-ai-client",
        client_secret=learn_ai_client_secret,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        implicit_flow_enabled=False,
        service_accounts_enabled=False,
        valid_redirect_uris=[
            f"https://ai.learn.{root_domain}/*",
        ],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-learn-ai-default-scopes",
        realm_id=realm.realm,
        client_id=learn_ai_client.id,
        default_scopes=DEFAULT_SCOPES,
        opts=kc_opts,
    )

    # --- MIT Learn ---
    mitlearn_client = keycloak.openid.Client(
        "olapps-mitlearn-client",
        name="ol-mitlearn-client",
        realm_id=realm.realm,
        client_id="ol-mitlearn-client",
        client_secret=mitlearn_client_secret,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        implicit_flow_enabled=False,
        service_accounts_enabled=False,
        valid_redirect_uris=[
            f"https://learn.{root_domain}/*",
            f"https://api.learn.{root_domain}/*",
            # learn-ai's own host authenticates through this client locally
            # (deployed, it uses ol-learn-ai-client), so its callback must be
            # allowed here.
            f"https://ai.learn.{root_domain}/*",
            # mitxonline's deployed gateway routes authenticate through this
            # client (sso/mitlearn), so rendering them locally needs its hosts.
            f"https://mitxonline.{root_domain}/*",
            f"https://api.mitxonline.{root_domain}/*",
            # mitxonline's Open edX login gate on the LMS host; see
            # openedx_login_gate_route_configs.
            f"https://courses.learn.{root_domain}/auth/login/ol-oauth2/.apisix/redirect",
        ],
        web_origins=["+"],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-mitlearn-default-scopes",
        realm_id=realm.realm,
        client_id=mitlearn_client.id,
        default_scopes=DEFAULT_SCOPES,
        opts=kc_opts,
    )
    _make_oidc_secret(
        "oidc-secret-mitlearn",
        "mit-learn",
        "ol-mitlearn-oidc",
        mitlearn_client,
        mitlearn_client_secret,
    )
    # The same mitlearn creds for the other apps whose gateway routes
    # authenticate through this client: both route groups of mitxonline and,
    # locally, both of learn-ai (deployed, learn-ai's own host uses
    # ol-learn-ai-client). ol-analytics-api's analytics.learn route
    # reads the same session, as its deployed Learn-scoped OIDC resource does
    # (sso/mitlearn); its namespace only exists when the app is enabled.
    for namespace in (
        "mitxonline",
        "learn-ai",
        *(("ol-analytics-api",) if "ol-analytics-api" in enabled_apps else ()),
    ):
        _make_oidc_secret(
            f"oidc-secret-mitlearn-in-{namespace}",
            namespace,
            "ol-mitlearn-oidc",
            mitlearn_client,
            mitlearn_client_secret,
        )

    # --- MITx Online ---
    mitxonline_client = keycloak.openid.Client(
        "olapps-mitxonline-client",
        name="ol-mitxonline-client",
        realm_id=realm.realm,
        client_id="ol-mitxonline-client",
        client_secret=mitxonline_client_secret,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        implicit_flow_enabled=False,
        service_accounts_enabled=True,
        # The deployed shape (substructure/keycloak Pulumi.*.yaml): Django's
        # account-action return. Gateway login goes through the mit-learn client.
        valid_redirect_uris=[
            f"https://mitxonline.{root_domain}/account/action/complete*"
        ],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    keycloak.openid.ClientDefaultScopes(
        "olapps-mitxonline-default-scopes",
        realm_id=realm.realm,
        client_id=mitxonline_client.id,
        default_scopes=DEFAULT_SCOPES,
        opts=kc_opts,
    )
    # scim_sync's credentials, under the names the deployed keycloak-scim entry
    # in applications/mitxonline/vault_secrets.py writes. The deployed stacks
    # use this same client (substructure/keycloak/olapps.py, MITXONLINE SCIM).
    k8s.core.v1.Secret(
        "mitxonline-keycloak-scim",
        metadata={"name": "mitxonline-keycloak-scim", "namespace": "mitxonline"},
        string_data=Output.all(
            client_id=mitxonline_client.client_id,
            client_secret=mitxonline_client.client_secret,
        ).apply(
            lambda args: {
                "MITOL_SCIM_KEYCLOAK_CLIENT_ID": args["client_id"],
                "MITOL_SCIM_KEYCLOAK_CLIENT_SECRET": args["client_secret"],
            }
        ),
        opts=k8s_opts,
    )

    # --- ODL Video Service ---
    # OVS does OIDC inside Django (social-auth) rather than at APISIX, so its
    # Secret carries the SOCIAL_AUTH_KEYCLOAK_* env names directly and includes
    # the realm's RS256 public key that social-core verifies ID tokens with
    # (prod gets the same key from Vault as realm_public_key).
    ovs_client = keycloak.openid.Client(
        "olapps-ovs-client",
        name="ol-ovs-client",
        realm_id=realm.realm,
        client_id="ol-ovs-client",
        client_secret=ovs_client_secret,
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=True,
        implicit_flow_enabled=False,
        # OVS validates "moira list" names against Keycloak groups through the
        # Admin API with a client_credentials grant on this client.
        service_accounts_enabled=True,
        valid_redirect_uris=[f"https://video.odl.{root_domain}/*"],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    ovs_realm_management = keycloak.openid.get_client_output(
        realm_id=realm.realm,
        client_id="realm-management",
        opts=InvokeOptions(provider=keycloak_provider),
    )
    # Same grants as the prod ol-mit OVS client (substructure/keycloak/ol_mit.py).
    for resource_name, role in [
        ("olapps-ovs-sa-manage-users", "manage-users"),
        ("olapps-ovs-sa-view-users", "view-users"),
        ("olapps-ovs-sa-query-users", "query-users"),
        ("olapps-ovs-sa-query-groups", "query-groups"),
    ]:
        keycloak.openid.ClientServiceAccountRole(
            resource_name,
            realm_id=realm.realm,
            service_account_user_id=ovs_client.service_account_user_id,
            client_id=ovs_realm_management.id,
            role=role,
            opts=kc_opts,
        )
    keycloak.openid.ClientDefaultScopes(
        "olapps-ovs-default-scopes",
        realm_id=realm.realm,
        client_id=ovs_client.id,
        default_scopes=DEFAULT_SCOPES,
        opts=kc_opts,
    )
    # OVS maps the token's `user_groups` claim to Django flags: /Admin ->
    # superuser, /Staff -> staff (odl_video/pipeline.py). kc-seed-users.sh
    # puts admin@ol.test in Admin.
    for group_name in ("Admin", "Staff"):
        keycloak.Group(
            f"olapps-ovs-group-{group_name.lower()}",
            realm_id=realm.realm,
            name=group_name,
            opts=kc_opts,
        )
    keycloak.openid.GroupMembershipProtocolMapper(
        "olapps-ovs-user-groups-mapper",
        realm_id=realm.realm,
        client_id=ovs_client.id,
        name="user_groups",
        claim_name="user_groups",
        full_path=True,
        add_to_id_token=True,
        add_to_access_token=True,
        add_to_userinfo=True,
        opts=kc_opts,
    )
    # social-core decodes the access token with audience == client_id, and
    # Keycloak omits the client from `aud` unless a mapper adds it (same as
    # the prod ol-mit OVS client; see KEYCLOAK-6638).
    keycloak.openid.AudienceProtocolMapper(
        "olapps-ovs-audience-mapper",
        realm_id=realm.realm,
        client_id=ovs_client.id,
        name="audience",
        included_client_audience=ovs_client.client_id,
        add_to_id_token=True,
        add_to_access_token=True,
        opts=kc_opts,
    )
    realm_keys = keycloak.get_realm_keys_output(
        realm_id=realm.realm,
        algorithms=["RS256"],
        statuses=["ACTIVE"],
        opts=InvokeOptions(provider=keycloak_provider),
    )
    k8s.core.v1.Secret(
        "oidc-secret-ovs",
        metadata={"name": "ol-ovs-oidc", "namespace": "odl-video-service"},
        string_data=Output.all(
            client_id=ovs_client.client_id,
            client_secret=ovs_client_secret,
            public_key=realm_keys.keys.apply(lambda keys: keys[0].public_key),
        ).apply(
            lambda a: {
                "SOCIAL_AUTH_KEYCLOAK_KEY": a["client_id"],
                "SOCIAL_AUTH_KEYCLOAK_SECRET": a["client_secret"],
                "SOCIAL_AUTH_KEYCLOAK_PUBLIC_KEY": a["public_key"],
                "SOCIAL_AUTH_KEYCLOAK_AUTHORIZATION_URL": (
                    f"{keycloak_url}/realms/olapps/protocol/openid-connect/auth"
                ),
                "SOCIAL_AUTH_KEYCLOAK_ACCESS_TOKEN_URL": (
                    f"{keycloak_url}/realms/olapps/protocol/openid-connect/token"
                ),
                # Admin API credentials for group lookups (ui/keycloak_utils.py);
                # settings.py derives KEYCLOAK_SERVER_URL/REALM from the token URL.
                "KEYCLOAK_SVC_ADMIN": a["client_id"],
                "KEYCLOAK_SVC_ADMIN_PASSWORD": a["client_secret"],
            }
        ),
        opts=k8s_opts,
    )

    # --- MITx Online B2B (service account client for Keycloak Admin API) ---
    mitxonline_b2b_client = keycloak.openid.Client(
        "olapps-mitxonline-b2b-client",
        name="mitxonline-b2b-client",
        realm_id=realm.realm,
        client_id="mitxonline-b2b-client",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        implicit_flow_enabled=False,
        direct_access_grants_enabled=False,
        service_accounts_enabled=True,
        valid_redirect_uris=[],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )

    realm_management_client = keycloak.openid.get_client_output(
        realm_id=realm.realm,
        client_id="realm-management",
        opts=InvokeOptions(provider=keycloak_provider),
    )
    # Keep this list in step with the deployed grants in
    # substructure/keycloak/olapps.py — local MITx Online exercises the same B2B
    # provisioning code paths, and a role missing here surfaces as a 403 that
    # does not reproduce in QA.
    for resource_name, role in [
        ("b2b-view-users", "view-users"),
        ("b2b-query-users", "query-users"),
        ("b2b-manage-organizations", "manage-organizations"),
        ("b2b-manage-users", "manage-users"),
        ("b2b-view-identity-providers", "view-identity-providers"),
        ("b2b-manage-identity-providers", "manage-identity-providers"),
    ]:
        keycloak.openid.ClientServiceAccountRole(
            f"olapps-mitxonline-{resource_name}",
            realm_id=realm.realm,
            service_account_user_id=mitxonline_b2b_client.service_account_user_id,
            client_id=realm_management_client.id,
            role=role,
            opts=kc_opts,
        )

    # The service account MITx Online adds organization members with on
    # enrollment requests; same grants as the deployed
    # mitxonline-b2b-membership-client in substructure/keycloak/olapps.py.
    mitxonline_b2b_membership_client = keycloak.openid.Client(
        "olapps-mitxonline-b2b-membership-client",
        name="mitxonline-b2b-membership-client",
        realm_id=realm.realm,
        client_id="mitxonline-b2b-membership-client",
        enabled=True,
        access_type="CONFIDENTIAL",
        standard_flow_enabled=False,
        implicit_flow_enabled=False,
        direct_access_grants_enabled=False,
        service_accounts_enabled=True,
        valid_redirect_uris=[],
        opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
    )
    for role in ("manage-organizations", "manage-users"):
        keycloak.openid.ClientServiceAccountRole(
            f"olapps-mitxonline-b2b-membership-{role}",
            realm_id=realm.realm,
            service_account_user_id=mitxonline_b2b_membership_client.service_account_user_id,
            client_id=realm_management_client.id,
            role=role,
            opts=kc_opts,
        )

    # MITx Online's admin API settings, under the names the deployed
    # keycloak-admin-b2b and keycloak-admin-b2b-membership entries in
    # applications/mitxonline/vault_secrets.py write. The local mitxonline
    # program loads this Secret into its workloads. The
    # discovery URL is in the program's env already.
    k8s.core.v1.Secret(
        "mitxonline-keycloak-admin",
        metadata={"name": "mitxonline-keycloak-admin", "namespace": "mitxonline"},
        string_data=Output.all(
            client_id=mitxonline_b2b_client.client_id,
            client_secret=mitxonline_b2b_client.client_secret,
            membership_client_id=mitxonline_b2b_membership_client.client_id,
            membership_client_secret=mitxonline_b2b_membership_client.client_secret,
        ).apply(
            lambda args: {
                "KEYCLOAK_ADMIN_CLIENT_ID": args["client_id"],
                "KEYCLOAK_ADMIN_CLIENT_SECRET": args["client_secret"],
                "KEYCLOAK_ADMIN_CLIENT_SCOPES": "openid profile email",
                "KEYCLOAK_ADMIN_CLIENT_NO_VERIFY_SSL": "False",
                "KEYCLOAK_MEMBERSHIP_CLIENT_ID": args["membership_client_id"],
                "KEYCLOAK_MEMBERSHIP_CLIENT_SECRET": args["membership_client_secret"],
            }
        ),
        opts=k8s_opts,
    )

    # -------------------------------------------------------------------------
    # Fake-Touchstone IdP (CI/QA pattern — skip real Touchstone for local dev)
    # -------------------------------------------------------------------------

    fake_touchstone = keycloak.saml.IdentityProvider(
        "fake-touchstone",
        realm=realm.realm,
        alias="fake-touchstone",
        display_name="Fake Touchstone",
        entity_id=f"{keycloak_url}/realms/olapps",
        name_id_policy_format="Unspecified",
        force_authn=False,
        post_binding_response=True,
        post_binding_authn_request=True,
        principal_type="SUBJECT",
        # For local dev, this can be left empty; it needs to point to a running
        # fake-touchstone service if SAML IdP testing is needed.
        single_sign_on_service_url=f"{keycloak_url}/realms/olapps/protocol/saml",
        trust_email=True,
        validate_signature=False,
        want_assertions_encrypted=False,
        want_assertions_signed=False,
        first_broker_login_flow_alias=ol_first_login_flow.alias,
        hide_on_login_page=False,
        gui_order="60",
        opts=kc_opts,
    )

    for mapper_name, attr_name, user_attr in [
        ("email", "email", "email"),
        ("last-name", "sn", "lastName"),
        ("first-name", "givenName", "firstName"),
    ]:
        keycloak.AttributeImporterIdentityProviderMapper(
            f"fake-touchstone-{mapper_name}",
            realm=realm.realm,
            attribute_name=attr_name,
            identity_provider_alias=fake_touchstone.alias,
            user_attribute=user_attr,
            extra_config={"syncMode": "INHERIT"},
            opts=kc_opts,
        )

    # -------------------------------------------------------------------------
    # Organization seeding for local dev
    #
    # The realm's browser flow is the organization-aware "Organization
    # Identity-First Login" flow (mirrors production). That authenticator only
    # renders the email-first login screen when the realm has at least one
    # organization; with zero organizations it falls through to the self-service
    # registration form, sending every login attempt to "Register" instead of
    # "Sign in". Production has real organizations so it works there; local dev
    # had none, which is why login landed on registration.
    #
    # Seed one placeholder organization so identity-first login renders
    # correctly. It owns a reserved, never-resolving domain (org.test): all outbound
    # mail is captured by Mailpit regardless, but a fake domain keeps real
    # addresses out of the picture. The org is intentionally NOT wired to the
    # fake-touchstone IdP (that IdP is a local stub), so members fall through to
    # the username/password screen like the seeded @ol.test test users.
    # -------------------------------------------------------------------------
    keycloak.organization.Organization(
        "olapps-local-dev-org",
        realm=realm.realm,
        name="Local Dev",
        alias="local-dev",
        enabled=True,
        domains=[
            keycloak.organization.OrganizationDomainArgs(
                name="org.test", verified=True
            ),
        ],
        opts=kc_opts,
    )

    # -------------------------------------------------------------------------
    # ocw-studio
    #
    # Gated on enabled_apps: its k8s Secret lands in the ocw-studio namespace,
    # which the core stack only creates when the app is switched on.
    #
    # Unlike the other apps here, ocw-studio authenticates in Django with
    # python-social-auth's KeycloakOAuth2 backend rather than through the
    # APISIX openid-connect plugin, so its Secret carries SOCIAL_AUTH_KEYCLOAK_*
    # names that the app reads directly as env vars. That backend verifies the
    # ID token signature itself and needs the realm's RS256 public key, which
    # only exists once the realm does -- hence the get_realm_keys_output lookup
    # rather than a literal.
    # -------------------------------------------------------------------------
    if "ocw-studio" in set(enabled_apps):
        ocw_studio_client = keycloak.openid.Client(
            "olapps-ocw-studio-client",
            name="ol-ocw-studio-client",
            realm_id=realm.realm,
            client_id="ol-ocw-studio-client",
            client_secret=ocw_studio_client_secret,
            enabled=True,
            access_type="CONFIDENTIAL",
            standard_flow_enabled=True,
            implicit_flow_enabled=False,
            service_accounts_enabled=False,
            valid_redirect_uris=[
                f"https://studio.ocw.{root_domain}/*",
            ],
            opts=kc_opts.merge(ResourceOptions(delete_before_replace=True)),
        )
        keycloak.openid.ClientDefaultScopes(
            "olapps-ocw-studio-default-scopes",
            realm_id=realm.realm,
            client_id=ocw_studio_client.id,
            # "basic" carries the "sub" and "auth_time" mappers. ClientDefaultScopes
            # replaces a client's default scopes rather than adding to them, so
            # DEFAULT_SCOPES alone drops "sub" from the access token -- which
            # social-auth-core 6 needs as the Keycloak ID_KEY (it was "username"
            # through 5.x).
            default_scopes=[*DEFAULT_SCOPES, "basic"],
            opts=kc_opts,
        )
        # social-core's KeycloakOAuth2 decodes the access token with
        # audience == client_id (its audience() is hardcoded to the client key,
        # with no setting to override), and Keycloak puts the client in `azp`
        # rather than `aud` unless a mapper adds it -- so the callback died with
        # InvalidAudienceError. Same mapper the prod ol-mit ocw-studio client
        # and the local-dev OVS client above carry, for the same reason.
        keycloak.openid.AudienceProtocolMapper(
            "olapps-ocw-studio-audience-mapper",
            realm_id=realm.realm,
            client_id=ocw_studio_client.id,
            name="audience",
            included_client_audience=ocw_studio_client.client_id,
            add_to_id_token=True,
            add_to_access_token=True,
            opts=kc_opts,
        )

        k8s.core.v1.Secret(
            "oidc-secret-ocw-studio",
            metadata={
                "name": "ol-ocw-studio-oidc",
                "namespace": "ocw-studio",
            },
            string_data=Output.all(
                client_id=ocw_studio_client.client_id,
                client_secret=ocw_studio_client_secret,
                # get_realm_keys returns the full certificate list; the backend
                # wants the bare base64 body of the active RS256 signing key.
                public_key=realm_keys.keys.apply(lambda keys: keys[0].public_key),
            ).apply(
                lambda args: {
                    "SOCIAL_AUTH_KEYCLOAK_KEY": args["client_id"],
                    "SOCIAL_AUTH_KEYCLOAK_SECRET": args["client_secret"],
                    "SOCIAL_AUTH_KEYCLOAK_PUBLIC_KEY": args["public_key"],
                }
            ),
            opts=ResourceOptions(provider=k8s_provider, parent=ocw_studio_client),
        )

    return OlappsRealm(realm=realm, mitxonline_client=mitxonline_client)
