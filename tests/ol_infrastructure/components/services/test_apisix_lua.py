"""Execute the Lua that apisix.py generates, rather than grepping its source.

The plugin helpers in ``components/services/apisix.py`` emit Lua as text, so
assertions on that text only prove a fragment is present -- an inverted branch
could satisfy every substring check and still break production authentication.
These tests run the generated function against a stubbed ``ngx``/``apisix.core``
and assert on what it actually does.

Worth the dependency: the ``%`` escaping in these f-string templates is easy to
get wrong in a way that is invisible in a substring assertion (``%%`` is not
collapsed by f-strings, only by printf-style formatting), and a wrong Lua
pattern silently matches nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar

import lupa
import pytest

from ol_infrastructure.components.services.apisix import (
    IDENTITY_PROOF_SECRET_KEY,
    OIDC_RECOVERY_SHARED_DICT,
    OLApisixPluginConfig,
    gateway_global_pre_function_plugin,
    oidc_gateway_pre_function_plugin,
    stale_session_cookie_cleanup_plugin,
)

# Stubs the generated function's whole world: the two ngx.var reads, the
# ngx.header write, ngx.redirect, and the apisix.core require.  `run` resets the
# captured state each call so cases cannot leak into one another.
LUA_STUBS = """
local captured = {}

package.loaded["apisix.core"] = {
    log = { warn = function() end },
    request = { get_uri_args = function() return captured.args end },
}

-- ngx.shared.DICT:incr(key, value, init, init_ttl).  Nothing expires here, so
-- the TTL each key was created with is recorded for the tests to assert on.
local function shared_dict()
    local counts = {}
    local dict = {ttls = {}}
    function dict.incr(_, key, value, init, init_ttl)
        if counts[key] == nil then
            table.insert(dict.ttls, init_ttl)
        end
        counts[key] = (counts[key] or init) + value
        return counts[key]
    end
    return dict
end

ngx = {
    var = {},
    shared = {},
    md5 = function(value) return "md5:" .. value end,
    header = setmetatable({}, {
        __newindex = function(_, key, value) captured.headers[key] = value end,
    }),
    redirect = function(uri, code)
        captured.redirect = {uri = uri, code = code}
    end,
}

function define_shared_dict(name)
    ngx.shared[name] = shared_dict()
    return ngx.shared[name]
end

function set_host(host)
    ngx.var.host = host
end

function run(fn, conf, uri, args, ctx_vars)
    captured = {args = args, headers = {}, redirect = nil}
    ngx.var.uri = uri
    fn(conf, {var = ctx_vars})
    local redirect = captured.redirect
    return redirect and redirect.uri or nil,
           redirect and redirect.code or nil,
           captured.headers["Set-Cookie"]
end
"""


class Harness:
    """Runs the shipped Lua against a stubbed ngx/apisix.core.

    Both the function source and the ``conf`` table come from
    ``oidc_gateway_pre_function_plugin``, so these exercise the same plugin
    config the gateway is handed rather than a hand-built approximation.
    """

    # The builder fuses both pre-openid-connect functions into the one
    # serverless-pre-function APISIX allows per plugin config, so subclasses
    # select theirs by the conf block it reads.  Indexing by position would
    # silently test the wrong function if the order changed.
    FUNCTION_MARKER = "oidc_error_recovery"
    EXTRA_LUA = ""
    BUILDER: ClassVar[Callable[..., OLApisixPluginConfig]] = staticmethod(
        oidc_gateway_pre_function_plugin
    )

    def __init__(self, **plugin_kwargs):
        self.lua = lupa.LuaRuntime(unpack_returned_tuples=True)
        # One chunk, not two: `captured` is a chunk-local upvalue that the
        # ngx.redirect stub closes over, so a runner defined in a separate
        # execute() would assign to a fresh global and capture nothing.
        self.lua.execute(LUA_STUBS + self.EXTRA_LUA)
        plugin_config = self.BUILDER(**plugin_kwargs).config
        (source,) = [
            fn for fn in plugin_config["functions"] if self.FUNCTION_MARKER in fn
        ]
        self.fn = self.lua.execute(source)
        self.conf = self._to_lua(plugin_config)

    def define_shared_dict(self, name=OIDC_RECOVERY_SHARED_DICT):
        """Give the gateway the lua_shared_dict the restart counter lives in."""
        return self.lua.globals().define_shared_dict(name)

    def _to_lua(self, value):
        """Deep-convert Python containers to Lua tables."""
        if isinstance(value, dict):
            return self.lua.table_from(
                {key: self._to_lua(item) for key, item in value.items()}
            )
        if isinstance(value, list):
            return self.lua.table_from([self._to_lua(item) for item in value])
        return value

    def callback(self, uri, args=None, cookies=None):
        """Return (redirect_uri, redirect_status, set_cookie) for one request.

        ``cookies`` is a name -> value mapping, exposed the way nginx exposes
        it: one ``ctx.var["cookie_<name>"]`` entry per cookie, parsed by nginx
        rather than by the plugin.
        """
        return self.lua.globals().run(
            self.fn,
            self.conf,
            uri,
            self._to_lua(args or {}),
            self._to_lua({f"cookie_{n}": v for n, v in (cookies or {}).items()}),
        )


def test_expired_auth_session_is_sent_back_through_login():
    """The production case: 614 callbacks a day arrive shaped like this."""
    uri, status, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert (uri, status) == ("/login/", 302)


def test_recovery_sets_the_loop_guard_cookie():
    _, _, set_cookie = Harness().callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert set_cookie == (
        "apisix_oidc_recovery=1; Path=/; Max-Age=60; Secure; HttpOnly; SameSite=Lax"
    )


def test_redirect_target_follows_the_login_prefix():
    """mit-learn serves two route groups on one host, at /login and /learn/login.
    Deriving the target from the URI is what lets one attachment cover both.
    """
    uri, _, _ = Harness().callback(
        "/learn/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert uri == "/learn/login/"


def test_successful_callback_passes_through_to_openid_connect():
    """A real login carries a code; this plugin must not touch it."""
    uri, _, set_cookie = Harness().callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
    )

    assert uri is None
    assert set_cookie is None


def test_user_cancelling_login_is_not_recovered():
    """access_denied means the user pressed Cancel. Bouncing them back into
    /login would spin the browser between the gateway and Keycloak.
    """
    uri, _, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"error": "access_denied"},
    )

    assert uri is None


def test_non_callback_routes_are_untouched():
    """This hangs off a host's shared plugin config, so it sees every request
    on the host, not just the callback.
    """
    uri, _, _ = Harness().callback(
        "/api/v1/courses",
        {"error": "temporarily_unavailable"},
    )

    assert uri is None


def test_a_path_merely_ending_in_the_callback_suffix_is_untouched():
    """The suffix match includes the leading slash, so an application path that
    happens to end in the same characters is not treated as a callback.
    """
    uri, _, _ = Harness().callback(
        "/login/foo.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert uri is None


def test_callback_without_an_error_parameter_is_untouched():
    uri, _, _ = Harness().callback("/login/.apisix/redirect", {})

    assert uri is None


def test_guard_cookie_stops_a_second_recovery():
    """A persistently broken IdP has to surface as an error rather than an
    infinite redirect, so recovery happens at most once per guard window.
    """
    uri, _, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
        cookies={"other": "1", "apisix_oidc_recovery": "1", "another": "2"},
    )

    assert uri is None


def test_guard_reads_the_exact_cookie_name():
    """The lookup is a single ctx.var["cookie_<name>"] read, so a cookie whose
    name merely contains the guard's must not disable recovery.
    """
    uri, _, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
        cookies={"not_apisix_oidc_recovery": "1"},
    )

    assert uri == "/login/"


def test_repeated_error_parameter_is_handled():
    """?error=a&error=b makes get_uri_args return a table, not a string."""
    uri, _, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"error": ["temporarily_unavailable", "something_else"]},
    )

    assert uri == "/login/"


def test_an_empty_recoverable_list_disables_recovery():
    """The no-op configuration has to actually recover nothing."""
    uri, _, _ = Harness(recoverable_errors=[]).callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert uri is None


def test_a_custom_error_list_is_honoured_at_runtime():
    harness = Harness(recoverable_errors=["server_error"])

    assert (
        harness.callback("/login/.apisix/redirect", {"error": "server_error"})[0]
        == "/login/"
    )
    assert (
        harness.callback(
            "/login/.apisix/redirect", {"error": "temporarily_unavailable"}
        )[0]
        is None
    )


def test_custom_guard_lifetime_reaches_the_cookie():
    _, _, set_cookie = Harness(guard_max_age=90).callback(
        "/login/.apisix/redirect",
        {"error": "temporarily_unavailable"},
    )

    assert "Max-Age=90;" in set_cookie


SESSION_COOKIES = ["mitxonline_apisix_session", "mitlearn_apisix_session"]


def test_code_callback_without_a_session_is_sent_back_through_login():
    """142 of mitxonline's 160 code-callback 500s a day look like this: the
    browser finishing the login holds no session to check `state` against.
    """
    uri, status, set_cookie = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
        cookies={"csrf_mitxonline": "1"},
    )

    assert (uri, status) == ("/login/", 302)
    assert set_cookie.startswith("apisix_oidc_recovery=1;")


def test_code_callback_with_a_session_is_left_to_openid_connect():
    """Every successful login arrives like this, carrying the pre-auth session."""
    uri, _, set_cookie = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
        cookies={"mitxonline_apisix_session": "pre-auth"},
    )

    assert uri is None
    assert set_cookie is None


def test_any_listed_session_cookie_is_enough_to_pass_through():
    """Mitxonline's shared config also serves /mitxonline/* on MIT Learn's host,
    where the login runs under MIT Learn's cookie.  Requiring the first name
    would divert every one of those logins.
    """
    uri, _, _ = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/mitxonline/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
        cookies={"mitlearn_apisix_session": "pre-auth"},
    )

    assert uri is None


def test_session_lookup_reads_the_exact_cookie_name():
    uri, _, _ = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
        cookies={"old_mitxonline_apisix_session": "1"},
    )

    assert uri == "/login/"


def test_missing_session_recovery_is_off_without_cookie_names():
    """The default, so a host that has not listed its cookies keeps the old
    behaviour rather than diverting every login.
    """
    uri, _, _ = Harness().callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
    )

    assert uri is None


def test_guard_cookie_stops_a_second_missing_session_recovery():
    """A browser that keeps the guard but not the session has to end on the
    error page, not bounce between the gateway and Keycloak.
    """
    uri, _, _ = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/login/.apisix/redirect",
        {"code": "abc123", "state": "xyz"},
        cookies={"apisix_oidc_recovery": "1"},
    )

    assert uri is None


NO_COOKIE_CALLBACK = {"code": "abc123", "state": "xyz", "session_state": "kc-session"}


def test_a_browser_storing_no_cookies_is_restarted_once_per_session_state():
    """The loop seen in production: the guard cookie never comes back, so each
    hop looks like a first attempt.  Every hop carries the same session_state.
    """
    harness = Harness(session_cookie_names=SESSION_COOKIES)
    harness.define_shared_dict()

    hops = [
        harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]
        for _ in range(3)
    ]

    assert hops == ["/login/", None, None]


def test_restart_limit_is_configurable():
    harness = Harness(
        session_cookie_names=SESSION_COOKIES, max_restarts_per_session_state=2
    )
    harness.define_shared_dict()

    hops = [
        harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]
        for _ in range(3)
    ]

    assert hops == ["/login/", "/login/", None]


def test_restart_counter_is_per_session_state():
    harness = Harness(session_cookie_names=SESSION_COOKIES)
    harness.define_shared_dict()
    harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)
    harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)

    uri, _, _ = harness.callback(
        "/login/.apisix/redirect",
        {**NO_COOKIE_CALLBACK, "session_state": "another-login"},
    )

    assert uri == "/login/"


def test_restart_counter_is_per_host():
    """The dict serves every host on the pod, and one Keycloak SSO session can
    need a recovery on two of them inside the window.
    """
    harness = Harness(session_cookie_names=SESSION_COOKIES)
    harness.define_shared_dict()
    set_host = harness.lua.globals().set_host

    set_host("api.learn.mit.edu")
    first = harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]
    set_host("nb.learn.mit.edu")
    second = harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]
    third = harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]

    assert (first, second, third) == ("/login/", "/login/", None)


def test_restart_counter_expires_with_the_guard_window():
    """Without a TTL a session_state would be refused until the pod restarted."""
    harness = Harness(session_cookie_names=SESSION_COOKIES, guard_max_age=90)
    restarts = harness.define_shared_dict()

    harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)

    assert list(restarts.ttls.values()) == [90]


@pytest.mark.parametrize(
    "kwargs", [{"guard_max_age": 0}, {"max_restarts_per_session_state": 0}]
)
def test_settings_that_would_disable_or_pin_the_counter_are_rejected(kwargs):
    with pytest.raises(ValueError, match="must be at least 1"):
        oidc_gateway_pre_function_plugin(**kwargs)


def test_restart_limit_applies_to_error_callbacks_too():
    harness = Harness()
    harness.define_shared_dict()
    args = {"error": "temporarily_unavailable", "session_state": "kc-session"}

    hops = [harness.callback("/login/.apisix/redirect", args)[0] for _ in range(2)]

    assert hops == ["/login/", None]


def test_repeated_session_state_parameter_is_handled():
    harness = Harness(session_cookie_names=SESSION_COOKIES)
    harness.define_shared_dict()
    args = {**NO_COOKIE_CALLBACK, "session_state": ["kc-session", "other"]}

    hops = [harness.callback("/login/.apisix/redirect", args)[0] for _ in range(2)]

    assert hops == ["/login/", None]


def test_a_gateway_without_the_shared_dict_keeps_the_cookie_only_bound():
    """App stacks can apply before the EKS stack defines the dict."""
    harness = Harness(session_cookie_names=SESSION_COOKIES)

    hops = [
        harness.callback("/login/.apisix/redirect", NO_COOKIE_CALLBACK)[0]
        for _ in range(2)
    ]

    assert hops == ["/login/", "/login/"]


def test_callbacks_without_a_session_state_are_not_counted():
    harness = Harness(session_cookie_names=SESSION_COOKIES)
    harness.define_shared_dict()
    args = {"code": "abc123", "state": "xyz"}

    hops = [harness.callback("/login/.apisix/redirect", args)[0] for _ in range(2)]

    assert hops == ["/login/", "/login/"]


def test_unrecoverable_error_is_not_rescued_by_the_session_branch():
    """access_denied carries no code, so a missing session must not turn a
    Cancel into a redirect loop.
    """
    uri, _, _ = Harness(session_cookie_names=SESSION_COOKIES).callback(
        "/login/.apisix/redirect",
        {"error": "access_denied", "state": "xyz"},
    )

    assert uri is None


def test_session_cookie_names_reach_the_plugin_config():
    config = oidc_gateway_pre_function_plugin(session_cookie_names=("a", "b")).config

    assert config["oidc_error_recovery"]["session_cookie_names"] == ["a", "b"]


class OriginHarness(Harness):
    """Runs the canonical-origin function against a stubbed ngx.

    Unlike the recovery function this one reads only ``ngx.var`` -- scheme,
    host, http_host, request_uri -- so it gets its own runner rather than
    overloading ``run`` with parameters the other cases never use.
    """

    FUNCTION_MARKER = "canonical_https_redirect"
    EXTRA_LUA = """
    function run_origin(fn, conf, scheme, host, http_host, request_uri, route)
        captured = {args = {}, headers = {}, redirect = nil}
        ngx.var.scheme = scheme
        ngx.var.host = host
        ngx.var.http_host = http_host
        ngx.var.request_uri = request_uri
        fn(conf, {var = ngx.var, matched_route = route})
        local redirect = captured.redirect
        return redirect and redirect.uri or nil, redirect and redirect.code or nil
    end
    """

    #: ``http_host`` defaults to mirroring ``host``; pass ``None`` explicitly for
    #: the HTTP/1.0 case where the request carries no Host header at all.
    MIRROR_HOST = object()

    def request(
        self,
        scheme="https",
        host="learn.mit.edu",
        http_host=MIRROR_HOST,
        uri="/",
        route_plugins=None,
    ):
        """``route_plugins`` is the matched route's plugin map; ``None`` means
        no route matched, which is how a global rule sees a 404.
        """
        route = (
            None
            if route_plugins is None
            else self._to_lua({"value": {"plugins": route_plugins}})
        )
        return self.lua.globals().run_origin(
            self.fn,
            self.conf,
            scheme,
            host,
            host if http_host is self.MIRROR_HOST else http_host,
            uri,
            route,
        )


def test_plain_http_is_upgraded_before_openid_connect_sees_it():
    """The measured failure: this is what sends Keycloak an http:// redirect_uri
    and answers with an OIDC session cookie over cleartext.
    """
    uri, status = OriginHarness().request(
        scheme="http", host="nb.learn.mit.edu", uri="/hub/login"
    )

    assert (uri, status) == ("https://nb.learn.mit.edu/hub/login", 308)


def test_explicit_port_in_host_is_stripped():
    """`Host: nb.learn.mit.edu:443` yields https://nb.learn.mit.edu:443/... which
    Keycloak rejects against its bare-host registration.  Reproduced live.
    """
    uri, status = OriginHarness().request(
        host="nb.learn.mit.edu", http_host="nb.learn.mit.edu:443"
    )

    assert (uri, status) == ("https://nb.learn.mit.edu/", 308)


def test_canonical_request_is_left_alone():
    """The overwhelming majority of traffic: must cost nothing and not redirect."""
    assert OriginHarness().request(uri="/search?q=x") == (None, None)


def test_query_string_survives_the_upgrade():
    """request_uri, not uri: dropping the query would break every OIDC callback
    that arrives over plain HTTP, which is precisely the traffic being fixed.
    """
    uri, _ = OriginHarness().request(
        scheme="http",
        host="api.learn.mit.edu",
        uri="/login/.apisix/redirect?code=a&state=b",
    )

    assert uri == "https://api.learn.mit.edu/login/.apisix/redirect?code=a&state=b"


def test_missing_host_header_is_left_to_openid_connect():
    """HTTP/1.0 with no Host: $host would be the server_name, so redirecting
    would invent an origin.  lua-resty-openidc already 400s this case.
    """
    assert OriginHarness().request(scheme="http", http_host=None) == (None, None)


def test_redirect_status_is_configurable():
    uri, status = OriginHarness(canonical_redirect_status=301).request(scheme="http")

    assert (uri, status) == ("https://learn.mit.edu/", 301)


def test_disabling_the_redirect_drops_the_function_entirely():
    """A host that must keep answering on plain HTTP turns this off without
    losing the error-callback recovery it shares a plugin with.
    """
    config = oidc_gateway_pre_function_plugin(canonical_https_redirect=False).config

    assert not [fn for fn in config["functions"] if "canonical_https_redirect" in fn]
    assert len(config["functions"]) == 1


def test_origin_normalisation_runs_before_error_recovery():
    """serverless/init.lua stops at the first function returning a code, so a
    plain-HTTP error callback must be upgraded rather than recovered -- the
    recovery redirect would otherwise send the browser back to an http:// login.
    """
    config = oidc_gateway_pre_function_plugin().config
    sources = config["functions"]

    assert "canonical_https_redirect" in sources[0]
    assert "oidc_error_recovery" in sources[1]


class GlobalOriginHarness(OriginHarness):
    """The same function, configured as the cluster-wide global rule ships it."""

    BUILDER = staticmethod(gateway_global_pre_function_plugin)


OIDC_ROUTE_PLUGINS = {"openid-connect": {"bearer_only": False}, "cors": {}}


def test_global_rule_upgrades_plain_http_on_an_oidc_route():
    """The production gap: airbyte, dagster, opik and others carry
    openid-connect but never attached the per-application function.
    """
    uri, status = GlobalOriginHarness().request(
        scheme="http",
        host="pipelines.odl.mit.edu",
        uri="/",
        route_plugins=OIDC_ROUTE_PLUGINS,
    )

    assert (uri, status) == ("https://pipelines.odl.mit.edu/", 308)


def test_global_rule_strips_an_explicit_port_on_an_oidc_route():
    uri, status = GlobalOriginHarness().request(
        host="opik.ol.mit.edu",
        http_host="opik.ol.mit.edu:443",
        route_plugins=OIDC_ROUTE_PLUGINS,
    )

    assert (uri, status) == ("https://opik.ol.mit.edu/", 308)


def test_global_rule_leaves_non_oidc_routes_alone():
    """Every other route keeps whatever its own config does with plain HTTP,
    normally the redirect plugin's http_to_https.
    """
    assert GlobalOriginHarness().request(
        scheme="http", route_plugins={"redirect": {"http_to_https": True}}
    ) == (None, None)


def test_global_rule_leaves_unmatched_requests_alone():
    """Global rules also run when no route matched, ahead of APISIX's 404."""
    assert GlobalOriginHarness().request(scheme="http", route_plugins=None) == (
        None,
        None,
    )


def test_per_application_attachment_is_not_scoped_to_oidc_routes():
    """Unchanged behaviour for the applications that attach it themselves: the
    gate is opt-in, so their non-OIDC routes keep being normalised too.
    """
    uri, _ = OriginHarness().request(scheme="http", route_plugins={})

    assert uri == "https://learn.mit.edu/"


# ─── Stale session cookie cleanup ──────────────────────────────────────────────

CLEANUP_STUBS = """
local added = {}

package.loaded["apisix.core"] = {
    response = {
        add_header = function(_, value) table.insert(added, value) end,
    },
}

ngx = { var = {} }

function run_cleanup(fn, cookie_header)
    added = {}
    ngx.var.http_cookie = cookie_header
    fn({}, {})
    return added
end
"""


def cleanup_set_cookies(cookie_header: str, **plugin_kwargs) -> list[str]:
    """Return the Set-Cookie values the cleanup function adds for a request."""
    lua = lupa.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(CLEANUP_STUBS)
    (source,) = stale_session_cookie_cleanup_plugin(**plugin_kwargs).config["functions"]
    return list(lua.globals().run_cleanup(lua.execute(source), cookie_header).values())


def expired_cookie_names(cookie_header: str) -> set[str]:
    """Return the cookie names the cleanup function deletes for a request."""
    return {header.split("=", 1)[0] for header in cleanup_set_cookies(cookie_header)}


def test_cleanup_expires_lua_resty_session_4_chunks():
    """4.x names chunks <name>2, <name>3 with no separator."""
    assert expired_cookie_names("session=a; session2=b; session3=c") == {
        "session",
        "session2",
        "session3",
    }


def test_cleanup_expires_lua_resty_session_3_chunks():
    """APISIX up to 3.14.1 bundled 3.x, which named chunks <name>_2."""
    assert expired_cookie_names("session=a; session_2=b") == {
        "session",
        "session_2",
    }


def test_cleanup_leaves_cookies_that_only_share_the_prefix():
    """Only the stale name itself and its numbered chunks are expired."""
    cookies = (
        "sessionid=a; session_other=b; session2x=c; "
        "mitlearn_apisix_session=d; mitlearn_apisix_session2=e"
    )

    assert expired_cookie_names(cookies) == set()


def test_cleanup_emits_one_deletion_per_scope_for_each_chunk():
    """Each chunk is its own (name, domain, path) entry in every scope."""
    added = cleanup_set_cookies("session2=b", cookie_domains=[".learn.mit.edu"])

    assert len(added) == 2
    assert all(header.startswith("session2=;") for header in added)


def add_proof(conf: dict, client_value: str | None = None):
    """Run add_gateway_proof.lua, returning the header it leaves and its errors."""
    lua = lupa.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(
        """
        sent, errors = {}, 0
        package.loaded["apisix.core"] = {
            log = {error = function() errors = errors + 1 end},
            request = {set_header = function(_, k, v) sent[k] = v end},
        }
        """
    )
    lua.globals().sent["X-Gateway-Secret"] = client_value
    (source,) = [
        fn
        for fn in oidc_gateway_pre_function_plugin(
            identity_proof_secret_name="app-proof"  # pragma: allowlist secret
        ).config["functions"]
        if IDENTITY_PROOF_SECRET_KEY in fn
    ]
    lua.execute(source)(
        lua.table_from(conf), lua.table_from({"var": lua.table_from({"host": "h"})})
    )
    return lua.globals().sent["X-Gateway-Secret"], lua.globals().errors


def test_gateway_proof_replaces_a_client_value():
    value = "gateway-value"

    assert add_proof({IDENTITY_PROOF_SECRET_KEY: value}, "forged") == (value, 0)


@pytest.mark.parametrize("conf", [{}, {IDENTITY_PROOF_SECRET_KEY: ""}])
def test_gateway_proof_without_a_secret_clears_the_header_and_logs(conf):
    assert add_proof(conf, "forged") == (None, 1)
