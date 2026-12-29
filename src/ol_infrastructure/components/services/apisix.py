# ruff: noqa: E501
"""APISIX ingress controller components for Kubernetes."""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, assert_never

import pulumi_kubernetes as kubernetes
from pulumi import ComponentResource, ResourceOptions
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)

from bridge.lib.constants import (
    DEFAULT_OIDC_SESSION_COOKIE_NAME,
    GATEWAY_IDENTITY_HEADER_ALIASES,
    GATEWAY_IDENTITY_HEADERS,
    OIDC_VAULT_FIELDS,
    LearnSession,
    oidc_secret_data,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
)
from ol_infrastructure.lib.pulumi_helper import parse_stack

# Read once at import: the files are shipped verbatim as serverless function
# bodies, with configuration passed separately on the plugin config.
OIDC_ERROR_RECOVERY_LUA = (
    Path(__file__)
    .parent.joinpath("files", "oidc_error_callback_recovery.lua")
    .read_text()
)
CANONICAL_HTTPS_REDIRECT_LUA = (
    Path(__file__).parent.joinpath("files", "canonical_https_redirect.lua").read_text()
)
LOG_GATEWAY_ACTOR_LUA = (
    Path(__file__).parent.joinpath("files", "log_gateway_actor.lua").read_text()
)
ADD_GATEWAY_PROOF_LUA = (
    Path(__file__).parent.joinpath("files", "add_gateway_proof.lua").read_text()
)
STRIP_CLIENT_IDENTITY_HEADERS_LUA = (
    Path(__file__)
    .parent.joinpath("files", "strip_client_identity_headers.lua")
    .read_text()
)

# The key a Secret named by ``identity_proof_secret_name`` has to carry.  The
# ingress controller merges a secretRef's keys into the plugin config, which is
# where add_gateway_proof.lua reads it.
IDENTITY_PROOF_SECRET_KEY = "identity_proof_secret"  # noqa: S105  # pragma: allowlist secret

# The only statuses ngx.redirect accepts; anything else is a Lua error at
# request time (ngx_http_lua_control.c:209-219).
NGX_REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# lua_shared_dict that oidc_error_callback_recovery.lua counts restarts in.  The
# gateway has to define it (apisix.nginx.customLuaSharedDicts in
# infrastructure/aws/eks/apisix_official.py); where it is absent the function
# falls back to the guard cookie alone.
OIDC_RECOVERY_SHARED_DICT = "ol-oidc-recovery"
OIDC_RECOVERY_SHARED_DICT_SIZE = "1m"

# access_token_expires_leeway for applications whose upstream reuses the
# forwarded X-Access-Token (e.g. exchanging it at Keycloak for an ol-memory
# token).  lua-resty-openidc refreshes only once expires_in - 1 - leeway has
# passed on the gateway's clock, so with 0 a token can reach the upstream with
# about 1s left and expire before Keycloak sees the exchange.  60s covers the
# request's own processing time and gateway/Keycloak clock skew, and stays
# well under the olapps realm's 300s access token lifespan (unset, so
# Keycloak's default), so the gateway does not refresh on every request.
#
# The leeway is applied when a route stores a refreshed token in the session
# (lua-resty-openidc saves the expiry with it subtracted), not when a route
# reads one.  So every resource that writes a shared session has to set it,
# not only the one whose upstream needs the headroom: learn_session_oidc_config
# sets it for every participant in the MIT Learn session.
FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS = 60

# A serialized Origin header: scheme, lower-case host and optional port, with no
# path, query or trailing slash.  APISIX's cors plugin compares the request
# Origin against each allow_origins entry for exact equality, so anything else
# passes its schema (`\w+://[^,]+`) but never matches and silently blocks that
# frontend.  Wildcards ("*", "**") and "null" fail this too, which keeps an
# explicit list from bringing back reflect-any with credentials.
CORS_ORIGIN_PATTERN = re.compile(
    r"^https?://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::\d{1,5})?$"
)


class OLApisixPluginConfig(BaseModel):
    """Configuration for a single APISIX plugin instance.

    Used with both legacy ApisixRoute/ApisixPluginConfig (v2) and Gateway API
    HTTPRoute/PluginConfig (v1alpha1).  When targeting v1alpha1, the ``enable``
    and ``secretRef`` fields are ignored — see ``OLApisixHTTPRoute`` for details.
    """

    name: str
    enable: bool = True
    secret_ref: str | None = Field(
        default=None,
        alias="secretRef",
    )
    config: dict[str, Any] = {}


def stale_session_cookie_cleanup_plugin(
    cookie_domains: list[str] | None = None,
    stale_cookie_name: str = DEFAULT_OIDC_SESSION_COOKIE_NAME,
) -> OLApisixPluginConfig:
    """Build a plugin that evicts a session cookie an application no longer uses.

    Renaming an OIDC session cookie does not remove the old one: the browser
    keeps sending the abandoned cookie to every route on the host, where the
    plugin now ignores it.  lua-resty-session cookies are large -- large enough
    that we watch their size on a dashboard -- and they are session-scoped, so
    they only expire when the user fully quits the browser, which most people
    never do.  This emits the matching ``Set-Cookie ... Max-Age=0`` so the
    browser drops them on the next response instead.

    The deletion is conditional: it only fires when a stale cookie is actually
    present on the request, so it costs nothing on the overwhelming majority of
    responses and stops firing for a given browser after the one response that
    clears it.  Chunked cookies are handled too -- lua-resty-session splits an
    oversized payload across ``<name>``, ``<name>2``, ``<name>3``... (4.x;
    3.x used ``<name>_2``) and each chunk is its own cookie that has to be
    expired individually.

    A cookie's identity is (name, domain, path), so the domain-scoped and
    host-only variants are separate entries in the browser's jar and each needs
    its own deletion.  ``cookie_domains`` must therefore list exactly the parent
    domains the stale cookie was ever scoped to, and the caller has to be able
    to name them: attaching this to routes on a host that is not under one of
    the listed domains just gets the header rejected by the browser, and
    deriving a domain from the request host risks clearing an unrelated
    ``.mit.edu`` cookie belonging to someone else.  The host-only variant is
    always cleared.

    :param cookie_domains: Parent domains (leading dot, e.g. ``.learn.mit.edu``)
        the stale cookie was scoped to, in addition to the host-only variant.
    :param stale_cookie_name: Name of the abandoned cookie.  Defaults to
        lua-resty-session's built-in name, which is what every application that
        has adopted an explicit name was previously using.

    :returns: A ``serverless-post-function`` plugin config to attach to routes.
    :rtype: OLApisixPluginConfig
    """
    scopes = ["", *[f"; Domain={domain}" for domain in cookie_domains or []]]
    expirations = "\n".join(
        f'            core.response.add_header("Set-Cookie", name .. "=; '
        f'Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax{scope}")'
        for scope in scopes
    )
    # lua-resty-session 4.x names chunks <name>2, <name>3 (session.lua's
    # fmt("%s%d", cookie_name, i)); 3.x, bundled with APISIX up to 3.14.1,
    # used <name>_2.  We ran 3.14.1 until February 2026 and these cookies are
    # session-scoped, so chunks in the 3.x form can still be in browsers.
    cleanup_function = f"""return function(conf, ctx)
    local cookie = ngx.var.http_cookie
    if not cookie then
        return
    end
    local core = require("apisix.core")
    for pair in cookie:gmatch("[^;]+") do
        local name = pair:match("^%s*([^=%s]+)=")
        if name and (name == "{stale_cookie_name}"
                     or name:match("^{stale_cookie_name}_?%d+$")) then
{expirations}
        end
    end
end"""
    return OLApisixPluginConfig(
        name="serverless-post-function",
        secretRef=None,
        # header_filter rather than the plugin's default log phase: the response
        # headers are still mutable there, and this needs to run after the
        # openid-connect plugin has set the cookies it *does* own so that
        # add_header appends to them rather than being overwritten.
        config={"phase": "header_filter", "functions": [cleanup_function]},
    )


def gateway_actor_log_plugin() -> OLApisixPluginConfig:
    """Build a plugin that logs the signed-in user of each non-read request.

    For a route with openid-connect whose application signs everyone in as one
    shared account.  It also logs the UUIDs of the objects a JSON body names, and
    none of the body's other values.  It logs usernames, so attach it to staff tools and not to
    anything learners use.  Needs ``set_userinfo_header``, which is on by default.

    :returns: A ``serverless-post-function`` plugin config to attach to routes.
    :rtype: OLApisixPluginConfig
    """
    return OLApisixPluginConfig(
        name="serverless-post-function",
        secretRef=None,
        config={"phase": "access", "functions": [LOG_GATEWAY_ACTOR_LUA]},
    )


def oidc_gateway_pre_function_plugin(  # noqa: PLR0913
    recoverable_errors: list[str] | None = None,
    session_cookie_names: Sequence[str] = (),
    guard_cookie_name: str = "apisix_oidc_recovery",
    guard_max_age: int = 60,
    *,
    max_restarts_per_session_state: int = 1,
    canonical_https_redirect: bool = True,
    canonical_redirect_status: Literal[301, 302, 303, 307, 308] = 308,
    identity_proof_secret_name: str | None = None,
) -> OLApisixPluginConfig:
    """Everything that has to happen before openid-connect sees the request.

    APISIX keys a plugin config by plugin name, so a route can carry exactly ONE
    ``serverless-pre-function``.  Both of the fixes below have to run ahead of
    openid-connect (priority 2599), and ``serverless-pre-function`` (priority
    10000) is the only hook that gets there, so they are necessarily one plugin
    rather than two.  ``serverless/init.lua`` runs ``functions`` in array order
    and stops at the first one returning a code or body, which is exactly the
    sequencing wanted here: normalise the origin first, and only then look at
    whether this is a failed callback.

    **Canonical origin** (``canonical_https_redirect.lua``).  The shared-plugin
    defaults already include APISIX's ``redirect`` plugin with ``http_to_https``,
    but its priority is below openid-connect's, so on an OIDC route it is dead
    code -- openid-connect has already answered.  The consequences are measured,
    not hypothetical.  APISIX derives only a relative redirect_uri and
    lua-resty-openidc 1.8.0 (the version APISIX 3.17 pins) makes it absolute from
    ``ngx.var.scheme`` and ``ngx.var.http_host``, so a plain-HTTP request sends
    Keycloak ``http://...`` and a request carrying ``Host: <host>:443`` sends
    ``https://<host>:443/...``.  Keycloak registers bare-host https URIs only and
    rejects both with ``error="invalid_redirect_uri"``; the login dies at the
    authorization endpoint, before any callback exists for the recovery function
    below to rescue.  Worse than the failed logins: because the upgrade never
    runs, APISIX answers plain-HTTP requests with an OIDC session cookie over
    cleartext and without the ``Secure`` attribute.

    Redirecting is what fixes this, not header-setting.  lua-resty-openidc does
    prefer ``Forwarded`` / ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` over those
    ngx vars, but on this deployment none of the three reaches it -- sending each
    against production leaves the redirect_uri unchanged -- so pinning them would
    be a no-op dressed up as a fix.

    Note this leaves port 80 answering with a redirect rather than closing it.
    That is only safe because every ACME ClusterIssuer on the cluster solves via
    dns01/Route53; an issuer switched to http-01 would need its challenge path
    carved out of the redirect.

    **Error-callback recovery** (``oidc_error_callback_recovery.lua``).  An
    authorization request whose Keycloak authentication session has expired --
    the user left the login tab open, or followed a stale bookmark -- comes back
    to the callback with ``error=temporarily_unavailable`` and no ``code``.
    Keycloak's intent there is that the client start over; it even marks the
    event ``restart_after_timeout="true"``.  ``lua-resty-openidc`` instead treats
    any ``error`` parameter as fatal and hands the openid-connect plugin a
    failure, which APISIX serves as a 21KB HTTP 500.  The user sees a stack-trace
    page where they expected a login form, and nothing retries.

    This is measured, not hypothetical: 614 such callbacks a day across
    api.learn.mit.edu, mitxonline.mit.edu and nb.learn.mit.edu, from 530
    distinct client addresses, 181 of which never reached a successful callback
    in the same 24 hours.  It is the only one of the three causes of callback
    500s that actually blocks anybody -- see ``log_rules/apisix_oidc.py``.

    Running before openid-connect, this turns that dead end back into a login
    page.  The redirect target is derived from the callback URI rather than
    configured: APISIX's callback always sits at ``<login prefix>/.apisix/
    redirect``, and the route serving it is by construction the one with
    ``unauth_action="auth"``, so redirecting to the parent path re-enters the
    authorization flow that just failed and lands the user wherever that route
    normally sends them.  That keeps this attachable to a host's shared plugin
    config with no per-application wiring.

    Only errors the IdP considers transient are recovered.  ``access_denied``
    (the user pressed "Cancel") or ``invalid_request`` (a real
    misconfiguration) must keep failing loudly -- bouncing those back into
    ``/login`` would spin the browser between the gateway and Keycloak.

    Recovery is attempted at most once per ``guard_max_age`` seconds per
    browser, tracked by a short-lived guard cookie.  If the retry hits the same
    error, the second callback falls through to the plugin's 500 instead of
    looping: a persistently broken IdP should surface as an error, not as an
    infinite redirect.

    **Missing-session recovery** (same function, enabled by
    ``session_cookie_names``).  A callback that carries a ``code`` but none of
    the host's OIDC session cookies cannot succeed: lua-resty-openidc checks the
    ``state`` parameter against the one it stored in that session when it sent
    the browser to Keycloak, and with no session there is nothing to check
    against.  The browser finishing the login is not the one that started it --
    an email verification or password-reset link opened in a different browser
    or an in-app webview, most likely -- or it has lost the cookie since.

    This is the larger share of what remained after the error-callback fix.  In
    the 24h to 2026-09-28, 142 of mitxonline.mit.edu's 160 ``code`` callback
    500s and 57 of api.learn.mit.edu's 64 carried no session cookie, and none of
    the sampled ``state`` values ever got a 302, so these are not replays of a
    login that already worked.  Conversely, all 6,741 successful ``code``
    callbacks over the same day carried the session cookie, so the check cannot
    divert a login that would have succeeded.  Sending the browser back through
    the login prefix starts a flow it holds the cookie for, and the Keycloak SSO
    session it just established completes that flow without a second prompt.

    Pass every session cookie name that any route referencing the shared config
    uses.  Recovery happens only when *none* of them is present, so listing a
    name too many is harmless, but omitting one would divert every successful
    login on the routes that use it.  An empty sequence (the default) turns the
    branch off.  The same guard cookie bounds it to one attempt per window.

    **Restart bound for browsers that store no cookies.**  A browser that drops
    this host's cookies while keeping Keycloak's drops the guard too, so every
    callback is restarted and it loops through Keycloak until the browser's own
    redirect limit.  Production saw two such loops in the 20h to 2026-10-01
    13:17Z: 35 restarts in 23s for one api.learn.mit.edu client and 7 in under
    5s for one nb.learn.mit.edu client.  Every hop of a loop carries the same
    Keycloak ``session_state``, so the function also counts restarts per
    ``session_state`` in the ``OIDC_RECOVERY_SHARED_DICT`` lua_shared_dict and
    lets the callback fall through to the 500 past
    ``max_restarts_per_session_state``.  A browser that does keep cookies never
    reaches the counter a second time: its second callback carries either the
    session cookie or the guard.  The dict is per APISIX pod, so the effective
    bound is that many restarts per replica per host.

    This covers the ``code`` branch only in practice.  Keycloak sends no
    ``session_state`` with ``error=temporarily_unavailable`` (none of the 2,027
    such callbacks in the 24h to 2026-10-07 16:59Z carried one), so a
    cookie-less browser on the error branch is still bounded only by its own
    redirect limit.

    Both functions live in ``files/`` and are shipped verbatim -- nothing is
    interpolated into them.  Tunables travel as ``oidc_error_recovery`` and
    ``canonical_https_redirect`` blocks on the plugin config, which the functions
    read off ``conf``: ``serverless/init.lua`` invokes each as
    ``func(conf, ctx)``, and its schema does not set ``additionalProperties``,
    so extra keys validate.  Keeping them real ``.lua`` files means they are
    syntax-highlighted, reviewable, and testable under APISIX's own test-nginx
    harness (``t/oidc_error_callback_recovery.t``,
    ``t/canonical_https_redirect.t``).

    :param recoverable_errors: OAuth 2.0 ``error`` codes to restart the flow
        for.  Defaults to ``temporarily_unavailable``, which is 100% of what
        production emits today.  An explicit empty list makes the plugin a
        no-op, for turning it off without detaching it from every route that
        references a shared plugin config.
    :param session_cookie_names: OIDC session cookie names used by the routes
        this plugin config is attached to.  A ``code`` callback carrying none of
        them is restarted rather than left to fail.  Empty disables this.
    :param guard_cookie_name: Name of the loop-breaker cookie.
    :param guard_max_age: Seconds the guard cookie lives, bounding how often one
        browser can be sent back through login.  Also the lifetime of the
        per-``session_state`` restart counter.
    :param max_restarts_per_session_state: Restarts allowed for one Keycloak
        ``session_state`` per ``guard_max_age`` window, per APISIX pod.
    :param canonical_https_redirect: Whether to send non-canonical origins to
        ``https://<bare host>`` before openid-connect runs.  ``False`` drops the
        function entirely, for a host that must keep answering on plain HTTP.
    :param canonical_redirect_status: Status for that redirect, uniform across
        methods.  APISIX's own ``redirect`` plugin instead picks per method --
        301 for GET/HEAD, 308 for everything else (``redirect.lua`` 208-215) --
        so 308 here is a simplification rather than a behavioural fix: both
        preserve a POST.  Restricted to the codes ``ngx.redirect`` accepts.
    :param identity_proof_secret_name: Secret, in the route's namespace, whose
        ``IDENTITY_PROOF_SECRET_KEY`` the gateway sends the application in
        ``X-Gateway-Secret`` (``add_gateway_proof.lua``).  Give each application
        its own Secret holding only that key, because the controller copies every
        key into the plugin config.  Attach it to every route that runs
        openid-connect for the application, and to no route with another
        upstream, which would receive the secret.  The Secret has to exist first:
        the controller rejects the whole ApisixRoute while it is missing.  Deploy
        this, and check that it took effect, before the application requires the
        header (``MITOL_APIGATEWAY_PROOF_SECRETS`` in mitol-apigateway).  Works
        on ApisixRoute only: the Gateway API path drops ``secretRef``.  ``None``
        sends nothing.

    :returns: A ``serverless-pre-function`` plugin config to attach to routes.
    :rtype: OLApisixPluginConfig
    """
    # Checked rather than left to the annotation: the `Literal` above documents
    # the contract but nothing enforces it at runtime.  APISIX will not catch it
    # either -- the block this travels in is not part of serverless-pre-function's
    # schema -- so an unchecked bad value would first surface as a 500 on live
    # traffic.  Raising here moves that to `pulumi preview`.
    if canonical_redirect_status not in NGX_REDIRECT_STATUSES:
        msg = (
            f"canonical_redirect_status must be one of {NGX_REDIRECT_STATUSES}, "
            f"got {canonical_redirect_status}: ngx.redirect rejects anything else."
        )
        raise ValueError(msg)

    # guard_max_age is the counter's init_ttl, and ngx.shared.DICT treats 0 as
    # "never expires": a session_state would stay refused until the pod restarts.
    if guard_max_age < 1:
        msg = f"guard_max_age must be at least 1 second, got {guard_max_age}."
        raise ValueError(msg)
    if max_restarts_per_session_state < 1:
        msg = (
            "max_restarts_per_session_state must be at least 1, got "
            f"{max_restarts_per_session_state}: 0 would refuse every recovery."
        )
        raise ValueError(msg)

    # Order matters and is load-bearing: serverless/init.lua stops at the first
    # function returning a code, so the origin has to be canonical before the
    # recovery function decides whether to redirect back into the login flow.
    functions = [OIDC_ERROR_RECOVERY_LUA]
    if canonical_https_redirect:
        functions.insert(0, CANONICAL_HTTPS_REDIRECT_LUA)
    if identity_proof_secret_name:
        functions.append(ADD_GATEWAY_PROOF_LUA)
    return OLApisixPluginConfig(
        name="serverless-pre-function",
        secretRef=identity_proof_secret_name,
        # rewrite rather than the plugin's default access phase: openid-connect
        # also runs in rewrite, and serverless-pre-function's priority (10000)
        # outranks it (2599), so this gets to normalise the origin and inspect
        # the callback before the plugin reads either.  In the access phase it
        # would run after openid-connect had already built its redirect_uri and
        # failed.
        config={
            "phase": "rewrite",
            "functions": functions,
            "canonical_https_redirect": {"status": canonical_redirect_status},
            "oidc_error_recovery": {
                # `is None`, not `or`: an explicit empty list means "recover
                # nothing", and `or` would quietly turn that back into the
                # default.
                "recoverable_errors": (
                    ["temporarily_unavailable"]
                    if recoverable_errors is None
                    else recoverable_errors
                ),
                "session_cookie_names": list(session_cookie_names),
                "guard_cookie_name": guard_cookie_name,
                "guard_max_age": guard_max_age,
                "restart_dict_name": OIDC_RECOVERY_SHARED_DICT,
                "max_restarts": max_restarts_per_session_state,
            },
        },
    )


def gateway_global_pre_function_plugin(
    header_names: Sequence[str] = GATEWAY_IDENTITY_HEADERS,
    alias_header_names: Sequence[str] = GATEWAY_IDENTITY_HEADER_ALIASES,
) -> OLApisixPluginConfig:
    """Build the cluster's one global ``serverless-pre-function``.

    The ingress controller flattens every ApisixGlobalRule into a single
    plugin-name-keyed map, so anything that has to run on every route ahead of
    openid-connect goes into this function list rather than a second rule.

    **Canonical origin on OIDC routes** (``canonical_https_redirect.lua`` with
    ``require_openid_connect``).  ``oidc_gateway_pre_function_plugin`` runs the
    same function, but only for applications that attach it.  As of 2026-10-01
    the production OIDC routes of airbyte, dagster, ol-analytics, opik, gwarek,
    celery-monitoring and learn-ai did not, and the hosts probed answered plain
    HTTP with an OIDC session cookie over cleartext and without ``Secure``, and
    sent Keycloak an ``http://`` redirect_uri.  Running it here covers every
    OIDC route in the cluster, including routes created outside Pulumi.  It is
    scoped to routes carrying openid-connect because those are the ones that
    mint a session and a redirect_uri from the request origin; leaving every
    other route alone means this changes nothing that was not broken.  The
    status is the 308 the per-application function also defaults to.

    **Identity-header strip** (``strip_client_identity_headers.lua``).  Clears
    the gateway's own identity headers when a client supplies them.

    The openid-connect plugin sets X-Userinfo, X-ID-Token, X-Raw-ID-Token and
    X-Refresh-Token from a verified session, and clears any inbound copy before
    it does -- but only on the routes it is attached to.  Every other route on
    an OIDC host
    forwards the client's version untouched, and mitol-apigateway's middleware
    authenticates off X-Userinfo without asking whether the gateway or the
    caller wrote it.  Two such routes exist today: mitxonline's
    ``/static/hash.txt`` and learn-ai's ``canvas_*`` endpoints.  Neither is
    reachable as a forgery right now -- Granian's static mount answers
    ``/static/*`` before Django's middleware runs, and the canvas routes sit
    behind ``key-auth``, which rejects an unkeyed request at the gateway -- but
    both depend on something other than the trust boundary to hold, and the
    canvas exception only holds against callers without the Canvas API key.

    **This belongs on an ``ApisixGlobalRule``, not on a shared plugin config.**
    The routes it needs to cover are precisely the ones nobody remembered to
    attach a plugin to, and APISIX keys plugins by name when merging a plugin
    config into a route: a route carrying ``oidc_gateway_pre_function_plugin``
    -- which is every OIDC route -- overrides the shared config's
    ``serverless-pre-function`` wholesale rather than running both.  Attaching
    this there would leave it running only where it is least needed.  A global
    rule has neither problem: it runs after route matching but before the
    matched route's rewrite and access phases
    (``apisix/init.lua http_access_phase``), so it lands ahead of
    openid-connect (rewrite, priority 2599) on every route in the cluster.

    ``proxy-rewrite``'s ``headers.remove`` would express the same thing
    declaratively and is the wrong tool here: its rewrite handler
    unconditionally runs ``ngx.req.set_uri`` on a ``uri_safe_encode``'d path
    whether or not a rewrite was asked for, so putting it in a global rule
    would re-encode the URI of every request in the cluster before each
    route's own ``proxy-rewrite`` got to it.

    Each name is cleared in both its dash and its underscore spelling.  APISIX
    runs nginx with ``underscores_in_headers on``, so ``X_Userinfo`` is a
    header in its own right that reaches the upstream, and Django folds it onto
    the same ``HTTP_X_USERINFO`` the middleware reads.  Clearing only the dash
    spelling would leave the hole open under a different name -- as upstream's
    own clear in ``openid-connect.lua`` does.

    X-Access-Token gets only that second half.  Its dash spelling stays,
    because Tika takes it from clients as a shared secret, but its other
    spellings are cleared, because openid-connect clears only the dash one and
    ``X_Access_Token`` would otherwise reach an app that reads the gateway's
    access token.

    :param header_names: Headers to clear in every separator spelling.
        Defaults to ``GATEWAY_IDENTITY_HEADERS``, which deliberately omits
        X-Access-Token and Authorization -- see the constant for why.
    :param alias_header_names: Headers to clear in every separator spelling
        but their own.  Defaults to ``GATEWAY_IDENTITY_HEADER_ALIASES``.

    :returns: A ``serverless-pre-function`` plugin config for a global rule.
    :rtype: OLApisixPluginConfig
    """
    return OLApisixPluginConfig(
        name="serverless-pre-function",
        secretRef=None,
        config={
            # rewrite, matching oidc_gateway_pre_function_plugin: the access
            # phase would run after openid-connect had already read the
            # request.
            "phase": "rewrite",
            # Redirect first: serverless/init.lua stops at the first function
            # returning a code, and a redirected request needs no header strip.
            "functions": [
                CANONICAL_HTTPS_REDIRECT_LUA,
                STRIP_CLIENT_IDENTITY_HEADERS_LUA,
            ],
            "canonical_https_redirect": {
                "status": 308,
                "require_openid_connect": True,
            },
            "identity_header_strip": {
                "headers": list(header_names),
                "alias_headers": list(alias_header_names),
            },
        },
    )


class OLApisixRouteConfig(BaseModel):
    """Configuration for a single ApisixRoute rule (legacy CRD path)."""

    route_name: str
    priority: int = 0
    shared_plugin_config_name: str | None = None
    plugins: list[OLApisixPluginConfig | dict[str, Any]] = []
    hosts: list[str] = []
    paths: list[str] = []
    # Optional ApisixRoute ``match.exprs`` entries for matching on headers,
    # query args, cookies, etc. in addition to host/path. Each entry follows the
    # ApisixRoute v2 schema, e.g.
    # ``{"subject": {"scope": "Header", "name": "Authorization"},
    #    "op": "RegexMatch", "value": ".+"}``.
    # Ref: https://apisix.apache.org/docs/ingress-controller/concepts/apisix_route/#advanced-route-matching
    exprs: list[dict[str, Any]] | None = None
    backend_service_name: str | None = None
    backend_service_port: str | NonNegativeInt | None = None
    # Ref: https://apisix.apache.org/docs/ingress-controller/concepts/apisix_route/#service-resolution-granularity
    backend_resolve_granularity: Literal["endpoint", "service"] = "service"
    upstream: str | None = None
    websocket: bool = False
    timeout_connect: str = "60s"
    timeout_read: str = "60s"
    timeout_send: str = "60s"

    @field_validator("timeout_connect", "timeout_read", "timeout_send")
    @classmethod
    def validate_timeout(cls, v: str) -> str:
        """Ensure that the timeout value is a non-negative integer followed by 's'."""
        if not v.endswith("s") or not v[:-1].isdigit() or int(v[:-1]) <= 0:
            msg = "Timeout must be a positive integer greater than 0 followed by 's' (e.g. '60s')"
            raise ValueError(msg)
        return v

    @field_validator("plugins")
    @classmethod
    def ensure_request_id_plugin(
        cls, v: list[OLApisixPluginConfig | dict[str, Any]]
    ) -> list[OLApisixPluginConfig | dict[str, Any]]:
        """
        Ensure that the request-id plugin is always added to the plugins list
        """
        if not any(
            (plugin.get("name") if isinstance(plugin, dict) else plugin.name)
            == "request-id"
            for plugin in v
        ):
            v.append(
                OLApisixPluginConfig(
                    name="request-id",
                    secretRef=None,
                    config={"include_in_response": True},
                )
            )
        return v

    @model_validator(mode="after")
    def check_backend_or_upstream(self) -> "OLApisixRouteConfig":
        """Ensure that either upstream or backend service details are provided, not both."""
        upstream: str | None = self.upstream
        backend_service_name: str | None = self.backend_service_name
        backend_service_port: str | NonNegativeInt | None = self.backend_service_port

        if upstream is not None:
            if backend_service_name is not None or backend_service_port is not None:
                msg = "If 'upstream' is provided, 'backend_service_name' and 'backend_service_port' must not be provided."
                raise ValueError(msg)
        elif backend_service_name is None or backend_service_port is None:
            msg = "If 'upstream' is not provided, both 'backend_service_name' and 'backend_service_port' must be provided."
            raise ValueError(msg)
        return self


class OLApisixRoute(ComponentResource):
    """
    Route configuration for apisix
    Defines and creates an "ApisixRoute" resource in the k8s cluster
    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        route_configs: list[OLApisixRouteConfig],
        k8s_namespace: str,
        k8s_labels: dict[str, str],
        ingress_class_name: str = "apache-apisix",
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLApisixRoute component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLApisixRoute", name, None, opts
        )

        resource_options = ResourceOptions(parent=self).merge(opts)

        self.apisix_route_resource = kubernetes.apiextensions.CustomResource(
            f"OLApisixRoute-{name}",
            api_version="apisix.apache.org/v2",
            kind="ApisixRoute",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=name,
                labels=k8s_labels,
                namespace=k8s_namespace,
            ),
            spec={
                "ingressClassName": ingress_class_name,
                "http": self.__build_route_list(route_configs),
            },
            opts=resource_options.merge(ResourceOptions(delete_before_replace=True)),
        )

    @classmethod
    def __build_route_list(
        cls, route_configs: list[OLApisixRouteConfig]
    ) -> list[dict[str, Any]]:
        routes = []
        for route_config in route_configs:
            route: dict[str, Any] = {
                "name": route_config.route_name,
                "priority": route_config.priority,
                "plugins": [
                    p
                    if isinstance(p, dict)
                    else p.model_dump(by_alias=True, exclude_none=True)
                    for p in route_config.plugins
                ],
                "match": {
                    "hosts": route_config.hosts,
                    "paths": route_config.paths,
                    **({"exprs": route_config.exprs} if route_config.exprs else {}),
                },
                "websocket": route_config.websocket,
                "timeout": {
                    "connect": route_config.timeout_connect,
                    "send": route_config.timeout_send,
                    "read": route_config.timeout_read,
                },
            }
            if route_config.shared_plugin_config_name is not None:
                route["plugin_config_name"] = route_config.shared_plugin_config_name
            if route_config.upstream:
                route["upstreams"] = [{"name": route_config.upstream}]
            else:
                route["backends"] = [
                    {
                        "serviceName": route_config.backend_service_name,
                        "servicePort": route_config.backend_service_port,
                        "resolveGranularity": route_config.backend_resolve_granularity,
                    }
                ]
            routes.append(route)
        return routes


class OLApisixOIDCVaultCredentials(BaseModel):
    """The openid-connect plugin's client credentials come from Vault.

    OLApisixOIDCResources writes them into a per-application Secret through
    VSO (OLVaultK8SSecret), rendering the plugin keys from the Keycloak
    client's fields at ``path``.
    """

    # forbid: a misspelled field, or a field of the other variant, is an error
    # rather than a silently dropped value.
    model_config = ConfigDict(extra="forbid")

    source: Literal["vault"] = "vault"
    vaultauth: str = Field(min_length=1)
    mount: str = "secret-operations"
    mount_type: Literal["kv-v1", "kv-v2"] = "kv-v1"
    path: str


class OLApisixOIDCSecretCredentials(BaseModel):
    """The openid-connect plugin's client credentials are in a Secret that
    already exists in the application's namespace, for clusters without Vault.

    Nothing checks its contents: whoever creates it has to write the plugin
    keys ``bridge.lib.constants.oidc_secret_data`` returns, ``session.secret``
    included when ``oidc_use_session_secret``.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["existing_secret"] = "existing_secret"
    secret_name: str = Field(min_length=1)


class OLApisixOIDCConfig(BaseModel):
    """Configuration for APISIX OIDC authentication resources.

    Holds the OIDC plugin settings and where the plugin's client credentials
    come from. Either way the Secret the plugin reads has to carry the keys
    ``bridge.lib.constants.oidc_secret_data`` returns (``client_id``,
    ``client_secret``, ``realm``, ``discovery``, and ``session.secret`` when
    ``oidc_use_session_secret``).
    """

    application_name: str
    k8s_labels: dict[str, str] = {}
    k8s_namespace: str
    credentials: Annotated[
        OLApisixOIDCVaultCredentials | OLApisixOIDCSecretCredentials,
        Field(discriminator="source"),
    ]

    # Seconds before expiry at which the plugin refreshes the session's access
    # token; see FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS.  0 is the
    # plugin's own default, so it is only emitted when set.
    oidc_access_token_expires_leeway: NonNegativeInt = 0
    oidc_bearer_only: bool = False
    oidc_introspection_endpoint_auth_method: str = "client_secret_basic"
    oidc_logout_path: str = "/logout/oidc"
    oidc_post_logout_redirect_uri: str = "/"
    oidc_renew_access_token_on_expiry: bool = True
    oidc_scope: str = "openid profile email organization:*"
    oidc_session_contents: dict[str, bool] = {
        "access_token": True,
        "enc_id_token": True,
        "id_token": True,
        "user": True,
    }
    oidc_session_cookie_domain: str | None = None
    # None leaves lua-resty-session's default cookie name ("session") in
    # place. Applications that share a parent domain with other environments
    # or other applications should set an explicit, environment-scoped name so
    # their session cookies stay distinct in the browser's cookie jar.
    oidc_session_cookie_name: str | None = None
    # lua-resty-session leaves Secure off unless asked, so without this the
    # session cookie the gateway issues after login would be sent by the
    # browser on any plain-HTTP request to the cookie's domain (hq#14077).
    # Every deployed OIDC host is HTTPS-only, and so is the local-dev stack
    # that uses this component, so no caller needs it off; the field exists to
    # make that a choice.
    oidc_session_cookie_secure: bool = True
    # lua-resty-session 4.x already defaults to HttpOnly and SameSite=Lax.
    # They are emitted anyway so the cookie's attributes are read off the
    # rendered route, not off whichever library version the gateway runs.
    oidc_session_cookie_http_only: bool = True
    oidc_session_cookie_same_site: Literal["Strict", "Lax", "None", "Default"] = "Lax"
    oidc_session_absolute_timeout: NonNegativeInt = 0
    # None leaves lua-resty-session's compiled-in defaults (900s idling /
    # 3600s rolling) untouched for callers that haven't opted in. 0
    # explicitly disables that check, deferring to absolute_timeout (see
    # oidc_session_absolute_timeout) and the upstream Keycloak SSO session.
    oidc_session_idling_timeout: NonNegativeInt | None = None
    oidc_session_rolling_timeout: NonNegativeInt | None = None
    oidc_ssl_verify: bool = True
    # Seconds the plugin waits on each call to the provider (the token
    # exchange, userinfo, discovery). None leaves the plugin's default, 3.
    oidc_timeout: PositiveInt | None = None
    # What the plugin forwards to the upstream.  X-Userinfo (base64 JSON, keyed
    # by ``sub``) is the identity every Django app authenticates off through
    # mitol-apigateway.  The tokens are opt-in: an upstream that never reads
    # X-Access-Token or X-ID-Token should not receive a credential it could
    # leak into logs or replay.  The plugin's own defaults forward all three.
    # X-Raw-ID-Token and X-Refresh-Token are always off.
    oidc_set_userinfo_header: bool = True
    oidc_set_access_token_header: bool = False
    oidc_set_id_token_header: bool = False
    # Sends code_challenge (S256) on the authorization request and
    # code_verifier on the token request. Keycloak accepts both from a client
    # that does not require PKCE, so this has to be on, and deployed in every
    # stack sharing a client, before that client gets
    # pkce_code_challenge_method="S256".
    oidc_use_pkce: bool = True
    oidc_use_session_secret: bool = True


class OLApisixOIDCResources(ComponentResource):
    """
    The client-credential Secret behind one application's APISIX
    openid-connect routes, and the plugin block those routes attach.

    Creates an OLVaultK8SSecret for OLApisixOIDCVaultCredentials; for
    OLApisixOIDCSecretCredentials it creates nothing and points the plugin at
    the named Secret. get_full_oidc_plugin_config() returns the openid-connect
    entry for an OLApisixRoute's plugins; this component does not create the
    routes.
    """

    def __init__(
        self,
        name: str,
        oidc_config: OLApisixOIDCConfig,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLApisixOIDCResources component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLApisixOIDCResources", name, None, opts
        )

        resource_options = ResourceOptions(parent=self).merge(opts)

        self.oidc_secrets: OLVaultK8SSecret | None = None
        match oidc_config.credentials:
            case OLApisixOIDCSecretCredentials(secret_name=secret_name):
                self.secret_name = secret_name
            case OLApisixOIDCVaultCredentials() as vault:
                self.secret_name = (
                    f"ol-apisix-{oidc_config.application_name}-oidc-secrets"
                )
                self.oidc_secrets = OLVaultK8SSecret(
                    f"{oidc_config.application_name}-oidc-secrets",
                    resource_config=OLVaultK8SStaticSecretConfig(
                        dest_secret_labels=oidc_config.k8s_labels,
                        dest_secret_name=self.secret_name,
                        exclude_raw=True,
                        excludes=[".*"],
                        labels=oidc_config.k8s_labels,
                        mount=vault.mount,
                        mount_type=vault.mount_type,
                        name=self.secret_name,
                        namespace=oidc_config.k8s_namespace,
                        path=vault.path,
                        refresh_after="1m",
                        # A fresh dict typed like the parameter (dict is
                        # invariant, so the dict[str, str] oidc_secret_data
                        # returns can't be passed as is).
                        templates={
                            **oidc_secret_data(
                                {
                                    field: f'{{{{ get .Secrets "{field}" }}}}'
                                    for field in OIDC_VAULT_FIELDS
                                },
                                include_session_secret=oidc_config.oidc_use_session_secret,
                            )
                        },
                        vaultauth=vault.vaultauth,
                    ),
                    opts=resource_options.merge(
                        ResourceOptions(delete_before_replace=True)
                    ),
                )
            case _ as unhandled:
                assert_never(unhandled)

        session_config: dict[str, Any] = {}
        # Flat session.cookie_domain, per the openid-connect plugin's
        # lua-resty-session 4.x schema on the pinned APISIX 3.17.0 (chart
        # 2.15.0). The nested session.cookie.domain form was the pre-3.17.0
        # shape; on 3.17.0+ it is a silent no-op since lua-resty-session 4.x
        # only reads the flat key.
        if oidc_config.oidc_session_cookie_domain:
            session_config.setdefault("session", {})["cookie_domain"] = (
                oidc_config.oidc_session_cookie_domain
            )

        # Flat session.cookie_name, same lua-resty-session 4.x schema as
        # cookie_domain above. Defaults to "session" in the plugin when unset.
        if oidc_config.oidc_session_cookie_name:
            session_config.setdefault("session", {})["cookie_name"] = (
                oidc_config.oidc_session_cookie_name
            )

        # Always emitted, so the session block now exists for every caller.
        # That block already reaches APISIX for all of them anyway: the
        # secretRef merges session.secret into it.
        session_config.setdefault("session", {}).update(
            cookie_secure=oidc_config.oidc_session_cookie_secure,
            cookie_http_only=oidc_config.oidc_session_cookie_http_only,
            cookie_same_site=oidc_config.oidc_session_cookie_same_site,
        )

        if oidc_config.oidc_session_absolute_timeout:
            session_config.setdefault("session", {})["absolute_timeout"] = (
                oidc_config.oidc_session_absolute_timeout
            )

        # Flat session.* keys, per the openid-connect plugin's lua-resty-session
        # 4.x schema (session.cookie.lifetime above is a deprecated 3.x alias
        # APISIX maps to absolute_timeout at runtime). Unlike cookie_lifetime,
        # 0 is a meaningful explicit value here (disables that timeout check),
        # so these are only emitted when the caller actually set them.
        if oidc_config.oidc_session_idling_timeout is not None:
            session_config.setdefault("session", {})["idling_timeout"] = (
                oidc_config.oidc_session_idling_timeout
            )

        if oidc_config.oidc_session_rolling_timeout is not None:
            session_config.setdefault("session", {})["rolling_timeout"] = (
                oidc_config.oidc_session_rolling_timeout
            )

        self.base_oidc_config = {
            "scope": oidc_config.oidc_scope,
            "bearer_only": oidc_config.oidc_bearer_only,
            "introspection_endpoint_auth_method": oidc_config.oidc_introspection_endpoint_auth_method,
            "ssl_verify": oidc_config.oidc_ssl_verify,
            "renew_access_token_on_expiry": oidc_config.oidc_renew_access_token_on_expiry,
            "logout_path": oidc_config.oidc_logout_path,
            "post_logout_redirect_uri": oidc_config.oidc_post_logout_redirect_uri,
            "use_pkce": oidc_config.oidc_use_pkce,
            "set_userinfo_header": oidc_config.oidc_set_userinfo_header,
            "set_access_token_header": oidc_config.oidc_set_access_token_header,
            "set_id_token_header": oidc_config.oidc_set_id_token_header,
            "set_raw_id_token_header": False,
            "set_refresh_token_header": False,
            **session_config,
            **(
                {"timeout": oidc_config.oidc_timeout}
                if oidc_config.oidc_timeout is not None
                else {}
            ),
        }

        if oidc_config.oidc_access_token_expires_leeway:
            self.base_oidc_config["access_token_expires_leeway"] = (
                oidc_config.oidc_access_token_expires_leeway
            )

        if oidc_config.oidc_session_contents:
            self.base_oidc_config["session_contents"] = (
                oidc_config.oidc_session_contents
            )

    def get_base_oidc_config(self, unauth_action: str) -> dict[str, Any]:
        """Return the base OIDC configuration dictionary."""
        return {
            **self.base_oidc_config,
            "unauth_action": unauth_action,
        }

    def get_full_oidc_plugin_config(self, unauth_action: str) -> dict[str, Any]:
        """Return the full OIDC plugin configuration dictionary for Apisix."""
        return {
            "name": "openid-connect",
            "enable": True,
            "secretRef": self.secret_name,
            "config": {
                **self.get_base_oidc_config(unauth_action),
            },
        }


class OLApisixOIDCRouteGroup(BaseModel):
    """The paths one OIDC resource's routes answer on, and what follows from them.

    The openid-connect plugin compares ``logout_path`` against the request URI
    *before* any proxy-rewrite, so a group served under a path prefix needs the
    prefix in its logout path, in the ``logout-redirect`` route's target, and in
    its post-logout landing.  Setting those by hand in each place is how a
    prefixed group ended up redirecting to the unprefixed group's plugin and
    leaving its own logout settings dead.  Deriving all of them from ``hosts``
    and ``path_prefix`` keeps a prefixed and an unprefixed group from drifting.

    There is no callback path to keep in step: the plugin derives
    ``redirect_uri`` per request by appending ``/.apisix/redirect`` to the
    login URI, which the ``reqauth`` patterns already match.
    """

    model_config = ConfigDict(extra="forbid")

    # The first host is the one the post-logout landing is served from.
    hosts: list[str] = Field(min_length=1)
    # Without slashes, e.g. "learn"; empty for an unprefixed group.
    path_prefix: str = Field(default="", pattern=r"^[^/]*$")
    # Paths under the prefix that require a login, e.g. ["/login", "/login/*"].
    login_paths: list[str] = []
    # Further spellings under the prefix that redirect onto ``logout_path``,
    # e.g. ["/logout", "/logout/"] for an application with no logout view.
    logout_entry_paths: list[str] = []
    # None lands on the group's own /logout/ under its prefix.
    post_logout_redirect_uri: str | None = None

    def path(self, path: str) -> str:
        """Return ``path`` under this group's prefix."""
        return f"/{self.path_prefix}{path}" if self.path_prefix else path

    @property
    def logout_path(self) -> str:
        """The request URI the openid-connect plugin performs a logout on."""
        return self.path("/logout/oidc")

    @property
    def post_logout_uri(self) -> str:
        """Where Keycloak sends the browser once the session is ended."""
        return (
            self.post_logout_redirect_uri
            or f"https://{self.hosts[0]}{self.path('/logout/')}"
        )

    def route_configs(  # noqa: PLR0913
        self,
        oidc: OLApisixOIDCResources,
        *,
        backend_service_name: str,
        backend_service_port: str | NonNegativeInt,
        backend_resolve_granularity: Literal["endpoint", "service"] = "service",
        shared_plugin_config_name: str | None = None,
        route_name_prefix: str = "",
        passauth_priority: int = 0,
        priority: int = 10,
        rewrite_plugins: Sequence[OLApisixPluginConfig | dict[str, Any]] = (),
        extra_plugins: Sequence[OLApisixPluginConfig | dict[str, Any]] = (),
        exprs: list[dict[str, Any]] | None = None,
    ) -> list[OLApisixRouteConfig]:
        """Return the passauth, logout-redirect and reqauth routes for this group.

        :param oidc: The OIDC resources whose plugin the routes attach.  Built
            from a config carrying this group's ``logout_path`` and
            ``post_logout_uri``.
        :param backend_service_name: Service the routes proxy to.
        :param backend_service_port: Port name or number on that Service.
        :param backend_resolve_granularity: ``"endpoint"`` to proxy to pod IPs
            instead of the Service's ClusterIP.
        :param shared_plugin_config_name: ApisixPluginConfig the routes reference.
        :param route_name_prefix: Prepended to each route name, e.g. "fastly-".
        :param passauth_priority: Priority of the catch-all ``passauth`` route.
        :param priority: Priority of ``logout-redirect`` and ``reqauth``.
        :param rewrite_plugins: Plugins placed before the openid-connect plugin
            on the routes that reach the upstream, e.g. a prefix-stripping
            proxy-rewrite.  ``logout-redirect`` answers with a 302 and never
            reaches the upstream, so it gets none.
        :param extra_plugins: Plugins appended to every route.
        :param exprs: ``match.exprs`` for every route.
        :returns: ``[passauth, logout-redirect, reqauth]``.
        :rtype: list[OLApisixRouteConfig]
        """
        common: dict[str, Any] = {
            "hosts": self.hosts,
            "exprs": exprs,
            "shared_plugin_config_name": shared_plugin_config_name,
            "backend_service_name": backend_service_name,
            "backend_service_port": backend_service_port,
            "backend_resolve_granularity": backend_resolve_granularity,
        }
        return [
            OLApisixRouteConfig(
                route_name=f"{route_name_prefix}passauth",
                priority=passauth_priority,
                paths=[self.path("/*")],
                plugins=[
                    *rewrite_plugins,
                    oidc.get_full_oidc_plugin_config(unauth_action="pass"),
                    *extra_plugins,
                ],
                **common,
            ),
            # "/logout/oidc/*" is a prefix match on "/logout/oidc/" and does not
            # match "/logout/oidc" itself, which falls through to passauth, whose
            # plugin performs the logout.  Listing the bare logout path here
            # would redirect it to itself forever.
            OLApisixRouteConfig(
                route_name=f"{route_name_prefix}logout-redirect",
                priority=priority,
                paths=[
                    *(self.path(p) for p in self.logout_entry_paths),
                    self.path("/logout/oidc/*"),
                ],
                plugins=[
                    OLApisixPluginConfig(
                        name="redirect", config={"uri": self.logout_path}
                    ),
                    *extra_plugins,
                ],
                **common,
            ),
            OLApisixRouteConfig(
                route_name=f"{route_name_prefix}reqauth",
                priority=priority,
                paths=[self.path(p) for p in self.login_paths],
                plugins=[
                    *rewrite_plugins,
                    oidc.get_full_oidc_plugin_config(unauth_action="auth"),
                    *extra_plugins,
                ],
                **common,
            ),
        ]


def learn_session_oidc_config(  # noqa: PLR0913
    session: LearnSession,
    route_group: OLApisixOIDCRouteGroup,
    *,
    application_name: str,
    k8s_namespace: str,
    k8s_labels: dict[str, str],
    credentials: OLApisixOIDCVaultCredentials | OLApisixOIDCSecretCredentials,
    set_access_token_header: bool = False,
    set_id_token_header: bool = False,
) -> OLApisixOIDCConfig:
    """Return the OIDC config for a route group that shares MIT Learn's session.

    Everything that decides whether one participant accepts a cookie another
    wrote comes from ``session``; only the logout settings, which depend on
    where the group is served, come from ``route_group``.  Which tokens reach
    the upstream is per participant: the session stores all of them either
    way, so forwarding a header to one group's upstream changes nothing for
    another's.

    :param session: The shared MIT Learn session for this environment.
    :param route_group: Where this resource's routes are served.
    :param application_name: Names the resource's credential Secret.
    :param k8s_namespace: Namespace the routes live in.
    :param k8s_labels: Labels for the credential Secret.
    :param credentials: Where the plugin's client credentials come from.  Vault
        credentials have to name the shared client's path.
    :param set_access_token_header: Forward X-Access-Token to this group's
        upstream.
    :param set_id_token_header: Forward X-ID-Token to this group's upstream.
    :returns: The config to hand to ``OLApisixOIDCResources``.
    :rtype: OLApisixOIDCConfig
    """
    if (
        isinstance(credentials, OLApisixOIDCVaultCredentials)
        and credentials.path != session.vault_path
    ):
        msg = (
            f"The MIT Learn session is encrypted with {session.vault_path}'s "
            f"session secret; {credentials.path} cannot read it."
        )
        raise ValueError(msg)
    return OLApisixOIDCConfig(
        application_name=application_name,
        k8s_labels=k8s_labels,
        k8s_namespace=k8s_namespace,
        credentials=credentials,
        oidc_logout_path=route_group.logout_path,
        oidc_post_logout_redirect_uri=route_group.post_logout_uri,
        oidc_access_token_expires_leeway=FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS,
        oidc_scope=session.scope,
        oidc_session_contents=dict(session.session_contents),
        oidc_session_absolute_timeout=session.absolute_timeout_seconds,
        oidc_session_idling_timeout=session.idling_timeout_seconds,
        oidc_session_rolling_timeout=session.rolling_timeout_seconds,
        oidc_session_cookie_domain=session.cookie_domain,
        oidc_session_cookie_name=session.cookie_name,
        oidc_use_session_secret=True,
        oidc_set_access_token_header=set_access_token_header,
        oidc_set_id_token_header=set_id_token_header,
    )


# Ref: https://apisix.apache.org/docs/ingress-controller/references/apisix_pluginconfig_v2/
class OLApisixSharedPluginsConfig(BaseModel):
    """Configuration for OLApisixSharedPlugins.

    Defines the plugin list that will be materialised as both a v2
    ApisixPluginConfig (for legacy ApisixRoute/Ingress) and a v1alpha1
    PluginConfig, unless ``render_only`` is set.
    """

    application_name: str
    resource_suffix: str = "shared-plugins"
    # Build ``plugin_list`` without creating either CR.  For an application
    # whose routes are all Gateway API HTTPRoutes: OLApisixHTTPRoute merges
    # ``plugin_list`` into a PluginConfig of its own per route, so nothing
    # references the shared CRs by name.  Leave it off for anything that passes
    # ``resource_name`` to an ApisixRoute/Ingress, or that references the name
    # from outside Pulumi (marimo_data's per-notebook routes).
    render_only: bool = False
    enable_defaults: bool = True
    # Origins the cors default plugin will echo back with
    # Access-Control-Allow-Credentials: true.  Required whenever
    # ``enable_defaults`` is set -- there is deliberately no default.  This used
    # to be the APISIX wildcard "**", which reflects whatever Origin the browser
    # sent *and* allows credentials, so any origin a user's cookies were sent to
    # could read authenticated JSON off every OIDC host.  Pass the same list the
    # application declares to its own framework (Django's
    # CORS_ALLOWED_ORIGINS / CSRF_ALLOWED_ORIGINS, Open edX's
    # CORS_ORIGIN_WHITELIST) so the gateway and the app agree; the gateway's
    # headers are what the browser actually enforces.
    #
    # Each entry must be a bare origin (scheme://host[:port]); wildcards, "null"
    # and anything with a path are rejected -- see CORS_ORIGIN_PATTERN.
    #
    # An empty list omits the cors plugin entirely, which is the right answer
    # for a service whose only callers are same-origin browsers or
    # server-to-server clients: the gateway then adds no Access-Control-*
    # headers of its own.  It does not strip the upstream's, so an application
    # that sets CORS headers itself (django-cors-headers, say) still grants
    # whatever it allows on simple, non-preflighted requests.
    cors_allow_origins: list[str] | None = None
    # Attach the opentelemetry plugin (OTLP trace export) to every route that
    # references this shared plugin config.  Automatically disabled on CI, where
    # the plugin is not loaded into APISIX and the Grafana Alloy collector does
    # not exist (see infrastructure/aws/eks/apisix_official.py).  A route that
    # references a plugin APISIX has not loaded is rejected, so the route-level
    # attachment must be gated to match the cluster-level plugin enablement.
    enable_opentelemetry: bool = True
    # Attach the gzip response-compression plugin.  On by default everywhere:
    # the plugin was loaded cluster-wide but referenced by no route for a long
    # time, so every shared-gateway response went out uncompressed.  Production
    # was gated behind a non-production soak until the CPU cost could be
    # measured; at 1.8 MB/s peak gateway egress, comp_level 1 costs a few
    # hundredths of a core, so the gate is gone.  Pass False to opt out an
    # application whose responses stream incrementally under a compressible
    # content type -- gzip buffering would delay their first byte.
    enable_gzip: bool = True
    # Drop every ``cors`` entry from the rendered plugins, the default one and
    # any a caller passes in ``plugins``.  For the default alone this is the same
    # as ``cors_allow_origins=[]``, and when False no origin list is required.
    # An internal tool reached through one host and authenticated by an
    # APISIX-managed session cookie (Dagster, Airbyte, Leek, gwarek) has no
    # cross-origin caller to serve, so referencing this config to pick up
    # prometheus/opentelemetry/gzip must not also grant it an origin policy.
    enable_cors: bool = True
    k8s_labels: dict[str, str] = {}
    k8s_namespace: str
    # Either raw CRD dicts or OLApisixPluginConfig objects; the component
    # normalises the latter to dicts before rendering.
    plugins: list[dict[str, Any] | OLApisixPluginConfig] = []
    # Per-client-IP rate limiting as a DDoS backstop.  Opt-in (default off) so
    # that enabling it on one application does not change the behaviour of the
    # other services that share this component.  Both plugins default to their
    # local (node-local shared memory) policy here, so the effective ceiling
    # scales with the gateway replica count -- at 11 replicas a single IP
    # spread across pods gets roughly 11x the per-pod rate before it is
    # throttled.  This is intended to blunt single-source floods, not to
    # replace edge/volumetric protection; a cluster-wide cap is available via
    # each plugin's ``policy: redis``/``redis-cluster`` option (or
    # limit-count), just not configured by this component today.
    enable_rate_limiting: bool = False
    # Key used to bucket requests.  ``remote_addr`` is the TCP peer, which is the
    # real client only because the NLB preserves client IPs
    # (preserve_client_ip.enabled in apisix_official.py).  trustedAddresses does
    # not rewrite it, so a request relayed through Fastly is keyed on the Fastly
    # edge address and shares that bucket with everyone behind it.
    rate_limit_key: str = "remote_addr"
    rate_limit_rejected_code: int = Field(default=429, ge=200, le=599)
    # Thresholds are ~10x the observed worst-case single browser IP.  Measured
    # from 30d of APISIX access logs for api.learn.mit.edu: the busiest
    # legitimate browser client sustained ~5 req/s (304 requests in its peak
    # minute) and accumulated 16.9 request-seconds in that minute, i.e. a mean
    # concurrency of ~0.3.  The headroom is deliberate rather than measured:
    # the browser population is identified by header heuristics, so quieter
    # clients are undercounted, and a large shared-NAT egress point could
    # plausibly exceed a single user by an order of magnitude.  These values
    # target single-source flood abuse, not normal aggregated load.
    # limit-req: leaky-bucket request rate (requests/second) plus burst slack.
    rate_limit_requests_per_second: PositiveInt = 50
    rate_limit_burst: NonNegativeInt = 25
    # limit-conn: maximum concurrent in-flight requests plus burst slack.  Sized
    # for an SPA page load multiplexed over HTTP/2 behind shared NAT, which can
    # briefly hold far more requests open than the mean concurrency suggests.
    rate_limit_max_concurrent: PositiveInt = 100
    rate_limit_concurrent_burst: NonNegativeInt = 50

    @field_validator("cors_allow_origins")
    @classmethod
    def check_cors_origins(cls, origins: list[str] | None) -> list[str] | None:
        """Reject any entry that is not a bare origin APISIX can match."""
        invalid = [o for o in origins or [] if not CORS_ORIGIN_PATTERN.match(o)]
        if invalid:
            msg = (
                f"cors_allow_origins entries must be bare origins "
                f"(scheme://host[:port], lower-case, no path or trailing slash, "
                f"no wildcards); got {invalid!r}"
            )
            raise ValueError(msg)
        return origins

    @model_validator(mode="after")
    def require_explicit_cors_origins(self) -> "OLApisixSharedPluginsConfig":
        """Refuse to render the cors default plugin without an origin list."""
        if (
            self.enable_defaults
            and self.enable_cors
            and self.cors_allow_origins is None
        ):
            msg = (
                f"{self.application_name}: cors_allow_origins is required when "
                "enable_defaults is set. Pass the application's own allowed "
                "origins (the list it gives Django's CORS_ALLOWED_ORIGINS or "
                "equivalent), or [] to attach no cors plugin at all for a "
                "service with no cross-origin browser callers."
            )
            raise ValueError(msg)
        return self


class OLApisixSharedPlugins(ComponentResource):
    """
    Shared plugin configuration for APISIX.

    Creates two Kubernetes CRD resources with the same ``metadata.name``:

    * ``apisix.apache.org/v2 / ApisixPluginConfig`` — consumed by legacy
      ``ApisixRoute`` and ``Ingress`` resources via ``plugin_config_name``.

    * ``apisix.apache.org/v1alpha1 / PluginConfig`` — consumed by Gateway API
      ``HTTPRoute`` resources via ExtensionRef filters (``kind: PluginConfig``).
      The v1alpha1 schema only accepts ``name`` and ``config`` per plugin;
      ``enable: false`` plugins are omitted entirely and ``secretRef`` is dropped.

    Legacy callers pass ``self.resource_name`` to ``OLApisixRouteConfig``;
    Gateway API callers pass the component itself to
    ``OLApisixHTTPRouteConfig(shared_plugins=...)``, which reads
    ``self.plugin_list`` to merge these defaults into each route's own plugins
    (HTTPRoute allows only one ExtensionRef per rule, so the merge has to happen
    here rather than in APISIX).  An application with only Gateway API callers
    sets ``render_only`` so neither CR is created.
    """

    def __init__(
        self,
        name: str,
        plugin_config: OLApisixSharedPluginsConfig,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLApisixSharedPlugins component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLApisixSharedPlugin", name, None, opts
        )

        # APISIX matches the request Origin against this comma-separated list
        # and echoes back only a member of it, so allow_credential stays safe.
        # An empty ``cors_allow_origins`` renders no cors plugin at all -- see
        # the field's comment on OLApisixSharedPluginsConfig.  allow_methods and
        # allow_headers stay at "**": once the origin is pinned they only widen
        # what an already-allowed origin may send.
        __cors_plugins: list[dict[str, Any]] = (
            [
                {
                    "name": "cors",
                    "enable": True,
                    "config": {
                        "allow_origins": ",".join(plugin_config.cors_allow_origins),
                        "allow_methods": "**",
                        "allow_headers": "**",
                        "allow_credential": True,
                    },
                }
            ]
            if plugin_config.cors_allow_origins
            else []
        )

        __default_plugins: list[dict[str, Any]] = [
            {
                "name": "redirect",
                "enable": True,
                "config": {
                    "http_to_https": True,
                },
            },
            *__cors_plugins,
            {
                "name": "response-rewrite",
                "enable": True,
                "config": {
                    "headers": {
                        "set": {
                            "Referrer-Policy": "origin",
                        }
                    },
                },
            },
            {
                "name": "prometheus",
                "enable": True,
                "config": {"prefer_name": True},
            },
        ]

        # Response compression.  APISIX loads the gzip plugin cluster-wide (see
        # the enabled-plugins list in infrastructure/aws/eks/apisix_official.py)
        # but until now it was attached to no route anywhere, so every response
        # through every shared gateway went out uncompressed.  Measured on
        # applications-production 2026-08-05: each JupyterHub
        # notebook_core.<hash>.js fetch was exactly 7,167,719 bytes, byte for
        # byte, on every single request -- ~4.85 GB/day of /static/ on
        # nb.learn.mit.edu alone.  Compressing shrinks both the egress and the
        # body NGINX has to buffer for a slow client, which is the mechanism
        # behind the 2026-07-21 gateway OOM (see the proxy_buffering block in
        # apisix_official.py).
        #
        # Kept out of __default_plugins so an application can opt out on its
        # own -- see ``enable_gzip`` on the config class.
        #
        # ``types`` deliberately lists only text-shaped payloads.  Formats that
        # are already compressed (images, video, woff/woff2, archives) would
        # burn CPU for no gain, and ``text/event-stream`` is excluded so SSE
        # responses are not held back by the compression buffers.
        #
        # ``comp_level`` stays at NGINX's own default of 1 rather than something
        # higher: this attaches to every route on a gateway whose HPA scales on
        # CPU, and level 1 already captures most of the reduction on JS/JSON.
        # Raise it only with gateway CPU headroom in hand.  ``vary`` is on so
        # downstream shared caches key on Accept-Encoding instead of serving a
        # gzipped body to a client that did not ask for one.
        __gzip_plugin: dict[str, Any] = {
            "name": "gzip",
            "enable": True,
            "config": {
                "types": [
                    "application/javascript",
                    "application/json",
                    "application/manifest+json",
                    "application/rss+xml",
                    "application/wasm",
                    "application/x-javascript",
                    "application/xml",
                    "image/svg+xml",
                    "text/css",
                    "text/html",
                    "text/javascript",
                    "text/plain",
                    "text/xml",
                ],
                # Below roughly one MTU the framing overhead outweighs the
                # saving, and APISIX's own default of 20 bytes would compress
                # essentially every response.
                "min_length": 1024,
                "comp_level": 1,
                # 16 x 4 KiB = 64 KiB of compression buffers per in-flight
                # response, deliberately in the same range as the ~72 KiB
                # proxy-buffer budget set in apisix_official.py so the
                # per-request memory footprint stays predictable.
                "buffers": {"number": 16, "size": 4096},
                "vary": True,
            },
        }

        # opentelemetry emits an OTLP trace span per request.  ``always_on`` head
        # sampling exports every span to the Grafana Alloy receiver, which then
        # applies tail sampling (keep errors, keep slow traces, probabilistic
        # remainder) before forwarding to Grafana Cloud (see grafana.py).  The
        # collector address and resource attributes are set cluster-wide via the
        # plugin's plugin_attr block in apisix_official.py.
        __opentelemetry_plugin: dict[str, Any] = {
            "name": "opentelemetry",
            "enable": True,
            "config": {"sampler": {"name": "always_on"}},
        }

        # limit-conn caps concurrent in-flight requests per client; limit-req
        # applies a leaky-bucket request-rate ceiling.  Both set
        # ``allow_degradation`` so that if the plugin's shared-memory store is
        # unavailable the request is allowed through rather than failing closed
        # — a rate-limiting backstop must never become its own outage.
        __rate_limit_plugins: list[dict[str, Any]] = [
            {
                "name": "limit-conn",
                "enable": True,
                "config": {
                    "conn": plugin_config.rate_limit_max_concurrent,
                    "burst": plugin_config.rate_limit_concurrent_burst,
                    "default_conn_delay": 0.1,
                    "key_type": "var",
                    "key": plugin_config.rate_limit_key,
                    "rejected_code": plugin_config.rate_limit_rejected_code,
                    "allow_degradation": True,
                },
            },
            {
                "name": "limit-req",
                "enable": True,
                "config": {
                    "rate": plugin_config.rate_limit_requests_per_second,
                    "burst": plugin_config.rate_limit_burst,
                    "nodelay": True,
                    "key_type": "var",
                    "key": plugin_config.rate_limit_key,
                    "rejected_code": plugin_config.rate_limit_rejected_code,
                    "allow_degradation": True,
                },
            },
        ]

        resource_options = ResourceOptions(parent=self).merge(opts)

        # Defaults first, then the caller's own plugins.  APISIX dispatches by
        # each plugin's registered priority rather than by array position, so
        # the order here is cosmetic -- but keeping the defaults at stable
        # indices means adding a plugin renders as a one-line append in
        # `pulumi preview` instead of shifting every entry down by one.
        plugins: list[dict[str, Any]] = (
            list(__default_plugins) if plugin_config.enable_defaults else []
        )
        # Filtered out of the rendered list rather than lifted out of
        # __default_plugins so the surviving defaults keep their indices for
        # every application that does want cors -- see the note above about
        # `pulumi preview` diffs.
        if not plugin_config.enable_cors:
            plugins = [p for p in plugins if p["name"] != "cors"]
        plugins.extend(
            plugin.model_dump(by_alias=True, exclude_none=True)
            if isinstance(plugin, OLApisixPluginConfig)
            else plugin
            for plugin in plugin_config.plugins
        )
        if plugin_config.enable_rate_limiting:
            plugins.extend(__rate_limit_plugins)

        # Gate on CI to match the cluster-level plugin enablement: APISIX does not
        # load the opentelemetry plugin on CI, so attaching it to a route there
        # would cause the route config to be rejected.
        if (
            plugin_config.enable_opentelemetry
            and parse_stack().env_suffix.lower() != "ci"
        ):
            plugins.append(__opentelemetry_plugin)

        # No stack gate, unlike the opentelemetry check above: APISIX loads gzip
        # in every environment, so this is a per-application choice rather than a
        # correctness constraint.
        if plugin_config.enable_gzip:
            plugins.append(__gzip_plugin)

        self._render_only = plugin_config.render_only
        self._resource_name = (
            f"{plugin_config.application_name}-{plugin_config.resource_suffix}"
        )
        # The rendered plugin list, exposed so OLApisixHTTPRoute can merge these
        # defaults into a route's own plugins.  A single HTTPRoute rule accepts
        # only one ExtensionRef filter, so a Gateway API route cannot reference
        # this config *and* its own PluginConfig the way a legacy ApisixRoute
        # can -- the two lists have to be combined before the CRD is written.
        self.plugin_list: list[OLApisixPluginConfig] = [
            OLApisixPluginConfig(**p) for p in plugins
        ]
        self.shared_plugin_apisix_pluginconfig_resource: (
            kubernetes.apiextensions.CustomResource | None
        ) = None
        self.shared_plugin_pluginconfig_resource: (
            kubernetes.apiextensions.CustomResource | None
        ) = None
        if plugin_config.render_only:
            return
        # v2/ApisixPluginConfig — consumed by legacy ApisixRoute/Ingress resources
        # via ``plugin_config_name`` in the route spec.
        self.shared_plugin_apisix_pluginconfig_resource = (
            kubernetes.apiextensions.CustomResource(
                f"OLApisixSharedPlugin-{self._resource_name}",
                api_version="apisix.apache.org/v2",
                kind="ApisixPluginConfig",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=self._resource_name,
                    labels=plugin_config.k8s_labels,
                    namespace=plugin_config.k8s_namespace,
                ),
                spec={
                    "plugins": plugins,
                },
                opts=resource_options,
            )
        )
        # v1alpha1/PluginConfig — the Gateway API kind, under the same
        # metadata.name.  OLApisixHTTPRoute does not reference it: it merges
        # plugin_list into a PluginConfig of its own per route.
        #
        # The v1alpha1 schema only allows ``name`` and ``config`` per plugin;
        # ``enable`` and ``secretRef`` are v2-only fields.  Plugins with
        # ``enable: false`` are omitted so they don't appear in the Gateway API
        # path either.
        _v1alpha1_plugins = [
            {"name": p["name"], **({"config": p["config"]} if p.get("config") else {})}
            for p in plugins
            if p.get("enable", True)
        ]
        self.shared_plugin_pluginconfig_resource = (
            kubernetes.apiextensions.CustomResource(
                f"OLApisixSharedPluginConfig-{self._resource_name}",
                api_version="apisix.apache.org/v1alpha1",
                kind="PluginConfig",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=self._resource_name,
                    labels=plugin_config.k8s_labels,
                    namespace=plugin_config.k8s_namespace,
                ),
                spec={
                    "plugins": _v1alpha1_plugins,
                },
                opts=resource_options,
            )
        )

    @property
    def resource_name(self) -> str:
        """Return the CRs' ``metadata.name``, for a route's ``plugin_config_name``.

        :raises ValueError: if the config is ``render_only``, since no CR
            exists under that name for a route to reference.
        :returns: ``<application_name>-<resource_suffix>``.
        :rtype: str
        """
        if self._render_only:
            msg = (
                f"{self._resource_name} is render_only, so no ApisixPluginConfig "
                "exists for a route to reference by name. Pass the component to "
                "OLApisixHTTPRouteConfig(shared_plugins=...) instead, or drop "
                "render_only."
            )
            raise ValueError(msg)
        return self._resource_name


# User-Agent of the first-party server-side callers that must not be treated
# as browsers.  ``mit-learn-ssr`` is what the mit-learn Next.js SSR layer sets
# on purpose (frontends/main/src/bootstrap/api.ts), with or without a
# ``/<version>`` suffix.  Stock ``axios/`` is deliberately not excluded: the SSR
# layer stopped sending it in mitodl/mit-learn#4061, and any other caller that
# still does is a single actor the per-IP limit should catch -- see
# browser_traffic_match_exprs.
FIRST_PARTY_SERVICE_CLIENT_UA_REGEX = r"^mit-learn-ssr(?:/|$)"


def browser_traffic_match_exprs(
    origin_regex: str,
    service_client_ua_regex: str,
) -> list[dict[str, Any]]:
    """Build ``ApisixRoute`` match exprs that select real browser traffic.

    For route groups that carry per-client-IP rate limiting.  That limit is
    sized for one browser, so a first-party server-side caller is the wrong
    shape for it: it aggregates every end user behind one address and a
    browser-sized bucket throttles the whole population at once.

    Matching on ``Origin`` alone excludes such a caller only by accident,
    because the HTTP clients they use happen not to send that header.  The
    negative User-Agent clause makes it the intent, so the exclusion survives a
    server-side caller that does send an ``Origin``.

    Deliberately narrow: it names first-party clients rather than excusing
    every non-browser.  Crawlers do send a site's ``Origin`` and are single
    actors that a per-IP limit should catch, so they stay in.

    This adds a knob any client can turn, not just a description of existing
    behaviour: anything that sends a matching User-Agent now opts itself out.
    That is not a regression for a non-browser caller, which could already opt
    out by omitting ``Origin`` -- dropping a header is easier than setting one
    -- but it does mean the exclusion is only as trustworthy as the rate limit
    it guards, which is a blast-radius control rather than an anti-abuse one.

    ``service_client_ua_regex`` is required rather than defaulted so that each
    host states its own first-party client next to the evidence for it.  A
    shared default would silently exempt every stock-``axios`` integrator on
    any host that adopted this helper.

    :param origin_regex: anchored regex for the site's own ``Origin`` values.
    :param service_client_ua_regex: anchored regex matching the User-Agent of
        first-party server-side callers, which are excluded.  Anchor it:
        APISIX matches with ``ngx.re.find``, a substring search, so an
        unanchored value would exempt any User-Agent merely containing it.

    :returns: exprs for ``OLApisixRouteConfig.exprs``.
    :rtype: list[dict[str, Any]]
    """
    return [
        {
            "subject": {"scope": "Header", "name": "Origin"},
            "op": "RegexMatch",
            "value": origin_regex,
        },
        {
            "subject": {"scope": "Header", "name": "User-Agent"},
            "op": "RegexNotMatch",
            "value": service_client_ua_regex,
        },
    ]


class OLApisixSharedPluginsVariant(BaseModel):
    """One route-group variation on a host's single shared plugin list.

    A host sometimes needs more than one shared plugin config: api.learn.mit.edu
    splits its ``browser-*`` routes onto a second config so they can carry rate
    limiting that the Fastly-fronted routes must not.  Expressing that as two
    hand-written ``OLApisixSharedPluginsConfig`` objects means every
    non-rate-limiting plugin has to be repeated in both, and a one-sided edit
    changes behaviour by request Origin with nothing in review or CI to catch
    it.  That drift has already shipped twice on api.learn: once by a plugin
    being copied into only one list, and once by a rebase silently moving an
    attachment from one list to the other because the two lists ended with the
    same three lines of context.

    This model therefore carries only the fields a variant may legitimately
    differ on.  ``plugins`` is not among them, and ``extra="forbid"`` makes
    passing it an error rather than a silent no-op, so the plugin list is
    shared by construction.
    """

    model_config = ConfigDict(extra="forbid")

    # Pulumi resource name for this variant's component.  Supplied per variant
    # rather than derived, because changing the name of an existing component
    # replaces it and every child CRD under it.
    name: str
    # Appended to application_name to form the CRD metadata.name that routes
    # reference, so it also has to stay stable for an existing variant.
    resource_suffix: str
    enable_rate_limiting: bool = False


def ol_apisix_shared_plugins_variants(
    plugin_config: OLApisixSharedPluginsConfig,
    variants: list[OLApisixSharedPluginsVariant],
    opts: ResourceOptions | None = None,
) -> dict[str, OLApisixSharedPlugins]:
    """Render one plugin list as several shared plugin configs on a host.

    The rate-limit thresholds stay on ``plugin_config`` where they are
    documented; they are inert on a variant that leaves
    ``enable_rate_limiting`` off.

    :param plugin_config: the shared configuration.  ``resource_suffix`` and
        ``enable_rate_limiting`` belong to a variant, so setting either here
        is an error rather than a value that is quietly discarded.
    :param variants: the per-route-group variations to render.
    :param opts: passed through to each component.

    :raises ValueError: if the shared config sets a per-variant field, or if
        two variants would render the same CRD name.

    :returns: the rendered components, keyed by ``resource_suffix``. A route's
        ``shared_plugin_config_name`` takes the component's ``resource_name``
        (``<application_name>-<resource_suffix>``), not the bare key.
    :rtype: dict[str, OLApisixSharedPlugins]
    """
    # Refuse rather than ignore. Converting a single-config application to this
    # factory means moving enable_rate_limiting off the config and onto a
    # variant; leaving it behind would otherwise drop rate limiting from every
    # route on the host with nothing to show for it, which is the same class of
    # silent divergence this factory exists to prevent.
    misplaced = sorted(
        {"resource_suffix", "enable_rate_limiting"} & plugin_config.model_fields_set
    )
    if misplaced:
        msg = (
            f"{misplaced} belong to a variant, not to the shared config passed "
            "to ol_apisix_shared_plugins_variants; set them on each "
            "OLApisixSharedPluginsVariant instead."
        )
        raise ValueError(msg)
    suffixes = [variant.resource_suffix for variant in variants]
    if len(set(suffixes)) != len(suffixes):
        msg = (
            "Shared plugin variants on one host need distinct resource_suffix "
            f"values; got {suffixes}. Both CRDs would otherwise be created "
            "under the same metadata.name and the second would win."
        )
        raise ValueError(msg)
    return {
        variant.resource_suffix: OLApisixSharedPlugins(
            variant.name,
            # Shallow by design: every variant shares one ``plugins`` list
            # object, which is the point. Safe because OLApisixSharedPlugins
            # only reads that list -- it builds its own output list and
            # model_dumps each entry. A caller that mutates plugin_config.plugins
            # after this call would change every variant at once.
            # ``update`` bypasses validation, so only values that have already
            # been validated on OLApisixSharedPluginsVariant may go in it.
            plugin_config=plugin_config.model_copy(
                update={
                    "resource_suffix": variant.resource_suffix,
                    "enable_rate_limiting": variant.enable_rate_limiting,
                }
            ),
            opts=opts,
        )
        for variant in variants
    }


class OLApisixExternalUpstreamConfig(BaseModel):
    """Configuration for OLApisixExternalUpstream.

    Defines an upstream APISIX reaches by DNS name: a host outside Kubernetes,
    or a Service in another namespace.
    """

    application_name: str
    resource_suffix: str = "external-upstream"
    k8s_labels: dict[str, str] = {}
    k8s_namespace: str
    external_hostname: str
    scheme: str = "https"
    # Unset means the scheme's default port.
    port: PositiveInt | None = None
    # Unset leaves the controller's default. "pass" sends the client's Host on.
    pass_host: Literal["pass", "node", "rewrite"] | None = None


class OLApisixExternalUpstream(ComponentResource):
    """
    External upstream configuration for apisix
    Defines and creates an "ApisixUpstream" resource in the k8s cluster
    This is for a service that is hosted outside of kubernetes but we want
    to have APISIX in front of it anyways.
    """

    def __init__(
        self,
        name: str,
        external_upstream_config: OLApisixExternalUpstreamConfig,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLApisixExternalUpstream component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLApisixExternalUpstream", name, None, opts
        )
        resource_options = ResourceOptions(parent=self).merge(opts)

        self.resource_name = f"{external_upstream_config.application_name}-{external_upstream_config.resource_suffix}"
        self.shared_plugin_apisix_pluginconfig_resource = (
            kubernetes.apiextensions.CustomResource(
                f"OLApisixExternalService-{self.resource_name}",
                api_version="apisix.apache.org/v2",
                kind="ApisixUpstream",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=self.resource_name,
                    labels=external_upstream_config.k8s_labels,
                    namespace=external_upstream_config.k8s_namespace,
                ),
                spec={
                    "scheme": external_upstream_config.scheme,
                    **(
                        {"passHost": external_upstream_config.pass_host}
                        if external_upstream_config.pass_host is not None
                        else {}
                    ),
                    "externalNodes": [
                        {
                            "type": "Domain",
                            "name": external_upstream_config.external_hostname,
                            **(
                                {"port": external_upstream_config.port}
                                if external_upstream_config.port is not None
                                else {}
                            ),
                        },
                    ],
                },
                opts=resource_options,
            )
        )


class OLApisixUpstreamConfig(BaseModel):
    """Configuration for OLApisixUpstream.

    Configures load-balancing behavior for an in-cluster Kubernetes Service
    upstream. ``service_name`` must match the target Service's name exactly —
    apisix-ingress-controller associates an ApisixUpstream resource with a
    Service by same-name, same-namespace lookup, not by an explicit
    reference from ApisixRoute.
    Ref: https://apisix.apache.org/docs/ingress-controller/concepts/apisix_upstream/
    """

    service_name: str
    k8s_namespace: str
    k8s_labels: dict[str, str] = {}
    loadbalancer_type: Literal["roundrobin", "chash", "ewma", "least_conn"] = (
        "roundrobin"
    )
    # Required when loadbalancer_type == "chash", e.g. hash_on="vars" with
    # hash_key="remote_addr" to consistently route a given client IP to the
    # same upstream pod.
    hash_on: Literal["vars", "header", "cookie", "consumer"] | None = None
    hash_key: str | None = None
    # Unset keeps APISIX's default: retry on the other available nodes.
    retries: NonNegativeInt | None = None

    @model_validator(mode="after")
    def validate_chash_fields(self) -> "OLApisixUpstreamConfig":
        """Ensure hash_on/hash_key are set only when using chash load balancing."""
        if self.loadbalancer_type == "chash" and not (self.hash_on and self.hash_key):
            msg = "chash load balancing requires both hash_on and hash_key."
            raise ValueError(msg)
        if self.loadbalancer_type != "chash" and (self.hash_on or self.hash_key):
            msg = "hash_on/hash_key are only meaningful when loadbalancer_type='chash'."
            raise ValueError(msg)
        return self


class OLApisixUpstream(ComponentResource):
    """
    Load-balancing configuration for an in-cluster Service-backed upstream.
    Defines and creates an "ApisixUpstream" resource in the k8s cluster.
    """

    def __init__(
        self,
        name: str,
        upstream_config: OLApisixUpstreamConfig,
        opts: ResourceOptions | None = None,
    ):
        """Initialize the OLApisixUpstream component resource."""
        super().__init__(
            "ol:infrastructure:services:k8s:OLApisixUpstream", name, None, opts
        )
        resource_options = ResourceOptions(parent=self).merge(opts)

        loadbalancer_spec: dict[str, Any] = {"type": upstream_config.loadbalancer_type}
        if upstream_config.loadbalancer_type == "chash":
            loadbalancer_spec["hashOn"] = upstream_config.hash_on
            loadbalancer_spec["key"] = upstream_config.hash_key
        upstream_spec: dict[str, Any] = {"loadbalancer": loadbalancer_spec}
        if upstream_config.retries is not None:
            upstream_spec["retries"] = upstream_config.retries

        self.apisix_upstream_resource = kubernetes.apiextensions.CustomResource(
            f"OLApisixUpstream-{name}",
            api_version="apisix.apache.org/v2",
            kind="ApisixUpstream",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                # Must equal the target Service's name — see class docstring.
                name=upstream_config.service_name,
                labels=upstream_config.k8s_labels,
                namespace=upstream_config.k8s_namespace,
            ),
            spec=upstream_spec,
            opts=resource_options,
        )
