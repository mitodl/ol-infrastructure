"""Realm client policies that stop a conforming client from regressing."""

import json
from typing import Any

import pulumi
import pulumi_keycloak as keycloak

PKCE_MARKER_ATTRIBUTE = "ol.pkce"
PKCE_MARKER_VALUE = "required"
MANAGED_MARKER_ATTRIBUTE = "ol.managed"
MANAGED_MARKER_VALUE = "pulumi"

# Keycloak 26.8.2 rejects Admin REST API tokens (401) unless the client carries this
# built-in scope, which adds the Admin API audience. admin-cli and the admin console
# get it on upgrade; any other client whose service account calls /admin/realms/...
# must carry it. A service-account-only client lists it as a default scope. A client
# that also signs users in lists it as optional, so user login tokens don't gain the
# Admin API audience, and its service account requests it with scope=kc-admin-api.
ADMIN_API_SCOPE_NAME = "kc-admin-api"

# What clients carry as optional scopes when none are declared (Keycloak's realm
# defaults, read from QA on 2026-10-16). ClientOptionalScopes replaces the whole
# set, so a client that adds an optional scope keeps these alongside it.
REALM_DEFAULT_OPTIONAL_SCOPES = [
    "address",
    "phone",
    "offline_access",
    "microprofile-jwt",
]

# Spread into the arguments of every OpenID client Pulumi declares. The marker and the
# two flags travel together because a marked client with either grant on fails its
# next update with ``invalid_client_metadata``. The flags are not repeated at the call
# site; Python rejects the duplicate keyword.
MANAGED_CLIENT_ARGS: dict[str, Any] = {
    "implicit_flow_enabled": False,
    "direct_access_grants_enabled": False,
    "extra_config": {MANAGED_MARKER_ATTRIBUTE: MANAGED_MARKER_VALUE},
}

# Spread into a client's arguments in place of ``MANAGED_CLIENT_ARGS``. The PKCE marker
# and the method travel together because a marked client without S256 fails its next
# update with ``invalid_client_metadata``.
#
# Taking a client back out takes two deploys. Keycloak matches the policy against the
# stored client and validates the proposed one, so an update that drops both at once
# is still matched and is rejected. Drop the marker first (pass the method on its
# own), deploy, then drop the method. The same holds for the managed marker.
PKCE_REQUIRED_CLIENT_ARGS: dict[str, Any] = {
    **MANAGED_CLIENT_ARGS,
    "pkce_code_challenge_method": "S256",
    "extra_config": {
        **MANAGED_CLIENT_ARGS["extra_config"],
        PKCE_MARKER_ATTRIBUTE: PKCE_MARKER_VALUE,
    },
}

# Configuration of the ``secure-redirect-uris-enforcer`` executor in the
# ``ol-redirects`` profile. Keycloak runs it on client update (not create, see
# ``_marker_condition``), where it rejects a client with the standard flow on and no
# redirect URIs, and a redirect or
# post-logout redirect URI that is a bare ``*``, has a scheme other than http(s), or
# has a path starting with ``/*`` and a second ``*``. It also runs on every
# authorization request, against the ``redirect_uri`` parameter as sent.
#
# - http is needed for the loopback callbacks of the CLIs and Vault. The flag cannot be
#   limited to loopback, so a non-loopback http URI also passes.
# - ``localhost`` is matched by resolving it in the Keycloak pod, which may give the
#   IPv6 address, so both loopback flags are on. ``oauth-2-1-compliant`` would reject
#   ``localhost`` by name and every registered port.
# - In 26.8.2 an authorization request without ``redirect_uri`` fails with a 500
#   (NullPointerException), and so would a PAR or request-object authorization request,
#   because the check reads only the query parameter. Without the profile, an OIDC
#   request without ``redirect_uri`` gets a 400, but a plain OAuth request from a
#   client with a single redirect URI succeeds.
#
# The provider's configuration map is string-typed. Keycloak honors "true" and returns
# the values as sent.
SECURE_REDIRECT_URIS_CONFIG: dict[str, str] = {
    "allow-wildcard-context-path": "true",
    "allow-ipv4-loopback-address": "true",
    "allow-ipv6-loopback-address": "true",
    "allow-http-scheme": "true",
}


def _marker_condition(
    attribute: str, value: str
) -> keycloak.RealmClientPolicyProfilePolicyConditionArgs:
    """Match clients carrying ``attribute=value``.

    The condition is a marker and not the client's access type. A condition on
    public clients, or on every client, also matches the built-in ``account`` and
    ``admin-cli`` clients and the SAML clients, which do not conform, and the next
    update of any of them would be rejected.

    Keycloak evaluates the condition against the stored client and abstains on
    creation, so the update that first adds the marker is not checked. Every update
    after it is.

    :param attribute: Client attribute name.
    :param value: Value the attribute must have.
    :returns: The condition.
    :rtype: keycloak.RealmClientPolicyProfilePolicyConditionArgs
    """
    return keycloak.RealmClientPolicyProfilePolicyConditionArgs(
        name="client-attributes",
        # Keycloak reads this value as a JSON string, not as a JSON list.
        configuration={"attributes": json.dumps([{"key": attribute, "value": value}])},
    )


def create_pkce_client_policy(
    realm_id: str | pulumi.Output[str],
    name_prefix: str,
    opts: pulumi.ResourceOptions | None = None,
) -> keycloak.RealmClientPolicyProfilePolicy:
    """Require PKCE with S256 of every client carrying the PKCE marker attribute.

    Keycloak runs the policy on Admin API writes as well as on authorization and
    token requests, so a marked client cannot lose PKCE through a Pulumi edit or in
    the admin console.

    ``auto-configure`` is off. With it on, Keycloak rewrites the client during the
    update instead of rejecting it, and the stored client then disagrees with the
    Pulumi inputs.

    :param realm_id: The realm the policy belongs to.
    :param name_prefix: Prefix for the Pulumi resource names, e.g. ``ol-data-platform``.
    :param opts: Resource options applied to the profile and the policy.
    :returns: The policy that applies the PKCE profile to marked clients.
    :rtype: keycloak.RealmClientPolicyProfilePolicy
    """
    profile = keycloak.RealmClientPolicyProfile(
        f"{name_prefix}-pkce-client-profile",
        realm_id=realm_id,
        name="ol-pkce",
        description="Require PKCE with the S256 challenge method.",
        executors=[
            keycloak.RealmClientPolicyProfileExecutorArgs(
                name="pkce-enforcer",
                configuration={"auto-configure": "false"},
            )
        ],
        opts=opts,
    )
    return keycloak.RealmClientPolicyProfilePolicy(
        f"{name_prefix}-pkce-client-policy",
        realm_id=realm_id,
        name="ol-pkce-clients",
        description=(
            f"Clients with the {PKCE_MARKER_ATTRIBUTE}={PKCE_MARKER_VALUE} attribute."
        ),
        enabled=True,
        profiles=[profile.name],
        conditions=[_marker_condition(PKCE_MARKER_ATTRIBUTE, PKCE_MARKER_VALUE)],
        opts=opts,
    )


def create_managed_client_policy(
    realm_id: str | pulumi.Output[str],
    name_prefix: str,
    opts: pulumi.ResourceOptions | None = None,
    *,
    enforce_redirect_uris: bool,
) -> keycloak.RealmClientPolicyProfilePolicy:
    """Reject the implicit and password grants for clients with the managed marker.

    On an Admin API update of a marked client, Keycloak rejects the client if either
    flag is on. On authorization and token requests, it rejects implicit, hybrid and
    password grants whatever the client's flags say. The flags are already off on
    every marked client, so only the update check changes anything today.

    A partial update that omits ``implicitFlowEnabled`` (e.g. python-keycloak's
    ``update_client`` with only ``attributes``) fails with a server error on a marked
    client, because 26.7's ``reject-implicit-grant`` does not handle a missing value.
    Pulumi and the admin console always send it.

    ``auto-configure`` is off, for the same reason as the PKCE profile.

    With ``enforce_redirect_uris``, the policy also applies the ``ol-redirects``
    profile. See ``SECURE_REDIRECT_URIS_CONFIG`` for what it checks.

    :param realm_id: The realm the policy belongs to.
    :param name_prefix: Prefix for the Pulumi resource names, e.g. ``ol-data-platform``.
    :param opts: Resource options applied to the profiles and the policy.
    :param enforce_redirect_uris: Whether to apply the ``ol-redirects`` profile.
    :returns: The policy that applies the grants (and redirects) profiles to marked
        clients.
    :rtype: keycloak.RealmClientPolicyProfilePolicy
    """
    grants_profile = keycloak.RealmClientPolicyProfile(
        f"{name_prefix}-grants-client-profile",
        realm_id=realm_id,
        name="ol-grants",
        description="Reject the implicit, hybrid and password grants.",
        executors=[
            keycloak.RealmClientPolicyProfileExecutorArgs(
                name=executor,
                configuration={"auto-configure": "false"},
            )
            for executor in ("reject-implicit-grant", "reject-ropc-grant")
        ],
        opts=opts,
    )
    profile_names = [grants_profile.name]
    if enforce_redirect_uris:
        # Waits for the grants profile because both writes GET, modify and PUT the
        # realm's whole profile list.
        redirects_profile = keycloak.RealmClientPolicyProfile(
            f"{name_prefix}-redirects-client-profile",
            realm_id=realm_id,
            name="ol-redirects",
            description="Reject redirect URIs that are not http(s) or loopback.",
            executors=[
                keycloak.RealmClientPolicyProfileExecutorArgs(
                    name="secure-redirect-uris-enforcer",
                    configuration=SECURE_REDIRECT_URIS_CONFIG,
                )
            ],
            opts=(opts or pulumi.ResourceOptions()).merge(
                pulumi.ResourceOptions(depends_on=[grants_profile])
            ),
        )
        profile_names.append(redirects_profile.name)
    return keycloak.RealmClientPolicyProfilePolicy(
        f"{name_prefix}-managed-client-policy",
        realm_id=realm_id,
        name="ol-managed-clients",
        description=(
            f"Clients with the {MANAGED_MARKER_ATTRIBUTE}={MANAGED_MARKER_VALUE} "
            "attribute."
        ),
        enabled=True,
        profiles=profile_names,
        conditions=[_marker_condition(MANAGED_MARKER_ATTRIBUTE, MANAGED_MARKER_VALUE)],
        # The provider replaces the policy when its profiles change. Created first,
        # the replacement would be a second policy of the same name, which Keycloak
        # rejects, and the delete that follows removes every policy of that name.
        # Deleting first leaves the realm without the policy for a few seconds.
        opts=(opts or pulumi.ResourceOptions()).merge(
            pulumi.ResourceOptions(delete_before_replace=True)
        ),
    )


def create_client_policies(
    realm_id: str | pulumi.Output[str],
    name_prefix: str,
    opts: pulumi.ResourceOptions | None = None,
    *,
    enforce_redirect_uris: bool | None = None,
) -> None:
    """Create the PKCE and managed-client policies for a realm.

    The managed profile and policy wait for the PKCE ones. The provider writes a
    realm's whole policy list (and profile list) with GET, modify, PUT, under a
    mutex that differs between create, update and delete. Two operations on the
    same list in one deploy, e.g. creating one policy while updating the other,
    would otherwise race and the last PUT would drop the other's change.

    :param realm_id: The realm the policies belong to.
    :param name_prefix: Prefix for the Pulumi resource names, e.g. ``ol-data-platform``.
    :param opts: Resource options applied to every profile and policy.
    :param enforce_redirect_uris: Whether the managed policy applies the
        ``ol-redirects`` profile. Defaults to the stack's
        ``keycloak_realm:enforce_secure_redirect_uris``, which every stack must set,
        so the rollout state of each environment is in its stack file.
    """
    if enforce_redirect_uris is None:
        enforce_redirect_uris = pulumi.Config("keycloak_realm").require_bool(
            "enforce_secure_redirect_uris"
        )
    pkce_policy = create_pkce_client_policy(realm_id, name_prefix, opts)
    create_managed_client_policy(
        realm_id,
        name_prefix,
        (opts or pulumi.ResourceOptions()).merge(
            pulumi.ResourceOptions(depends_on=[pkce_policy])
        ),
        enforce_redirect_uris=enforce_redirect_uris,
    )
