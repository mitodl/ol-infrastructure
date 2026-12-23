"""Tests for the APISIX Pulumi components.

This module verifies:
1. OLApisixUpstreamConfig's chash field validation (hash_on/hash_key are
   required together with loadbalancer_type="chash", and rejected otherwise)
2. The rendered ApisixUpstream CRD spec for roundrobin vs chash
3. The ApisixUpstream resource is named after the target Service, per the
   apisix-ingress-controller name-matching contract documented on the class
4. OLApisixOIDCResources renders the flat lua-resty-session 4.x session.*
   keys the pinned APISIX expects, and omits them when unset; it takes its
   client credentials from Vault or from a Secret that already exists
5. The session cookie names derived by bridge.lib.constants, and the stale
   cookie cleanup plugin's generated Lua
6. The identity-header strip plugin's wiring: the Lua it ships, the phase it
   runs in, and the header list it defaults to
7. The shared MIT Learn session contract (LearnSession) and the logout paths
   and route triple an OLApisixOIDCRouteGroup derives from where it is served
"""

from __future__ import annotations

import ast
import asyncio
import collections
import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pulumi

# Python 3.14+ compatibility
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


class K8sMocks(pulumi.runtime.Mocks):
    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        return [args.name + "_id", args.inputs]

    def call(self, args: pulumi.runtime.MockCallArgs):  # noqa: ARG002
        return {}


pulumi.runtime.set_mocks(K8sMocks())

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from bridge.lib.constants import (  # noqa: E402
    GATEWAY_IDENTITY_HEADER_ALIASES,
    GATEWAY_IDENTITY_HEADERS,
    LearnSession,
    apisix_oidc_session_cookie_name,
    gateway_session_secret,
    mit_learn_session_cookie_name,
    oidc_secret_data,
)
from ol_infrastructure.components.services import apisix as apisix_module  # noqa: E402
from ol_infrastructure.components.services.apisix import (  # noqa: E402
    FIRST_PARTY_SERVICE_CLIENT_UA_REGEX,
    FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS,
    OLApisixExternalUpstream,
    OLApisixExternalUpstreamConfig,
    OLApisixOIDCConfig,
    OLApisixOIDCResources,
    OLApisixOIDCRouteGroup,
    OLApisixOIDCSecretCredentials,
    OLApisixOIDCVaultCredentials,
    OLApisixPluginConfig,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
    OLApisixSharedPluginsVariant,
    OLApisixUpstream,
    OLApisixUpstreamConfig,
    browser_traffic_match_exprs,
    gateway_global_pre_function_plugin,
    learn_session_oidc_config,
    oidc_gateway_pre_function_plugin,
    ol_apisix_shared_plugins_variants,
    stale_session_cookie_cleanup_plugin,
)
from ol_infrastructure.components.services.vault import (  # noqa: E402
    OLVaultK8SStaticSecretConfig,
)
from tests.ol_infrastructure.applications.test_apisix_bearer_passthrough import (  # noqa: E402
    BEARER_VALIDATION_OPTIONS,
)

# ─── OLApisixUpstreamConfig validation ─────────────────────────────────────────


def test_chash_requires_hash_on_and_hash_key():
    with pytest.raises(ValidationError, match="chash load balancing requires"):
        OLApisixUpstreamConfig(
            service_name="myapp-service",
            k8s_namespace="myapp-ns",
            loadbalancer_type="chash",
        )


def test_chash_requires_hash_key_even_with_hash_on():
    with pytest.raises(ValidationError, match="chash load balancing requires"):
        OLApisixUpstreamConfig(
            service_name="myapp-service",
            k8s_namespace="myapp-ns",
            loadbalancer_type="chash",
            hash_on="vars",
        )


def test_chash_with_hash_on_and_hash_key_ok():
    cfg = OLApisixUpstreamConfig(
        service_name="myapp-service",
        k8s_namespace="myapp-ns",
        loadbalancer_type="chash",
        hash_on="vars",
        hash_key="remote_addr",
    )
    assert cfg.hash_on == "vars"
    assert cfg.hash_key == "remote_addr"


def test_roundrobin_rejects_hash_on():
    with pytest.raises(ValidationError, match="only meaningful when"):
        OLApisixUpstreamConfig(
            service_name="myapp-service",
            k8s_namespace="myapp-ns",
            loadbalancer_type="roundrobin",
            hash_on="vars",
        )


def test_roundrobin_rejects_hash_key():
    with pytest.raises(ValidationError, match="only meaningful when"):
        OLApisixUpstreamConfig(
            service_name="myapp-service",
            k8s_namespace="myapp-ns",
            loadbalancer_type="roundrobin",
            hash_key="remote_addr",
        )


def test_default_loadbalancer_type_is_roundrobin():
    cfg = OLApisixUpstreamConfig(
        service_name="myapp-service",
        k8s_namespace="myapp-ns",
    )
    assert cfg.loadbalancer_type == "roundrobin"
    assert cfg.hash_on is None
    assert cfg.hash_key is None


# ─── Rendered ApisixUpstream CRD spec ──────────────────────────────────────────


@pulumi.runtime.test
def test_roundrobin_spec_has_no_hash_fields():
    """A roundrobin upstream's rendered spec must not carry hashOn/key."""
    upstream = OLApisixUpstream(
        "test-roundrobin-upstream",
        OLApisixUpstreamConfig(
            service_name="myapp-service",
            k8s_namespace="myapp-ns",
        ),
    )

    def check(spec):
        assert spec == {"loadbalancer": {"type": "roundrobin"}}

    return upstream.apisix_upstream_resource.spec.apply(check)


@pulumi.runtime.test
def test_chash_spec_has_hash_on_and_key():
    """A chash upstream's rendered spec must carry the configured hashOn/key."""
    upstream = OLApisixUpstream(
        "test-chash-upstream",
        OLApisixUpstreamConfig(
            service_name="cms-edxapp-app",
            k8s_namespace="mitx-openedx",
            loadbalancer_type="chash",
            hash_on="vars",
            hash_key="remote_addr",
        ),
    )

    def check(spec):
        assert spec == {
            "loadbalancer": {
                "type": "chash",
                "hashOn": "vars",
                "key": "remote_addr",
            }
        }

    return upstream.apisix_upstream_resource.spec.apply(check)


@pulumi.runtime.test
def test_retries_zero_is_rendered():
    """retries=0 must reach the spec; a falsy check would drop it and leave
    APISIX retrying on every remaining node.
    """
    upstream = OLApisixUpstream(
        "test-no-retry-upstream",
        OLApisixUpstreamConfig(
            service_name="tika",
            k8s_namespace="tika",
            retries=0,
        ),
    )

    def check(spec):
        assert spec == {"loadbalancer": {"type": "roundrobin"}, "retries": 0}

    return upstream.apisix_upstream_resource.spec.apply(check)


@pulumi.runtime.test
def test_resource_name_matches_service_name():
    """apisix-ingress-controller matches ApisixUpstream to a Service by exact
    same-name, same-namespace lookup -- metadata.name must equal service_name,
    not the Pulumi resource name.
    """
    upstream = OLApisixUpstream(
        "test-name-matching-upstream",
        OLApisixUpstreamConfig(
            service_name="cms-edxapp-app",
            k8s_namespace="mitx-openedx",
            loadbalancer_type="chash",
            hash_on="vars",
            hash_key="remote_addr",
        ),
    )

    def check(metadata):
        assert metadata["name"] == "cms-edxapp-app"
        assert metadata["namespace"] == "mitx-openedx"

    return upstream.apisix_upstream_resource.metadata.apply(check)


# ─── OLApisixOIDCResources session config ──────────────────────────────────────


VAULT_SECRET_NAME = "ol-apisix-myapp-oidc-secrets"  # noqa: S105  # pragma: allowlist secret
LOCAL_SECRET_NAME = "local-oidc"  # noqa: S105  # pragma: allowlist secret


def oidc_config(**overrides) -> OLApisixOIDCConfig:
    """Build an OIDC config with the fields every deployed caller supplies."""
    settings: dict[str, Any] = {
        "application_name": "myapp",
        "k8s_namespace": "myapp-ns",
        "credentials": OLApisixOIDCVaultCredentials(
            path="sso/myapp", vaultauth="myapp-vaultauth"
        ),
        **overrides,
    }
    return OLApisixOIDCConfig(**settings)


def oidc_resources(name: str, **overrides) -> OLApisixOIDCResources:
    """Build an OIDC component from ``oidc_config(**overrides)``."""
    return OLApisixOIDCResources(name, oidc_config=oidc_config(**overrides))


@pytest.fixture
def vault_secrets_requested(
    monkeypatch,
) -> list[tuple[str, OLVaultK8SStaticSecretConfig, pulumi.ResourceOptions | None]]:
    """Record each Vault-backed Secret the OIDC component asks for, as
    ``(resource name, OLVaultK8SStaticSecretConfig, ResourceOptions)``, instead
    of creating it.
    """
    requested: list[
        tuple[str, OLVaultK8SStaticSecretConfig, pulumi.ResourceOptions | None]
    ] = []
    monkeypatch.setattr(
        apisix_module,
        "OLVaultK8SSecret",
        lambda name, resource_config, opts=None: requested.append(
            (name, resource_config, opts)
        ),
    )
    return requested


def test_vault_mode_writes_the_plugin_secret_through_vso(vault_secrets_requested):
    """Deployed stacks get their OIDC client credentials from Vault: one
    Vault-backed Secret renders the keys the openid-connect plugin reads, and
    the plugin's secretRef names it. Every input is pinned, since this is what
    stands in for a preview of each deployed stack.
    """
    oidc = oidc_resources("test-oidc-vault-mode")

    [(name, vault_secret, opts)] = vault_secrets_requested
    assert name == "myapp-oidc-secrets"
    assert vault_secret == OLVaultK8SStaticSecretConfig(
        dest_secret_labels={},
        dest_secret_name=VAULT_SECRET_NAME,
        exclude_raw=True,
        excludes=[".*"],
        labels={},
        mount="secret-operations",
        mount_type="kv-v1",
        name=VAULT_SECRET_NAME,
        namespace="myapp-ns",
        path="sso/myapp",
        refresh_after="1m",
        templates={
            "client_id": '{{ get .Secrets "client_id" }}',
            "client_secret": '{{ get .Secrets "client_secret" }}',
            "realm": '{{ get .Secrets "realm_name" }}',
            "discovery": '{{ get .Secrets "url" }}/.well-known/openid-configuration',
            "session.secret": '{{ get .Secrets "secret" }}',
        },
        vaultauth="myapp-vaultauth",
    )
    assert opts.parent is oidc
    assert opts.delete_before_replace is True
    plugin = oidc.get_full_oidc_plugin_config(unauth_action="auth")
    assert plugin["secretRef"] == VAULT_SECRET_NAME


def test_existing_secret_mode_reads_the_named_secret_without_vault(
    vault_secrets_requested,
):
    """Clusters without Vault hand the component a Secret they already made;
    nothing Vault-backed is created and the plugin reads that Secret.
    """
    oidc = oidc_resources(
        "test-oidc-existing-secret",
        credentials=OLApisixOIDCSecretCredentials(secret_name=LOCAL_SECRET_NAME),
    )

    assert vault_secrets_requested == []
    plugin = oidc.get_full_oidc_plugin_config(unauth_action="auth")
    assert plugin["secretRef"] == LOCAL_SECRET_NAME


def test_oidc_config_requires_a_credential_source():
    """A caller passing only the old flat Vault fields fails on the missing
    ``credentials`` field, so no call site can be left behind silently.
    """
    with pytest.raises(ValidationError, match="credentials"):
        OLApisixOIDCConfig.model_validate(
            {
                "application_name": "myapp",
                "k8s_namespace": "myapp-ns",
                "vault_path": "sso/myapp",
                "vaultauth": "myapp-vaultauth",
            }
        )


def test_a_credential_variant_rejects_the_other_variants_fields():
    """Both sources at once cannot even be written: a Vault variant given a
    ``secret_name`` is an error, not a silently dropped field.
    """
    with pytest.raises(ValidationError, match="secret_name"):
        OLApisixOIDCVaultCredentials.model_validate(
            {
                "path": "sso/myapp",
                "vaultauth": "myapp-vaultauth",
                "secret_name": LOCAL_SECRET_NAME,
            }
        )


def test_oidc_secret_data_derives_the_plugin_keys_from_vault_fields():
    fields = {
        "client_id": "my-client",
        "client_secret": "s3cret",  # pragma: allowlist secret
        "realm_name": "olapps",
        "url": "https://sso.example/realms/olapps",
        "secret": "cookie-key",  # pragma: allowlist secret
    }

    assert oidc_secret_data(fields, include_session_secret=False) == {
        "client_id": "my-client",
        "client_secret": "s3cret",  # pragma: allowlist secret
        "realm": "olapps",
        "discovery": "https://sso.example/realms/olapps/.well-known/openid-configuration",
    }


def test_gateway_session_secrets_differ_per_vault_path():
    """A namespace that reads one client's path must not hold the key that
    encrypts another gateway's session cookie, and neither key is the master.
    """
    master = "master-session-secret"  # pragma: allowlist secret
    learn = gateway_session_secret(master, "secret-operations/sso/mitlearn")
    opik = gateway_session_secret(master, "secret-operations/sso/opik")

    assert learn != opik
    assert master not in (learn, opik)
    # Long enough for the openid-connect schema's session.secret minLength 16.
    assert len(learn) == 64


def test_gateway_session_secret_is_stable_and_follows_the_master():
    """Re-running the stack must not rotate anything; changing the master
    must rotate every path.
    """
    path = "secret-operations/sso/mitlearn"

    assert gateway_session_secret("a-master", path) == gateway_session_secret(
        "a-master", path
    )
    assert gateway_session_secret("a-master", path) != gateway_session_secret(
        "b-master", path
    )


def test_session_cookie_name_is_emitted_flat():
    """lua-resty-session 4.x only reads the flat session.cookie_name key; the
    nested session.cookie.name form is a silent no-op on APISIX 3.17.0+.
    """
    oidc = oidc_resources(
        "test-oidc-cookie-name",
        oidc_session_cookie_name="mitlearn_apisix_session",
    )

    assert oidc.base_oidc_config["session"]["cookie_name"] == "mitlearn_apisix_session"


def test_session_cookie_name_and_domain_coexist():
    """Both flat keys land in the same session block rather than overwriting
    each other -- a broadened cookie domain is the reason the name matters.
    """
    oidc = oidc_resources(
        "test-oidc-cookie-name-and-domain",
        oidc_session_cookie_name="mitlearn_apisix_session",
        oidc_session_cookie_domain=".learn.mit.edu",
    )

    assert oidc.base_oidc_config["session"] == {
        "cookie_name": "mitlearn_apisix_session",
        "cookie_domain": ".learn.mit.edu",
        **EXPLICIT_COOKIE_ATTRIBUTES,
    }


EXPLICIT_COOKIE_ATTRIBUTES = {
    "cookie_secure": True,
    "cookie_http_only": True,
    "cookie_same_site": "Lax",
}


def test_session_cookie_attributes_are_explicit_when_nothing_else_is_set():
    """A caller that sets none of the session options still gets Secure,
    HttpOnly and SameSite=Lax spelled out, and no timeouts, so lua-resty-session
    keeps its own defaults for everything else.
    """
    oidc = oidc_resources("test-oidc-no-session-config")

    assert oidc.base_oidc_config["session"] == EXPLICIT_COOKIE_ATTRIBUTES


def test_session_cookie_http_only_and_same_site_can_be_changed():
    oidc = oidc_resources(
        "test-oidc-cookie-attributes",
        oidc_session_cookie_http_only=False,
        oidc_session_cookie_same_site="Strict",
    )

    session = oidc.get_full_oidc_plugin_config(unauth_action="auth")["config"][
        "session"
    ]
    assert session["cookie_http_only"] is False
    assert session["cookie_same_site"] == "Strict"


def test_session_cookie_same_site_rejects_values_lua_resty_session_does_not():
    """The openid-connect schema enumerates SameSite; a lower-case or unknown
    value would only fail when the ingress controller syncs the route.
    """
    with pytest.raises(ValidationError, match="oidc_session_cookie_same_site"):
        oidc_config(oidc_session_cookie_same_site="lax")


def test_session_cookie_secure_can_be_turned_off():
    oidc = oidc_resources(
        "test-oidc-cookie-not-secure", oidc_session_cookie_secure=False
    )

    assert oidc.base_oidc_config["session"]["cookie_secure"] is False


def test_session_cookie_name_survives_plugin_rendering():
    """The name has to reach the actual plugin config attached to a route, not
    just the component's intermediate dict.
    """
    oidc = oidc_resources(
        "test-oidc-plugin-rendering",
        oidc_session_cookie_name="mitlearn_apisix_session",
    )

    plugin = oidc.get_full_oidc_plugin_config(unauth_action="pass")

    assert plugin["name"] == "openid-connect"
    assert plugin["config"]["session"]["cookie_name"] == "mitlearn_apisix_session"
    assert plugin["config"]["session"]["cookie_secure"] is True
    assert plugin["config"]["unauth_action"] == "pass"


def test_oidc_timeout_is_left_to_the_plugin_by_default():
    oidc = oidc_resources("test-oidc-default-timeout")

    assert (
        "timeout"
        not in oidc.get_full_oidc_plugin_config(unauth_action="auth")["config"]
    )


def test_oidc_timeout_reaches_the_plugin_config():
    oidc = oidc_resources("test-oidc-timeout", oidc_timeout=10)

    plugin = oidc.get_full_oidc_plugin_config(unauth_action="auth")

    assert plugin["config"]["timeout"] == 10


def test_default_plugin_config_does_not_validate_bearer_tokens():
    """Mitxonline and mit_learn rely on these defaults.  Any of these options
    makes the plugin 401 the Open edX-issued bearer tokens mitxonline accepts
    (Rootly INC-10, docs/adr/0013).
    """
    oidc = oidc_resources("test-oidc-no-bearer-validation")

    config = oidc.get_full_oidc_plugin_config(unauth_action="pass")["config"]

    assert not {option for option in BEARER_VALIDATION_OPTIONS if config.get(option)}


def test_plugin_config_sends_pkce_by_default():
    """A Keycloak client can only require PKCE once every route using it sends
    it, so the helper has to emit use_pkce without each caller opting in.
    """
    oidc = oidc_resources("test-oidc-pkce-default")

    config = oidc.get_full_oidc_plugin_config(unauth_action="auth")["config"]

    assert config["use_pkce"] is True


def test_pkce_can_be_turned_off_per_application():
    oidc = oidc_resources("test-oidc-pkce-off", oidc_use_pkce=False)

    assert oidc.base_oidc_config["use_pkce"] is False


def test_access_token_leeway_is_omitted_by_default():
    """0 is the plugin's own default, so callers that don't set it render the
    same plugin config as before the field existed.
    """
    oidc = oidc_resources("test-oidc-no-leeway")

    config = oidc.get_full_oidc_plugin_config(unauth_action="pass")["config"]

    assert "access_token_expires_leeway" not in config


def test_access_token_leeway_reaches_the_plugin_config():
    oidc = oidc_resources(
        "test-oidc-leeway",
        oidc_access_token_expires_leeway=FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS,
    )

    config = oidc.get_full_oidc_plugin_config(unauth_action="pass")["config"]

    assert (
        config["access_token_expires_leeway"]
        == FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS
    )


def test_only_x_userinfo_is_forwarded_by_default():
    """The plugin's own defaults forward X-Access-Token and X-ID-Token too, so
    every header flag is spelled out rather than left to them.
    """
    config = oidc_resources("test-oidc-header-defaults").get_full_oidc_plugin_config(
        unauth_action="pass"
    )["config"]

    assert {key: value for key, value in config.items() if key.startswith("set_")} == {
        "set_userinfo_header": True,
        "set_access_token_header": False,
        "set_id_token_header": False,
        "set_raw_id_token_header": False,
        "set_refresh_token_header": False,
    }


def test_tokens_are_forwarded_only_when_asked_for():
    config = oidc_resources(
        "test-oidc-header-opt-in",
        oidc_set_access_token_header=True,
        oidc_set_id_token_header=True,
    ).get_full_oidc_plugin_config(unauth_action="pass")["config"]

    assert config["set_access_token_header"] is True
    assert config["set_id_token_header"] is True


# ─── Session cookie naming ─────────────────────────────────────────────────────


def test_production_cookie_name_has_no_env_suffix():
    assert apisix_oidc_session_cookie_name("mitlearn", "production") == (
        "mitlearn_apisix_session"
    )


@pytest.mark.parametrize(
    ("env_suffix", "expected"),
    [("qa", "mitlearn_apisix_session_qa"), ("ci", "mitlearn_apisix_session_ci")],
)
def test_non_production_cookie_names_are_suffixed(env_suffix, expected):
    """Suffixing the non-production names is what makes the unsuffixed
    Production name safe: a Production .learn.mit.edu cookie is also delivered
    to api.rc.learn.mit.edu, and must not be the name the RC gateway reads.
    """
    assert apisix_oidc_session_cookie_name("mitlearn", env_suffix) == expected


def test_cookie_name_normalises_hyphens():
    """Application slugs are hyphenated (jupyterhub-authoring); cookie names in
    this codebase are not.
    """
    assert apisix_oidc_session_cookie_name("jupyterhub-authoring", "production") == (
        "jupyterhub_authoring_apisix_session"
    )


def test_mit_learn_helper_matches_generic_helper():
    """Every resource sharing the MIT Learn session derives its name from
    mit_learn_session_cookie_name, so it must not drift from the generic form.
    """
    for env_suffix in ("production", "qa", "ci"):
        assert mit_learn_session_cookie_name(env_suffix) == (
            apisix_oidc_session_cookie_name("mitlearn", env_suffix)
        )


# ─── Stale session cookie cleanup ──────────────────────────────────────────────


def test_cleanup_plugin_runs_in_header_filter():
    """The default log phase is too late to mutate response headers."""
    plugin = stale_session_cookie_cleanup_plugin()

    assert plugin.name == "serverless-post-function"
    assert plugin.config["phase"] == "header_filter"


def test_cleanup_plugin_expires_host_only_variant_by_default():
    (lua,) = stale_session_cookie_cleanup_plugin().config["functions"]

    assert 'name == "session"' in lua
    assert "Max-Age=0" in lua
    assert "Domain=" not in lua


def test_cleanup_plugin_expires_each_named_domain_separately():
    """A cookie's identity is (name, domain, path), so the host-only and
    domain-scoped variants need one deletion each.
    """
    (lua,) = stale_session_cookie_cleanup_plugin(
        cookie_domains=[".learn.mit.edu"],
    ).config["functions"]

    assert lua.count("add_header") == 2
    assert "Domain=.learn.mit.edu" in lua


def test_cleanup_plugin_matches_chunked_cookies():
    """lua-resty-session splits an oversized payload across <name>, <name>2,
    <name>3... (<name>_2 in 3.x) and each chunk is its own cookie to expire.
    test_apisix_lua.py runs the pattern against real cookie names.
    """
    (lua,) = stale_session_cookie_cleanup_plugin().config["functions"]

    assert 'name:match("^session_?%d+$")' in lua


def test_cleanup_plugin_honours_a_custom_stale_name():
    (lua,) = stale_session_cookie_cleanup_plugin(
        stale_cookie_name="mitlearn_apisix_session",
    ).config["functions"]

    assert 'name == "mitlearn_apisix_session"' in lua


# ─── OIDC error callback recovery ──────────────────────────────────────────────


def test_recovery_plugin_runs_in_rewrite_before_openid_connect():
    """openid-connect runs in rewrite; the access phase would be too late."""
    plugin = oidc_gateway_pre_function_plugin()

    assert plugin.name == "serverless-pre-function"
    assert plugin.config["phase"] == "rewrite"


def test_recovery_plugin_defaults_to_the_only_error_production_emits():
    """access_denied means the user pressed Cancel -- restarting the flow there
    would bounce the browser between the gateway and Keycloak.
    """
    options = oidc_gateway_pre_function_plugin().config["oidc_error_recovery"]

    assert options["recoverable_errors"] == ["temporarily_unavailable"]


def test_recovery_plugin_honours_a_custom_error_list():
    options = oidc_gateway_pre_function_plugin(
        recoverable_errors=["temporarily_unavailable", "server_error"],
    ).config["oidc_error_recovery"]

    assert options["recoverable_errors"] == ["temporarily_unavailable", "server_error"]


def test_recovery_plugin_honours_an_explicit_empty_error_list():
    """An empty list means "recover nothing" -- the way to make the plugin a
    no-op without detaching it from every route on a shared config.
    """
    options = oidc_gateway_pre_function_plugin(
        recoverable_errors=[],
    ).config["oidc_error_recovery"]

    assert options["recoverable_errors"] == []


def test_recovery_plugin_passes_guard_settings_as_config():
    """Tunables travel on the plugin config and are read off ``conf`` in Lua,
    so nothing is interpolated into the shipped source.
    """
    options = oidc_gateway_pre_function_plugin(
        guard_cookie_name="custom_guard",
        guard_max_age=90,
    ).config["oidc_error_recovery"]

    assert options["guard_cookie_name"] == "custom_guard"
    assert options["guard_max_age"] == 90


def test_recovery_plugin_ships_the_lua_files_verbatim():
    """The function bodies are the checked-in .lua files, not generated strings --
    no configuration is interpolated into either.
    """
    sources = oidc_gateway_pre_function_plugin(
        guard_cookie_name="custom_guard",
        recoverable_errors=["server_error"],
        canonical_redirect_status=301,
    ).config["functions"]

    assert sources == [
        apisix_module.CANONICAL_HTTPS_REDIRECT_LUA,
        apisix_module.OIDC_ERROR_RECOVERY_LUA,
    ]
    for source in sources:
        assert "custom_guard" not in source
        assert "server_error" not in source


def test_canonical_redirect_runs_before_error_recovery():
    """serverless/init.lua stops at the first function returning a code, so the
    origin has to be canonical before the recovery function can redirect back
    into a login flow -- otherwise recovery would target an http:// origin.
    """
    sources = oidc_gateway_pre_function_plugin().config["functions"]

    assert "canonical_https_redirect" in sources[0]
    assert "oidc_error_recovery" in sources[1]


def test_identity_proof_is_off_by_default():
    plugin = oidc_gateway_pre_function_plugin()

    assert plugin.secret_ref is None
    assert apisix_module.ADD_GATEWAY_PROOF_LUA not in plugin.config["functions"]


def test_identity_proof_reads_its_secret_through_the_secret_ref():
    """The route names the Secret; the value never appears in the route spec."""
    k8s_name = "app-proof"
    plugin = oidc_gateway_pre_function_plugin(identity_proof_secret_name=k8s_name)

    assert plugin.model_dump(by_alias=True)["secretRef"] == k8s_name
    assert plugin.config["functions"][-1] == apisix_module.ADD_GATEWAY_PROOF_LUA
    assert apisix_module.IDENTITY_PROOF_SECRET_KEY not in plugin.config


def test_canonical_redirect_status_reaches_the_config_block():
    config = oidc_gateway_pre_function_plugin(canonical_redirect_status=301).config

    assert config["canonical_https_redirect"]["status"] == 301


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_every_status_ngx_redirect_accepts_is_allowed(status):
    config = oidc_gateway_pre_function_plugin(canonical_redirect_status=status).config

    assert config["canonical_https_redirect"]["status"] == status


@pytest.mark.parametrize("status", [200, 304, 305, 418, 500])
def test_a_status_ngx_redirect_rejects_fails_at_preview(status):
    """ngx.redirect raises a Lua error outside {301,302,303,307,308}, and the
    config block carrying this is not in serverless-pre-function's schema, so
    APISIX would not reject it either -- an unchecked value would first surface
    as a 500 on live traffic.  This has to fail while the stack is being built.
    """
    with pytest.raises(ValueError, match=r"ngx\.redirect rejects anything else"):
        oidc_gateway_pre_function_plugin(canonical_redirect_status=status)


def test_canonical_redirect_can_be_disabled():
    """A host that must keep answering on plain HTTP drops the function without
    losing the error-callback recovery it necessarily shares a plugin with.
    """
    config = oidc_gateway_pre_function_plugin(canonical_https_redirect=False).config

    assert config["functions"] == [apisix_module.OIDC_ERROR_RECOVERY_LUA]


def test_canonical_redirect_lua_reads_its_settings_off_conf():
    """Guards the contract between the .lua file and the config block above."""
    source = apisix_module.CANONICAL_HTTPS_REDIRECT_LUA

    assert "conf.canonical_https_redirect" in source
    assert "opts.status" in source


def test_recovery_lua_reads_its_settings_off_conf():
    """Guards the contract between the .lua file and the config block above."""
    source = apisix_module.OIDC_ERROR_RECOVERY_LUA

    assert "conf.oidc_error_recovery" in source
    assert "opts.recoverable_errors" in source
    assert "opts.guard_cookie_name" in source
    assert "opts.guard_max_age" in source


# ─── Shared plugin defaults ────────────────────────────────────────────────────


def shared_plugins(name: str, **overrides) -> OLApisixSharedPlugins:
    """Build a shared plugin config with the fields every caller has to supply.

    ``cors_allow_origins`` has no default on the model on purpose, so that a
    new gateway cannot inherit a wildcard by omission. Tests that are not about
    CORS get a placeholder here; the ones that are pass their own.
    """
    overrides.setdefault("cors_allow_origins", ["https://myapp.mit.edu"])
    return OLApisixSharedPlugins(
        name,
        plugin_config=OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            **overrides,
        ),
    )


def plugin_named(plugins, name):
    """Return the single plugin entry called ``name``, or None if absent."""
    matches = [plugin for plugin in plugins if plugin["name"] == name]
    assert len(matches) <= 1, f"{name} rendered more than once"
    return matches[0] if matches else None


@contextmanager
def stack_env(env_suffix: str):
    """Pretend the component is being rendered against a given environment.

    ``parse_stack`` is imported into the apisix module's namespace, and the
    mocks fix the stack name process-wide, so patching the reference there is
    the only way to exercise the per-environment gate.
    """
    original = apisix_module.parse_stack
    with patch.object(
        apisix_module,
        "parse_stack",
        lambda: replace(original(), env_suffix=env_suffix),
    ):
        yield


@pulumi.runtime.test
def test_gzip_is_attached_by_default():
    """APISIX loads the gzip plugin cluster-wide, but a plugin does nothing
    until a route or plugin config references it -- for a long time this one
    referenced it nowhere and every shared-gateway response went out
    uncompressed. Attaching it is the default now.
    """
    with stack_env("qa"):
        plugins = shared_plugins("test-shared-plugins-gzip-qa")

    def check(spec):
        gzip = plugin_named(spec["plugins"], "gzip")
        assert gzip is not None
        assert gzip["enable"] is True

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_is_attached_in_production():
    """Production was gated behind a non-production soak because the risk was
    never correctness -- APISIX loads gzip everywhere -- but CPU on a gateway
    whose HPA scales on CPU. The soak plus a measurement against real peak
    egress retired that gate, so Production is no longer a special case.
    """
    with stack_env("production"):
        plugins = shared_plugins("test-shared-plugins-gzip-production")

    def check(spec):
        assert plugin_named(spec["plugins"], "gzip") is not None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_can_be_forced_off_in_production():
    """The opt-out has to reach Production, since that is where an application
    that streams incrementally under a compressible content type would actually
    be hurt by the compression buffers.
    """
    with stack_env("production"):
        plugins = shared_plugins(
            "test-shared-plugins-gzip-production-opt-out",
            enable_gzip=False,
        )

    def check(spec):
        assert plugin_named(spec["plugins"], "gzip") is None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_can_be_forced_off_outside_production():
    """The override has to work in both directions -- an app that streams, or
    is otherwise a bad fit for compression, opts out of the soak too.
    """
    with stack_env("qa"):
        plugins = shared_plugins(
            "test-shared-plugins-gzip-qa-opt-out",
            enable_gzip=False,
        )

    def check(spec):
        assert plugin_named(spec["plugins"], "gzip") is None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_is_independent_of_enable_defaults():
    """Gzip carries its own flag rather than riding in __default_plugins, so
    enable_defaults=False does not turn it off -- same contract as
    opentelemetry. enable_gzip=False is the way to drop it.
    """
    with stack_env("qa"):
        plugins = shared_plugins(
            "test-shared-plugins-gzip-without-defaults",
            enable_defaults=False,
        )

    def check(spec):
        assert plugin_named(spec["plugins"], "gzip") is not None
        # The actual defaults are gone, confirming the flag is doing the work.
        assert plugin_named(spec["plugins"], "cors") is None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_reaches_the_gateway_api_plugin_config():
    """The v1alpha1 PluginConfig is rendered by a separate comprehension that
    rewrites each entry, so Gateway API HTTPRoutes need their own assertion
    rather than inheriting the v2 one.
    """
    plugins = shared_plugins("test-shared-plugins-gzip-gateway-api")

    def check(spec):
        gzip = plugin_named(spec["plugins"], "gzip")
        assert gzip is not None
        # v1alpha1 accepts only name and config -- ``enable`` is v2-only.
        assert set(gzip) == {"name", "config"}

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_recovery_plugin_renders_into_the_v2_plugin_config():
    """The applications attach this to a host's shared plugin config rather
    than per route, so it has to survive that normalisation.
    """
    plugins = shared_plugins(
        "test-shared-plugins-oidc-recovery-v2",
        plugins=[oidc_gateway_pre_function_plugin()],
    )

    def check(spec):
        recovery = plugin_named(spec["plugins"], "serverless-pre-function")
        assert recovery is not None
        assert recovery["config"]["phase"] == "rewrite"
        # The settings block is not part of serverless-pre-function's schema.
        # It reaches the gateway because the CRD marks config
        # x-kubernetes-preserve-unknown-fields, the controller holds it as raw
        # apiextensionsv1.JSON, ADC as map[string]any, and APISIX's serverless
        # schema does not set additionalProperties.  If a future version
        # tightens any of those, this is the assertion that should fail first.
        assert recovery["config"]["oidc_error_recovery"] == {
            "recoverable_errors": ["temporarily_unavailable"],
            "session_cookie_names": [],
            "guard_cookie_name": "apisix_oidc_recovery",
            "guard_max_age": 60,
            "restart_dict_name": "ol-oidc-recovery",
            "max_restarts": 1,
        }

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_recovery_plugin_reaches_the_gateway_api_plugin_config():
    """v1alpha1 drops secretRef, which this plugin sets to None -- a shape the
    other shared plugins do not exercise.
    """
    plugins = shared_plugins(
        "test-shared-plugins-oidc-recovery-gateway-api",
        plugins=[oidc_gateway_pre_function_plugin()],
    )

    def check(spec):
        recovery = plugin_named(spec["plugins"], "serverless-pre-function")
        assert recovery is not None
        assert set(recovery) == {"name", "config"}

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_does_not_compress_streaming_or_precompressed_types():
    """text/event-stream is excluded so SSE responses are not held back by the
    compression buffers, and already-compressed formats are excluded so they
    do not burn gateway CPU for no gain. Both are easy to undo by accident
    when someone widens the list.
    """
    plugins = shared_plugins("test-shared-plugins-gzip-types")

    def check(spec):
        types = plugin_named(spec["plugins"], "gzip")["config"]["types"]
        assert "text/event-stream" not in types
        for precompressed in (
            "image/png",
            "video/mp4",
            "font/woff2",
            "application/zip",
        ):
            assert precompressed not in types

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_gzip_compression_level_stays_cheap():
    """comp_level is pinned to NGINX's own default of 1 on purpose: this
    attaches to every route on a gateway whose HPA scales on CPU. Raising it
    is a deliberate decision to make with measurement in hand, not a drive-by.
    """
    plugins = shared_plugins("test-shared-plugins-gzip-comp-level")

    def check(spec):
        config = plugin_named(spec["plugins"], "gzip")["config"]
        assert config["comp_level"] == 1
        assert config["vary"] is True

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


# ─── enable_cors ───────────────────────────────────────────────────────────────

# The other three defaults, which enable_cors=False must leave untouched.
_NON_CORS_DEFAULTS = ("redirect", "response-rewrite", "prometheus")


@pulumi.runtime.test
def test_cors_is_attached_by_default():
    """The default plugin grants credentials only to the supplied origins; the
    old "**" reflected any request Origin and let the browser send cookies.
    """
    plugins = shared_plugins("test-shared-plugins-cors-default")

    def check(spec):
        cors = plugin_named(spec["plugins"], "cors")
        assert cors is not None
        assert cors["enable"] is True
        assert cors["config"]["allow_origins"] == "https://myapp.mit.edu"
        assert cors["config"]["allow_credential"] is True

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_can_be_disabled():
    """An internal tool referencing this config for prometheus/otel/gzip must
    not also pick up a browser-facing origin grant.
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-off",
        enable_cors=False,
    )

    def check(spec):
        assert plugin_named(spec["plugins"], "cors") is None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_disabled_removes_only_cors():
    """The filter runs over the rendered list rather than lifting cors out of
    __default_plugins, so a bad predicate would silently take the neighbouring
    defaults with it -- and losing prometheus or response-rewrite this way
    would show up as missing metrics, not as an error.
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-off-only-cors",
        enable_cors=False,
    )

    def check(spec):
        for name in _NON_CORS_DEFAULTS:
            assert plugin_named(spec["plugins"], name) is not None, name
        assert plugin_named(spec["plugins"], "gzip") is not None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_reaches_the_gateway_api_plugin_config():
    """v1alpha1 is rendered by its own comprehension over the same list, so the
    Gateway API path needs its own assertion rather than inheriting the v2 one.
    """
    plugins = shared_plugins("test-shared-plugins-cors-gateway-api")

    def check(spec):
        cors = plugin_named(spec["plugins"], "cors")
        assert cors is not None
        # v1alpha1 accepts only name and config -- ``enable`` is v2-only.
        assert set(cors) == {"name", "config"}
        assert cors["config"]["allow_credential"] is True

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_disabled_reaches_the_gateway_api_plugin_config():
    """The opt-out has to hold on both CRDs: an application that passes
    enable_cors=False and is later moved from a legacy ApisixRoute to an
    HTTPRoute would otherwise get the origin grant back on the way across.
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-off-gateway-api",
        enable_cors=False,
    )

    def check(spec):
        assert plugin_named(spec["plugins"], "cors") is None
        for name in _NON_CORS_DEFAULTS:
            assert plugin_named(spec["plugins"], name) is not None, name

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


# ─── render_only ───────────────────────────────────────────────────────────────


def test_shared_plugins_create_both_crs_by_default():
    """Legacy ApisixRoute/Ingress callers reference the v2 CR by name, so the
    default must keep creating it.
    """
    plugins = shared_plugins("test-shared-plugins-default-crs")

    assert plugins.shared_plugin_apisix_pluginconfig_resource is not None
    assert plugins.shared_plugin_pluginconfig_resource is not None
    assert plugins.resource_name == "myapp-shared-plugins"


def test_render_only_creates_no_crs_but_keeps_plugin_list():
    """A Gateway API-only application needs the rendered list for
    OLApisixHTTPRoute to merge, and nothing else: no route references either
    shared CR by name.
    """
    plugins = shared_plugins("test-shared-plugins-render-only", render_only=True)

    assert plugins.shared_plugin_apisix_pluginconfig_resource is None
    assert plugins.shared_plugin_pluginconfig_resource is None
    names = [plugin.name for plugin in plugins.plugin_list]
    for expected in ("redirect", "cors", "response-rewrite", "prometheus", "gzip"):
        assert expected in names, expected


def test_render_only_refuses_to_hand_out_resource_name():
    """A route given this name as plugin_config_name would point at a CR that
    does not exist, so asking for it fails at preview instead.
    """
    plugins = shared_plugins("test-shared-plugins-render-only-name", render_only=True)

    with pytest.raises(ValueError, match="render_only"):
        _ = plugins.resource_name


# ─── gateway_global_pre_function_plugin wiring ────────────────────────────────
#
# The test-nginx suite drives the Lua directly with a hand-built config, so it
# cannot catch a Python-side regression: a builder that shipped the wrong file,
# ran in the access phase, or dropped a header from the list would pass all of
# it.  These cover the seam between the two.


def test_identity_strip_plugin_runs_in_rewrite_before_openid_connect():
    """openid-connect is a rewrite plugin (priority 2599) and a global rule's
    rewrite phase runs ahead of the matched route's.  In the access phase this
    would land after openid-connect had already read the request.
    """
    plugin = gateway_global_pre_function_plugin()

    assert plugin.name == "serverless-pre-function"
    assert plugin.config["phase"] == "rewrite"


def test_identity_strip_plugin_ships_the_lua_verbatim():
    """The function body is the checked-in .lua file -- the header list travels
    as config and is read off ``conf``, not interpolated into the source.
    """
    plugin = gateway_global_pre_function_plugin(header_names=["X-Interpolation-Canary"])

    assert plugin.config["functions"] == [
        apisix_module.CANONICAL_HTTPS_REDIRECT_LUA,
        apisix_module.STRIP_CLIENT_IDENTITY_HEADERS_LUA,
    ]
    assert not [
        fn for fn in plugin.config["functions"] if "X-Interpolation-Canary" in fn
    ]


def test_global_canonical_redirect_is_scoped_to_openid_connect_routes():
    """The global rule runs on every route in the cluster.  Unscoped, it would
    also redirect routes that never had the bug, e.g. a plain-HTTP in-cluster
    caller of a non-OIDC route.
    """
    conf = gateway_global_pre_function_plugin().config["canonical_https_redirect"]

    assert conf == {"status": 308, "require_openid_connect": True}


def test_identity_strip_plugin_defaults_to_the_gateway_identity_headers():
    headers = gateway_global_pre_function_plugin().config["identity_header_strip"][
        "headers"
    ]

    assert headers == list(GATEWAY_IDENTITY_HEADERS)


def test_identity_strip_plugin_covers_everything_openid_connect_mints():
    """openid-connect.lua clears-then-sets these four (3.18.0, lines 1174-1177
    and 1482-1500).  Dropping one silently reopens the hole under that name.
    """
    headers = gateway_global_pre_function_plugin().config["identity_header_strip"][
        "headers"
    ]

    assert set(headers) == {
        "X-Userinfo",
        "X-ID-Token",
        "X-Raw-ID-Token",
        "X-Refresh-Token",
    }


def test_identity_strip_plugin_leaves_the_tika_shared_secret_alone():
    """X-Access-Token is a *client* credential here, not a gateway assertion:
    Tika's route validates it in the access phase -- after this runs -- and
    mit-learn sends it on every extraction request.  Stripping it cluster-wide
    would 401 all content extraction while protecting nothing, since no
    application reads it as an identity claim.  Authorization is out for the
    same reason at much larger scale.
    """
    headers = gateway_global_pre_function_plugin().config["identity_header_strip"][
        "headers"
    ]

    assert "X-Access-Token" not in headers
    assert "Authorization" not in headers


def test_identity_strip_plugin_clears_the_access_token_aliases_by_default():
    """openid-connect clears only the dash spelling of a client's
    X-Access-Token, so ``X_Access_Token`` reaches an app that reads the
    gateway's access token unless this clears it.  The dash spelling stays for
    Tika, which is why it is an alias entry and not a ``headers`` one.
    """
    conf = gateway_global_pre_function_plugin().config["identity_header_strip"]

    assert conf["alias_headers"] == list(GATEWAY_IDENTITY_HEADER_ALIASES)
    assert conf["alias_headers"] == ["X-Access-Token"]


def test_identity_strip_plugin_honours_a_custom_alias_list():
    conf = gateway_global_pre_function_plugin(
        alias_header_names=["X-Custom-Token"],
    ).config["identity_header_strip"]

    assert conf["alias_headers"] == ["X-Custom-Token"]
    assert conf["headers"] == list(GATEWAY_IDENTITY_HEADERS)


def test_identity_strip_plugin_honours_a_custom_header_list():
    headers = gateway_global_pre_function_plugin(
        header_names=["X-Custom-Identity"],
    ).config["identity_header_strip"]["headers"]

    assert headers == ["X-Custom-Identity"]


def test_identity_strip_plugin_emits_a_list_not_a_tuple():
    """The config is rendered into a CRD spec, and a tuple round-trips through
    the Pulumi/Kubernetes provider differently from a list.
    """
    headers = gateway_global_pre_function_plugin().config["identity_header_strip"][
        "headers"
    ]

    assert isinstance(headers, list)


# ─── Rate limiting ──────────────────────────────────────────────────────────────


@pulumi.runtime.test
def test_rate_limiting_is_absent_by_default():
    """enable_rate_limiting defaults to off so that turning it on for one
    application does not change behaviour for other services sharing this
    component.
    """
    plugins = shared_plugins("test-shared-plugins-ratelimit-default")

    def check(spec):
        assert plugin_named(spec["plugins"], "limit-conn") is None
        assert plugin_named(spec["plugins"], "limit-req") is None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_rate_limiting_emits_both_plugins_on_apisix_pluginconfig():
    """Opting in attaches both limit-conn (concurrency) and limit-req
    (request rate) to the legacy v2 ApisixPluginConfig CRD.
    """
    plugins = shared_plugins(
        "test-shared-plugins-ratelimit-v2", enable_rate_limiting=True
    )

    def check(spec):
        assert plugin_named(spec["plugins"], "limit-conn") is not None
        assert plugin_named(spec["plugins"], "limit-req") is not None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_rate_limiting_emits_both_plugins_on_gateway_api_pluginconfig():
    """The v1alpha1 PluginConfig is rendered by a separate comprehension, so
    Gateway API HTTPRoutes need their own assertion rather than inheriting
    the v2 one -- same contract as gzip.
    """
    plugins = shared_plugins(
        "test-shared-plugins-ratelimit-v1alpha1", enable_rate_limiting=True
    )

    def check(spec):
        assert plugin_named(spec["plugins"], "limit-conn") is not None
        assert plugin_named(spec["plugins"], "limit-req") is not None

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_rate_limiting_custom_thresholds_propagate():
    """Custom thresholds reach the rendered plugin config rather than the
    defaults silently winning.
    """
    plugins = shared_plugins(
        "test-shared-plugins-ratelimit-custom",
        enable_rate_limiting=True,
        rate_limit_key="consumer_name",
        rate_limit_rejected_code=503,
        rate_limit_requests_per_second=10,
        rate_limit_burst=5,
        rate_limit_max_concurrent=20,
        rate_limit_concurrent_burst=10,
    )

    def check(spec):
        limit_conn = plugin_named(spec["plugins"], "limit-conn")["config"]
        assert limit_conn["conn"] == 20
        assert limit_conn["burst"] == 10
        assert limit_conn["key"] == "consumer_name"
        assert limit_conn["rejected_code"] == 503

        limit_req = plugin_named(spec["plugins"], "limit-req")["config"]
        assert limit_req["rate"] == 10
        assert limit_req["burst"] == 5
        assert limit_req["key"] == "consumer_name"
        assert limit_req["rejected_code"] == 503

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


def test_rate_limit_rejected_code_rejects_out_of_range():
    with pytest.raises(ValidationError):
        OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            rate_limit_rejected_code=100,
        )


@pytest.mark.parametrize(
    "field",
    [
        "rate_limit_requests_per_second",
        "rate_limit_max_concurrent",
    ],
)
def test_rate_limit_positive_fields_reject_non_positive(field):
    overrides: dict[str, Any] = {field: 0}
    with pytest.raises(ValidationError):
        OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            **overrides,
        )


@pytest.mark.parametrize(
    "field",
    [
        "rate_limit_burst",
        "rate_limit_concurrent_burst",
    ],
)
def test_rate_limit_burst_fields_reject_negative(field):
    overrides: dict[str, Any] = {field: -1}
    with pytest.raises(ValidationError):
        OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            **overrides,
        )


# ─── Shared plugin variants ─────────────────────────────────────────────────────


def learn_shaped_variants():
    """Two variants on one host, shaped like api.learn.mit.edu's."""
    return ol_apisix_shared_plugins_variants(
        plugin_config=OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            cors_allow_origins=["https://myapp.mit.edu"],
            plugins=[oidc_gateway_pre_function_plugin()],
        ),
        variants=[
            OLApisixSharedPluginsVariant(
                name="test-variants-base",
                resource_suffix="ol-shared-plugins",
            ),
            OLApisixSharedPluginsVariant(
                name="test-variants-browser",
                resource_suffix="ol-browser-shared-plugins",
                enable_rate_limiting=True,
            ),
        ],
    )


@pulumi.runtime.test
def test_variants_render_the_same_plugins_apart_from_rate_limiting():
    """The whole point of the factory. Two hand-written configs on one host
    diverge silently -- a plugin on only one of them changes behaviour by
    request Origin, and it has shipped that way twice on api.learn. Rate
    limiting is the one difference a variant is allowed to carry.
    """
    variants = learn_shaped_variants()
    rate_limit_plugins = {"limit-conn", "limit-req"}

    def check(specs):
        base, browser = specs
        base_names = [plugin["name"] for plugin in base["plugins"]]
        browser_names = [
            plugin["name"]
            for plugin in browser["plugins"]
            if plugin["name"] not in rate_limit_plugins
        ]
        assert base_names, "nothing was compared"
        assert base_names == browser_names
        assert rate_limit_plugins.isdisjoint(base_names)
        assert rate_limit_plugins.issubset(
            {plugin["name"] for plugin in browser["plugins"]}
        )

    return pulumi.Output.all(
        variants["ol-shared-plugins"].shared_plugin_apisix_pluginconfig_resource.spec,
        variants[
            "ol-browser-shared-plugins"
        ].shared_plugin_apisix_pluginconfig_resource.spec,
    ).apply(check)


@pulumi.runtime.test
def test_variants_render_the_same_plugins_on_gateway_api_pluginconfig():
    """The v1alpha1 PluginConfig is built by its own comprehension, so it needs
    its own assertion rather than inheriting the v2 one.
    """
    variants = learn_shaped_variants()

    rate_limit_plugins = {"limit-conn", "limit-req"}

    def check(specs):
        base, browser = specs
        base_names = [plugin["name"] for plugin in base["plugins"]]
        browser_names = [
            plugin["name"]
            for plugin in browser["plugins"]
            if plugin["name"] not in rate_limit_plugins
        ]
        assert base_names, "nothing was compared"
        assert base_names == browser_names
        # Without these the filter above turns into a no-op the moment the
        # v1alpha1 comprehension stops emitting the rate-limit plugins, and
        # this test stays green while every Gateway API browser route loses
        # its rate limiting.
        assert rate_limit_plugins.isdisjoint(base_names)
        assert rate_limit_plugins.issubset(
            {plugin["name"] for plugin in browser["plugins"]}
        )

    return pulumi.Output.all(
        variants["ol-shared-plugins"].shared_plugin_pluginconfig_resource.spec,
        variants["ol-browser-shared-plugins"].shared_plugin_pluginconfig_resource.spec,
    ).apply(check)


def test_variants_keep_distinct_crd_names():
    """Routes reference a variant by the CRD metadata.name that
    resource_suffix produces, so the suffix has to reach the component.
    """
    variants = learn_shaped_variants()
    assert variants["ol-shared-plugins"].resource_name == "myapp-ol-shared-plugins"
    assert (
        variants["ol-browser-shared-plugins"].resource_name
        == "myapp-ol-browser-shared-plugins"
    )


def test_variants_reject_a_duplicate_resource_suffix():
    """Both CRDs would be created under one metadata.name and the second would
    win, which is a silent swap of a host's plugin list.
    """
    with pytest.raises(ValueError, match="distinct resource_suffix"):
        ol_apisix_shared_plugins_variants(
            plugin_config=OLApisixSharedPluginsConfig(
                application_name="myapp",
                k8s_namespace="myapp-ns",
                cors_allow_origins=["https://myapp.mit.edu"],
            ),
            variants=[
                OLApisixSharedPluginsVariant(
                    name="test-variants-dupe-a", resource_suffix="same"
                ),
                OLApisixSharedPluginsVariant(
                    name="test-variants-dupe-b", resource_suffix="same"
                ),
            ],
        )


@pytest.mark.parametrize(
    "field",
    [
        "enable_rate_limiting",
        "resource_suffix",
    ],
)
def test_variants_reject_per_variant_fields_on_the_shared_config(field):
    """Converting a single-config application to the factory means moving
    these onto a variant. Left behind on the shared config they would be
    silently discarded, which for enable_rate_limiting means dropping rate
    limiting from every route on the host with nothing to show for it.
    """
    values = {"enable_rate_limiting": True, "resource_suffix": "ol-shared-plugins"}
    overrides: dict[str, Any] = {field: values[field]}
    with pytest.raises(ValueError, match="belong to a variant"):
        ol_apisix_shared_plugins_variants(
            plugin_config=OLApisixSharedPluginsConfig(
                application_name="myapp",
                k8s_namespace="myapp-ns",
                cors_allow_origins=["https://myapp.mit.edu"],
                **overrides,
            ),
            variants=[
                OLApisixSharedPluginsVariant(
                    name="test-variants-misplaced",
                    resource_suffix="ol-shared-plugins",
                ),
            ],
        )


def test_variant_cannot_carry_its_own_plugin_list():
    """``extra="forbid"`` is what makes the shared list structural: a
    per-variant ``plugins`` is an error rather than a silently ignored field.
    """
    with pytest.raises(ValidationError):
        OLApisixSharedPluginsVariant.model_validate(
            {
                "name": "test-variant-own-plugins",
                "resource_suffix": "ol-shared-plugins",
                "plugins": [oidc_gateway_pre_function_plugin()],
            }
        )


SHARED_PLUGINS_CLASS = "OLApisixSharedPlugins"
SHARED_PLUGINS_FACTORY = "ol_apisix_shared_plugins_variants"


def _local_names_for(tree, target):
    """Return every name ``target`` is bound to in this module."""
    names = {target}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(
                alias.asname
                for alias in node.names
                if alias.name == target and alias.asname
            )
    return names


def _string_constants(tree):
    """Map each name bound exactly once, to a string literal, in this module.

    A name that is also assigned anything else (or a different literal) is left
    out, so a lookup never resolves to a value the name might not hold.
    """
    bindings: dict[str, list[object]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        value = (
            node.value.value
            if isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            else object()
        )
        for target in node.targets:
            if isinstance(target, ast.Name):
                bindings.setdefault(target.id, []).append(value)
    return {
        name: values[0]
        for name, values in bindings.items()
        if len(values) == 1 and isinstance(values[0], str)
    }


def _application_name_of(call, module_key, constants):
    """Return the host key of an OLApisixSharedPlugins call, or None.

    A string literal, or a name bound once to one, is the application name.
    Any other expression (``base_name`` read from stack config, say) cannot be
    evaluated statically, so it is keyed by its source text within the module:
    two hand-written configs off the same expression still collide, and it
    never collides with another module's.

    None means ``plugin_config`` is not an inline constructor call carrying an
    ``application_name``, so there is nothing to key on.
    """
    for keyword in call.keywords:
        if keyword.arg != "plugin_config" or not isinstance(keyword.value, ast.Call):
            continue
        for inner in keyword.value.keywords:
            if inner.arg != "application_name":
                continue
            value = inner.value
            if isinstance(value, ast.Constant):
                return value.value
            if isinstance(value, ast.Name) and value.id in constants:
                return constants[value.id]
            return f"{module_key}::{ast.unparse(value)}"
    return None


def _shared_plugin_calls(tree, module_key):
    """Yield ``(lineno, kind, host key)`` for each relevant call.

    ``kind`` is ``"direct"`` for a bare ``OLApisixSharedPlugins(...)``
    construction and ``"factory"`` for one routed through
    ``ol_apisix_shared_plugins_variants``, which renders several configs off
    one shared plugin list and so is not itself a "more than one" violation
    below. Counts attribute-style calls (``apisix.OLApisixSharedPlugins(...)``)
    and aliased imports as well as bare ones, so neither spelling slips past
    the check below.
    """
    direct_names = _local_names_for(tree, SHARED_PLUGINS_CLASS)
    factory_names = _local_names_for(tree, SHARED_PLUGINS_FACTORY)
    constants = _string_constants(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Name) and func.id in direct_names) or (
            isinstance(func, ast.Attribute) and func.attr == SHARED_PLUGINS_CLASS
        ):
            kind = "direct"
        elif (isinstance(func, ast.Name) and func.id in factory_names) or (
            isinstance(func, ast.Attribute) and func.attr == SHARED_PLUGINS_FACTORY
        ):
            kind = "factory"
        else:
            continue
        yield node.lineno, kind, _application_name_of(node, module_key, constants)


def test_no_application_hand_writes_two_shared_plugin_configs():
    """A host that needs a second shared plugin config has to go through
    ol_apisix_shared_plugins_variants, so the plugin list is shared by
    construction. Two configs built by hand for one application is the shape
    that drifted twice on api.learn, and the component tests above cannot see
    it because they only ever exercise one config at a time.

    A host already on the factory is not exempt from this: a single manual
    OLApisixSharedPlugins call added alongside it has a count of one, which is
    exactly the "safe" count for a host with no factory call at all -- the
    check below has to know which hosts are on the factory to tell those two
    apart.

    Grouped by ``application_name`` across the whole tree rather than per file:
    the invariant is one plugin list per host, so two configs for two different
    applications are fine wherever they live (edxapp and meilisearch are that
    case today), and splitting one host's two configs into sibling modules is
    not a way out.
    """
    applications = Path(__file__).parents[4] / "src/ol_infrastructure/applications"
    modules = sorted(applications.rglob("*.py"))
    direct_hosts: collections.Counter[str] = collections.Counter()
    factory_hosts: collections.Counter[str] = collections.Counter()
    unparsed = {}
    unkeyed = []
    for module in modules:
        module_key = str(module.relative_to(applications))
        try:
            tree = ast.parse(module.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError) as exc:
            unparsed[module_key] = str(exc)
            continue
        for lineno, kind, host in _shared_plugin_calls(tree, module_key):
            if host is None:
                unkeyed.append(f"{module_key}:{lineno}")
                continue
            (factory_hosts if kind == "factory" else direct_hosts)[host] += 1

    # Without these the test passes by scanning nothing -- a moved test file
    # (parents[4] no longer resolving) or a renamed class would leave it
    # permanently green, and it is the only guard behind the invariant.
    assert modules, f"scanned no application modules under {applications}"
    assert direct_hosts or factory_hosts, (
        f"found no {SHARED_PLUGINS_CLASS}/{SHARED_PLUGINS_FACTORY} calls under "
        f"{applications}"
    )
    assert not unparsed, f"could not parse: {unparsed}"
    assert not unkeyed, (
        f"{SHARED_PLUGINS_CLASS}/{SHARED_PLUGINS_FACTORY} calls with no inline "
        f"plugin_config=OLApisixSharedPluginsConfig(application_name=...), which "
        f"this check cannot key by host: {unkeyed}. Pass the config inline, or "
        "teach _application_name_of to resolve the new shape."
    )

    offenders = {}
    for host in direct_hosts.keys() | factory_hosts.keys():
        direct, factory = direct_hosts[host], factory_hosts[host]
        if factory > 1 or (factory and direct) or (not factory and direct > 1):
            offenders[host] = {"direct": direct, "factory": factory}
    assert not offenders, (
        "These applications build more than one shared plugin list for the "
        f"same host: {offenders} (counts are direct OLApisixSharedPlugins "
        "calls vs. ol_apisix_shared_plugins_variants calls). Route every "
        "config for a host through one ol_apisix_shared_plugins_variants "
        "call instead."
    )


# ─── Browser traffic match exprs ────────────────────────────────────────────────

# What the mit-learn SSR layer sends (mitodl/mit-learn#4061); the bare form is
# sent when NEXT_PUBLIC_VERSION is unset.
MIT_LEARN_SSR_UAS = ["mit-learn-ssr/v0.61.2", "mit-learn-ssr"]

# User-Agent strings observed on api.learn.mit.edu, 2026-09-21. The crawlers all
# send the site's own Origin, so the Origin match alone does not separate them
# from a browser -- which is the whole reason the User-Agent clause exists.
# STOCK_AXIOS_UA was the SSR layer's before #4061. Any caller still sending it
# is not the SSR layer, so it stays on the rate-limited routes.
STOCK_AXIOS_UA = "axios/1.12.2"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CRAWLER_UAS = [
    "DuckDuckBot/1.0; (+http://duckduckgo.com/duckduckbot.html)",
    "DuckAssistBot/1.2; (+http://duckduckgo.com/duckassistbot.html)",
    "amazon-bedrock-knowledgebase-on-behalf-of-9b9b0185",
]


def expr_for_header(exprs, name):
    """Return the single expr whose subject is the named header."""
    matches = [e for e in exprs if e["subject"]["name"] == name]
    assert len(matches) == 1, f"{name} appears {len(matches)} times"
    return matches[0]


def browser_exprs():
    """Exprs shaped like api.learn's, for the assertions below."""
    return browser_traffic_match_exprs(
        r"^https://learn\.mit\.edu$", FIRST_PARTY_SERVICE_CLIENT_UA_REGEX
    )


def test_browser_traffic_match_exprs_requires_the_site_origin():
    """Only the site's own Origin selects the rate-limited routes.

    re.search, not re.match, throughout these tests: APISIX evaluates these
    with ngx.re.find, which is a substring search, so re.match would silently
    supply an anchor the real matcher does not have and hide an unanchored
    value.
    """
    exprs = browser_exprs()
    origin = expr_for_header(exprs, "Origin")
    assert origin["op"] == "RegexMatch"
    assert origin["subject"]["scope"] == "Header"
    assert re.search(origin["value"], "https://learn.mit.edu")
    assert not re.search(origin["value"], "https://evil.example.com")
    assert not re.search(origin["value"], "https://learn.mit.edu.evil.com")


@pytest.mark.parametrize("ssr_user_agent", MIT_LEARN_SSR_UAS)
def test_browser_traffic_match_exprs_excludes_the_first_party_ssr_client(
    ssr_user_agent,
):
    """The SSR layer aggregates every end user behind four egress addresses, so
    a per-browser bucket would throttle the whole population at once. It is
    kept out on purpose rather than by axios happening to send no Origin.
    """
    user_agent = expr_for_header(browser_exprs(), "User-Agent")
    assert user_agent["op"] == "RegexNotMatch"
    assert re.search(user_agent["value"], ssr_user_agent), (
        "the SSR User-Agent must match the RegexNotMatch value, which is what "
        "excludes it from the rate-limited routes"
    )


@pytest.mark.parametrize("user_agent", [BROWSER_UA, *CRAWLER_UAS, STOCK_AXIOS_UA])
def test_browser_traffic_match_exprs_keeps_browsers_and_crawlers_in(user_agent):
    """A crawler is a single actor sending our Origin, which is exactly what a
    per-client-IP limit is for. Excluding every non-browser would exempt them,
    so the clause names the first-party client instead. Stock axios is in that
    set: the SSR layer names itself, so excusing the library default would
    exempt any integrator that happens to use axios.
    """
    user_agent_expr = expr_for_header(browser_exprs(), "User-Agent")
    assert not re.search(user_agent_expr["value"], user_agent)


def test_browser_traffic_match_exprs_ua_regex_is_anchored():
    """Unanchored, any User-Agent merely containing the token falls out of the
    rate-limited routes, which is a one-header way for a flood to opt out.

    This is the assertion that needs re.search to have any force: under
    re.match it passes whether or not the value is anchored.
    """
    assert FIRST_PARTY_SERVICE_CLIENT_UA_REGEX.startswith("^")
    user_agent = expr_for_header(browser_exprs(), "User-Agent")
    for ssr_ua in MIT_LEARN_SSR_UAS:
        assert not re.search(user_agent["value"], f"Mozilla/5.0 (X11) {ssr_ua}")
    assert not re.search(user_agent["value"], "mit-learn-ssr-lookalike/1.0")


def test_browser_traffic_match_exprs_requires_an_explicit_ua_regex():
    """Not defaulted, so a second host cannot inherit mit-learn's first-party
    client and silently exempt every stock-axios caller of its own.
    """
    with pytest.raises(TypeError):
        # The missing argument is the point of the test.
        browser_traffic_match_exprs(r"^https://learn\.mit\.edu$")  # ty: ignore[missing-argument]


# ─── CORS origins ──────────────────────────────────────────────────────────────


@pulumi.runtime.test
def test_cors_renders_the_supplied_origins_with_credentials():
    """APISIX matches the request Origin against this comma-separated list and
    echoes back only a member of it, which is what makes allow_credential safe
    here. The previous default was "**", which reflects whatever Origin the
    browser sent -- allow_credential alongside it let any origin a user's
    session cookie reached read authenticated JSON.
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-origins",
        cors_allow_origins=["https://learn.mit.edu", "https://ocw.mit.edu"],
    )

    def check(spec):
        cors = plugin_named(spec["plugins"], "cors")
        assert cors is not None
        assert (
            cors["config"]["allow_origins"]
            == "https://learn.mit.edu,https://ocw.mit.edu"
        )
        assert cors["config"]["allow_credential"] is True
        # Nothing here may reintroduce a wildcard origin by another route.
        assert "*" not in cors["config"]["allow_origins"]

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_is_omitted_entirely_for_an_empty_origin_list():
    """A service whose only callers are same-origin browsers or server-to-server
    clients gets no cors plugin at all rather than one with an empty allow list:
    no Access-Control-Allow-Origin header means no cross-origin read is
    possible. tika, opik, marimo-data and both JupyterHubs pass [].
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-empty",
        cors_allow_origins=[],
    )

    def check(spec):
        assert plugin_named(spec["plugins"], "cors") is None
        # The rest of the defaults still render -- [] opts out of CORS only.
        assert plugin_named(spec["plugins"], "redirect") is not None
        assert plugin_named(spec["plugins"], "prometheus") is not None

    return plugins.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_cors_origins_reach_the_gateway_api_plugin_config():
    """The v1alpha1 PluginConfig is rendered by a separate comprehension, so
    Gateway API HTTPRoutes need their own assertion rather than inheriting the
    v2 one.
    """
    plugins = shared_plugins(
        "test-shared-plugins-cors-gateway-api",
        cors_allow_origins=["https://learn.mit.edu"],
    )

    def check(spec):
        cors = plugin_named(spec["plugins"], "cors")
        assert cors is not None
        assert cors["config"]["allow_origins"] == "https://learn.mit.edu"
        # v1alpha1 accepts only name and config -- ``enable`` is v2-only.
        assert set(cors) == {"name", "config"}

    return plugins.shared_plugin_pluginconfig_resource.spec.apply(check)


def test_cors_origins_are_required_when_defaults_are_enabled():
    """Omitting the list is rejected rather than defaulted, so a new gateway
    cannot inherit a wildcard by saying nothing. [] is how a caller opts out.
    """
    with pytest.raises(ValidationError, match="cors_allow_origins is required"):
        OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
        )


def test_cors_origins_are_not_required_without_defaults():
    """enable_defaults=False renders no cors plugin either way, so demanding an
    origin list there would be a pointless argument for every caller that has
    opted out of the shared defaults entirely.
    """
    config = OLApisixSharedPluginsConfig(
        application_name="myapp",
        k8s_namespace="myapp-ns",
        enable_defaults=False,
    )

    assert config.cors_allow_origins is None


@pytest.mark.parametrize(
    "origin",
    [
        "**",
        "*",
        "null",
        "https://learn.mit.edu/",
        "https://learn.mit.edu/learn",
        "https://Learn.mit.edu",
        "learn.mit.edu",
        "https://*.mit.edu",
    ],
)
def test_cors_origins_must_be_bare_origins(origin):
    """APISIX matches allow_origins by exact equality with the Origin header, so
    a wildcard brings back reflect-any with credentials and anything with a path
    or upper case never matches and silently blocks that frontend.
    """
    with pytest.raises(ValidationError, match="must be bare origins"):
        OLApisixSharedPluginsConfig(
            application_name="myapp",
            k8s_namespace="myapp-ns",
            cors_allow_origins=["https://ocw.mit.edu", origin],
        )


def test_cors_origins_accept_a_port_and_plain_http():
    config = OLApisixSharedPluginsConfig(
        application_name="myapp",
        k8s_namespace="myapp-ns",
        cors_allow_origins=["http://localhost:8063", "https://api.ci.learn.mit.edu"],
    )

    assert config.cors_allow_origins == [
        "http://localhost:8063",
        "https://api.ci.learn.mit.edu",
    ]


# ─── Shared MIT Learn session and OIDC route groups ───────────────────────────


def test_learn_session_is_the_same_from_any_sibling_host():
    """mit-learn derives the session from api.<env>, ol-analytics-api from
    analytics.<env>; both have to land on the same cookie or the analytics host
    stops recognizing a mit-learn login.
    """
    from_api = LearnSession.for_host("qa", "api.rc.learn.mit.edu")
    from_analytics = LearnSession.for_host("qa", "analytics.rc.learn.mit.edu")

    assert from_api == from_analytics
    assert from_api.cookie_domain == ".rc.learn.mit.edu"
    assert from_api.cookie_name == mit_learn_session_cookie_name("qa")
    assert from_api.logout_landing_uri == "https://api.rc.learn.mit.edu/logout/"


def test_learn_session_needs_a_parent_domain():
    """A bare host has no parent domain to scope a shared cookie to."""
    with pytest.raises(ValueError, match="no parent domain"):
        LearnSession.for_host("ci", "localhost")


@pytest.mark.parametrize(
    ("path_prefix", "logout_path", "post_logout_uri"),
    [
        ("", "/logout/oidc", "https://api.learn.mit.edu/logout/"),
        ("learn", "/learn/logout/oidc", "https://api.learn.mit.edu/learn/logout/"),
    ],
)
def test_route_group_logout_settings_follow_its_prefix(
    path_prefix, logout_path, post_logout_uri
):
    """logout_path is matched against the un-rewritten URI, so it carries the prefix."""
    group = OLApisixOIDCRouteGroup(hosts=["api.learn.mit.edu"], path_prefix=path_prefix)

    assert group.logout_path == logout_path
    assert group.post_logout_uri == post_logout_uri


def test_route_group_prefix_takes_no_slashes():
    """The group adds the slashes; a slashed prefix would render "//learn"."""
    with pytest.raises(ValidationError):
        OLApisixOIDCRouteGroup(hosts=["api.learn.mit.edu"], path_prefix="/learn")


def _learn_group(**overrides) -> OLApisixOIDCRouteGroup:
    return OLApisixOIDCRouteGroup(
        hosts=["api.learn.mit.edu"],
        login_paths=["/login", "/login/*"],
        **overrides,
    )


def _learn_oidc(name: str, group: OLApisixOIDCRouteGroup) -> OLApisixOIDCResources:
    return OLApisixOIDCResources(
        name,
        oidc_config=learn_session_oidc_config(
            LearnSession.for_host("production", "api.learn.mit.edu"),
            group,
            application_name=name,
            k8s_namespace="mitlearn",
            k8s_labels={},
            credentials=OLApisixOIDCSecretCredentials(secret_name=LOCAL_SECRET_NAME),
        ),
    )


def test_prefixed_logout_redirect_feeds_its_own_plugin():
    """The logout-redirect route has to send the browser to the logout path of
    the plugin its own passauth route carries.  Pointing a prefixed group at the
    unprefixed "/logout/oidc" hands the logout to another resource's plugin and
    leaves this one's logout settings dead.
    """
    group = _learn_group(path_prefix="learn", logout_entry_paths=["/logout/"])
    oidc = _learn_oidc("learn-prefixed", group)

    passauth, logout_redirect, reqauth = group.route_configs(
        oidc,
        backend_service_name="mitlearn",
        backend_service_port="http",
        rewrite_plugins=[{"name": "proxy-rewrite", "config": {}}],
    )

    [redirect] = [
        p
        for p in logout_redirect.plugins
        if isinstance(p, OLApisixPluginConfig) and p.name == "redirect"
    ]
    assert redirect.config == {"uri": oidc.base_oidc_config["logout_path"]}
    assert redirect.config == {"uri": "/learn/logout/oidc"}
    assert logout_redirect.paths == ["/learn/logout/", "/learn/logout/oidc/*"]
    assert passauth.paths == ["/learn/*"]
    assert reqauth.paths == ["/learn/login", "/learn/login/*"]
    # A 302 never reaches the upstream, so it gets no rewrite.
    assert not any(
        isinstance(p, dict) and p["name"] == "proxy-rewrite"
        for p in logout_redirect.plugins
    )
    assert [r.route_name for r in (passauth, logout_redirect, reqauth)] == [
        "passauth",
        "logout-redirect",
        "reqauth",
    ]


def test_learn_session_groups_differ_only_in_where_they_log_out():
    """Every resource sharing the Learn session has to agree on everything that
    decides whether it accepts another's cookie.
    """
    unprefixed = _learn_oidc("learn-unprefixed", _learn_group()).base_oidc_config
    prefixed = _learn_oidc(
        "learn-prefixed-2", _learn_group(path_prefix="learn")
    ).base_oidc_config

    logout_keys = {"logout_path", "post_logout_redirect_uri"}
    assert {k: v for k, v in unprefixed.items() if k not in logout_keys} == {
        k: v for k, v in prefixed.items() if k not in logout_keys
    }
    assert unprefixed["session"]["cookie_name"] == "mitlearn_apisix_session"
    assert unprefixed["session"]["cookie_domain"] == ".learn.mit.edu"


def test_learn_session_writers_all_refresh_with_the_forwarded_token_leeway():
    """lua-resty-openidc subtracts the leeway when it stores a refreshed token,
    so one participant without it hands /ai/* a token with no headroom.
    """
    config = _learn_oidc("learn-leeway", _learn_group()).base_oidc_config

    assert (
        config["access_token_expires_leeway"]
        == FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS
    )


def test_learn_session_participants_choose_their_own_token_headers():
    """The shared session stores every token either way; whether one reaches a
    participant's upstream is that participant's choice alone.
    """
    session = LearnSession.for_host("production", "api.learn.mit.edu")
    common: dict[str, Any] = {
        "k8s_namespace": "mitlearn",
        "k8s_labels": {},
        "credentials": OLApisixOIDCSecretCredentials(secret_name=LOCAL_SECRET_NAME),
    }

    plain = learn_session_oidc_config(
        session, _learn_group(), application_name="plain", **common
    )
    with_tokens = learn_session_oidc_config(
        session,
        _learn_group(),
        application_name="with-tokens",
        set_access_token_header=True,
        set_id_token_header=True,
        **common,
    )

    assert (plain.oidc_set_access_token_header, plain.oidc_set_id_token_header) == (
        False,
        False,
    )
    assert (
        with_tokens.oidc_set_access_token_header,
        with_tokens.oidc_set_id_token_header,
    ) == (True, True)
    assert plain.oidc_session_contents == with_tokens.oidc_session_contents


def test_learn_session_rejects_another_clients_vault_path():
    """The session is encrypted with the shared client's session secret, so a
    resource reading another client's credentials cannot decrypt it.
    """
    with pytest.raises(ValueError, match="sso/mitlearn"):
        learn_session_oidc_config(
            LearnSession.for_host("production", "api.learn.mit.edu"),
            _learn_group(),
            application_name="wrong-client",
            k8s_namespace="mitlearn",
            k8s_labels={},
            credentials=OLApisixOIDCVaultCredentials(
                path="sso/ol-analytics-api", vaultauth="vaultauth"
            ),
        )


@pulumi.runtime.test
def test_external_upstream_spec_omits_unset_port_and_pass_host():
    """Existing external upstreams keep the controller defaults."""
    upstream = OLApisixExternalUpstream(
        "test-external-default",
        OLApisixExternalUpstreamConfig(
            application_name="ext",
            k8s_namespace="ns",
            external_hostname="example.org",
        ),
    )

    def check(spec):
        assert spec == {
            "scheme": "https",
            "externalNodes": [{"type": "Domain", "name": "example.org"}],
        }

    return upstream.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)


@pulumi.runtime.test
def test_external_upstream_spec_carries_port_and_pass_host():
    upstream = OLApisixExternalUpstream(
        "test-external-service",
        OLApisixExternalUpstreamConfig(
            application_name="ext-svc",
            k8s_namespace="ns",
            external_hostname="lms.other-ns.svc.cluster.local",
            scheme="http",
            port=8000,
            pass_host="pass",
        ),
    )

    def check(spec):
        assert spec == {
            "scheme": "http",
            "passHost": "pass",
            "externalNodes": [
                {
                    "type": "Domain",
                    "name": "lms.other-ns.svc.cluster.local",
                    "port": 8000,
                }
            ],
        }

    return upstream.shared_plugin_apisix_pluginconfig_resource.spec.apply(check)
