# ruff: noqa: ERA001
#
# This file is injected into the Superset Helm chart via `configOverrides`, and
# the chart pipes that value through Helm's `tpl` function. Anything that looks
# like a Go template action -- `{`+`{ ... }`+`}`, even inside a comment or a
# string -- is evaluated at render time and fails the whole release. Never write
# doubled curly braces here.
import logging
import os
import re
import threading
import time
from http.client import HTTPException
from ssl import CERT_OPTIONAL
from typing import TYPE_CHECKING

from celery.schedules import crontab
from flask import Flask, g
from flask_appbuilder.security.manager import AUTH_OAUTH
from flask_caching.backends.rediscache import RedisCache
from flask_jwt_extended import JWTManager
from jwt import InvalidTokenError, PyJWKClient, PyJWTError
from sqlalchemy.engine import URL
from superset.security import SupersetSecurityManager
from superset.utils.encrypt import SQLAlchemyUtilsAdapter

if TYPE_CHECKING:
    from flask_appbuilder.security.sqla.models import User

# Kubernetes: secrets are provided via env by Vault Secrets Operator
SECRET_KEY = os.environ.get("SECRET_KEY")
# Backward compatibility: allow either REDIS_PASSWORD or REDIS_TOKEN
REDIS_TOKEN = os.environ.get("REDIS_PASSWORD") or os.environ.get("REDIS_TOKEN", "")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = os.environ.get("REDIS_PORT", "6379")

# Build DB URI from env (populated by Vault dynamic creds via K8s secret)
DB_USER = os.environ.get("DB_USER")
DB_PASS = os.environ.get("DB_PASS")
DB_HOST = os.environ.get("DB_HOST")
DB_PORT = os.environ.get("DB_PORT", "5432")
DB_NAME = os.environ.get("DB_NAME", "superset")
DB_SSLMODE = os.environ.get("DB_SSLMODE", "require")
_db_uri = f"postgresql+psycopg2://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
SQLALCHEMY_DATABASE_URI = f"{_db_uri}?sslmode={DB_SSLMODE}" if DB_SSLMODE else _db_uri
OIDC_URL = os.environ.get("OIDC_URL")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET")
# Keycloak publishes the realm's current signing keys here.
OIDC_JWKS_URI = f"{OIDC_URL}/protocol/openid-connect/certs"
LOGOUT_REDIRECT_URL = f"{OIDC_URL}/protocol/openid-connect/logout"
SLACK_API_TOKEN = os.environ.get("SLACK_API_TOKEN")

SQLALCHEMY_ENCRYPTED_FIELD_TYPE_ADAPTER = SQLAlchemyUtilsAdapter

SUPERSET_WEBSERVER_PROTOCOL = os.environ.get("SUPERSET_WEBSERVER_PROTOCOL", "https")
SUPERSET_WEBSERVER_ADDRESS = os.environ.get("SUPERSET_WEBSERVER_ADDRESS", "0.0.0.0")  # noqa: S104
SUPERSET_WEBSERVER_PORT = os.environ.get("SUPERSET_WEBSERVER_PORT", "8088")
ENABLE_PROXY_FIX = os.environ.get("ENABLE_PROXY_FIX", "True").lower() == "true"
# Celery workers fetch a report's CSV from the web app over HTTP. Superset
# 6.1.0 defaults this to http://0.0.0.0:8080/, where nothing listens in the
# worker pod, so every report failed with "Connection refused". The web
# Service's URL comes from __main__.py, which names the Service.
# Screenshots (PNG/PDF reports, and CSV reports on a chart with no saved
# query_context) also need a browser, which the image does not ship.
WEBDRIVER_BASEURL = os.environ["SUPERSET_INTERNAL_URL"]
# Links in report emails and Slack messages, which would otherwise point at
# the in-cluster Service.
WEBDRIVER_BASEURL_USER_FRIENDLY = os.environ["SUPERSET_PUBLIC_URL"]
# -------------------------------
# White Labeling Configurations #
# --------------------------------
APP_NAME = "MIT OL Business Intelligence"
# Specify the App icon. Useful for white-labeling
APP_ICON = "/static/assets/images/ol-data-platform-logo.svg"

# ----------------------------------------------------
# AUTHENTICATION CONFIG
# ----------------------------------------------------
# The authentication type
# AUTH_OID : Is for OpenID
# AUTH_DB : Is for database (username/password)
# AUTH_LDAP : Is for LDAP
# AUTH_REMOTE_USER : Is for using REMOTE_USER from web server
# AUTH_TYPE = AUTH_OID
AUTH_TYPE = AUTH_OAUTH
OAUTH_PROVIDERS = [
    {
        "name": "keycloak",
        "icon": "fa-key",
        "token_key": "access_token",
        "remote_app": {
            "client_id": OIDC_CLIENT_ID,
            "client_secret": OIDC_CLIENT_SECRET,
            "client_kwargs": {
                "scope": "openid profile email roles",
            },
            "server_metadata_url": f"{OIDC_URL}/.well-known/openid-configuration",
            "api_base_url": f"{OIDC_URL}/protocol/",
        },
    }
]

# ----------------------------------------------------------
# Required config to get Keycloak token for Superset API use
# ----------------------------------------------------------
JWT_ALGORITHM = "RS256"
# No static JWT_PUBLIC_KEY: CustomSsoSecurityManager.create_jwt_manager
# resolves the signing key per token from the realm JWKS, so Keycloak key
# rotation doesn't break API auth.
# The realm keys sign the access tokens of EVERY client in the shared
# ol-data-platform realm, so a signature check alone would accept a token minted
# for any other client (e.g. the public ol-starrocks-cli PKCE client). Bind
# acceptance to tokens whose `aud` includes Superset's own OIDC client and whose
# `iss` is our realm, rejecting cross-client tokens. Requires the Keycloak
# AudienceProtocolMapper on the Superset client (see
# substructure/keycloak/ol_data_platform.py) so legitimate Superset tokens carry
# this client id in `aud`.
JWT_DECODE_AUDIENCE = OIDC_CLIENT_ID
JWT_DECODE_ISSUER = OIDC_URL

# Map Keycloak realm roles to Superset roles.
# ol_platform_admin → built-in Admin (full privileges).
# All other roles map to custom roles loaded from ol_governance_roles.json via
# `flask fab import-roles` during deployment init.
# See src/ol_infrastructure/applications/superset/ol_governance_roles.json
# https://superset.apache.org/docs/installation/configuring-superset#mapping-ldap-or-oauth-groups-to-superset-roles
AUTH_ROLES_MAPPING = {
    "ol_platform_admin": ["Admin"],
    "ol_data_engineer": ["ol_data_engineer"],
    "ol_data_analyst": ["ol_data_analyst"],
    "ol_researcher": ["ol_researcher"],
    "ol_instructor": ["ol_instructor"],
    "ol_business_analyst": ["ol_business_analyst"],
    "ol_commerce_operations": ["ol_commerce_operations"],
    "ol_learner_support": ["ol_learner_support"],
}

# if we should replace ALL the user's roles each login, or only on registration
AUTH_ROLES_SYNC_AT_LOGIN = True

# Will allow user self registration, allowing to create Flask users from Authorized User
AUTH_USER_REGISTRATION = True

# The default user self registration role
AUTH_USER_REGISTRATION_ROLE = "Public"

JWKS_FETCH_TIMEOUT_SECONDS = 5
# A key removed from the realm stops validating within this long of being
# removed, as long as Keycloak answers.
JWKS_MAX_AGE_SECONDS = 300
# The kid is read before the signature is checked, so an unauthenticated caller
# can send any kid. This caps how often that can make us call Keycloak.
JWKS_REFRESH_COOLDOWN_SECONDS = 30


class _RealmSigningKeys:
    """The realm's JWKS signing keys by ``kid``.

    PyJWKClient refetches on every unknown kid and drops its cached set when a
    fetch fails, so it is used here only for fetching. A failed fetch keeps the
    last good set, and fetches are at most one per cooldown.
    """

    def __init__(self, jwks_uri: str) -> None:
        self._client = PyJWKClient(
            jwks_uri, cache_jwk_set=False, timeout=JWKS_FETCH_TIMEOUT_SECONDS
        )
        self._keys: dict[str, object] = {}
        self._attempted_at = float("-inf")
        self._fetched_at = float("-inf")
        self._lock = threading.Lock()

    def _refresh(self) -> None:
        # Never wait on another thread's fetch. Otherwise, while Keycloak is
        # slow, requests with made-up kids queue on the lock and take every
        # request thread. A request with an unknown kid that arrives during a
        # fetch is rejected, including on a new pod before its first fetch
        # finishes.
        if not self._lock.acquire(blocking=False):
            return
        try:
            if time.monotonic() - self._attempted_at < JWKS_REFRESH_COOLDOWN_SECONDS:
                return
            self._attempted_at = time.monotonic()
            try:
                signing_keys = self._client.get_signing_keys()
            # urllib wraps only connection errors; a dropped or short response
            # raises OSError or HTTPException directly.
            except (PyJWTError, ValueError, OSError, HTTPException):
                logging.warning(
                    "Fetching the realm JWKS from %s failed; keeping %d cached keys",
                    self._client.uri,
                    len(self._keys),
                    exc_info=True,
                )
                return
            self._keys = {key.key_id: key.key for key in signing_keys if key.key_id}
            self._fetched_at = self._attempted_at
        finally:
            self._lock.release()

    def signing_key(self, kid: str) -> object:
        if (
            kid not in self._keys
            or time.monotonic() - self._fetched_at >= JWKS_MAX_AGE_SECONDS
        ):
            self._refresh()
        try:
            return self._keys[kid]
        except KeyError:
            msg = f"No realm signing key with kid {kid!r}"
            raise InvalidTokenError(msg) from None


_realm_signing_keys = _RealmSigningKeys(OIDC_JWKS_URI)


def _oidc_signing_key(jwt_header: dict[str, object], _jwt_data: object) -> object:
    """Return the realm public key matching the token's ``kid`` header.

    flask-jwt-extended only handles ``InvalidTokenError`` as a client error, so
    an unknown or missing kid is raised as one rather than surfacing as a 500.
    """
    kid = jwt_header.get("kid")
    if not isinstance(kid, str):
        msg = "JWT header has no kid"
        raise InvalidTokenError(msg)
    return _realm_signing_keys.signing_key(kid)


class CustomSsoSecurityManager(SupersetSecurityManager):
    def create_jwt_manager(self, app: Flask) -> JWTManager:
        """Resolve API JWT signing keys from the realm JWKS by ``kid``."""
        jwt_manager = super().create_jwt_manager(app)
        jwt_manager.decode_key_loader(_oidc_signing_key)
        return jwt_manager

    def oauth_user_info(self, provider, response=None):  # noqa: ARG002
        me = self.appbuilder.sm.oauth_remotes[provider].get("openid-connect/userinfo")
        me.raise_for_status()
        data = me.json()
        logging.debug("User info from Keycloak: %s", data)
        return {
            "username": data.get("preferred_username", ""),
            "first_name": data.get("given_name", ""),
            "last_name": data.get("family_name", ""),
            "email": data.get("email", ""),
            "role_keys": data.get("role_keys", []),
        }

    @staticmethod
    def _expand_role_keys(role_keys: list[str]) -> list[str]:
        """Expand Keycloak role keys through AUTH_ROLES_MAPPING.

        Applied consistently in both OAuth and JWT provisioning paths so that
        a role like ``ol_platform_admin`` is expanded to ``["Admin"]`` regardless
        of which authentication flow the user arrives through.

        Keys not present in AUTH_ROLES_MAPPING are dropped rather than passed
        through, so only the curated realm role vocabulary can ever resolve to a
        Superset role. This prevents a token-supplied key from naming a Superset
        role (e.g. ``Admin``) directly.
        """
        expanded: list[str] = []
        for role_key in role_keys:
            expanded.extend(AUTH_ROLES_MAPPING.get(role_key, []))
        return expanded

    @staticmethod
    def _role_keys_from_jwt(jwt_data: dict[str, object]) -> list[str]:
        """Extract the ``role_keys`` claim as a list of strings.

        Keycloak emits ``role_keys`` as a multivalued String claim, but the
        token is externally supplied, so coerce defensively: keep only string
        items and drop anything else. This honors the ``list[str]`` contract the
        downstream membership checks (``role_key in AUTH_ROLES_MAPPING``) rely on
        and avoids a ``TypeError`` if the claim ever carries an unhashable value.
        """
        role_keys_obj = jwt_data.get("role_keys", [])
        if not isinstance(role_keys_obj, list):
            return []
        return [role_key for role_key in role_keys_obj if isinstance(role_key, str)]

    @staticmethod
    def _has_authorized_role_key(role_keys: list[str]) -> bool:
        """Report whether the token carries an auto-provisioning allow-list claim.

        A JWT may auto-provision a Superset account only if it carries at least
        one role_key present in AUTH_ROLES_MAPPING. Because the role_keys claim
        is populated exclusively from ol-superset-client roles (via the
        UserClientRoleProtocolMapper), this is equivalent to requiring that the
        principal was explicitly granted a Superset role in Keycloak.

        Audience validation (JWT_DECODE_AUDIENCE) already rejects tokens minted
        for other realm clients; this gate additionally stops a
        merely-authenticated realm member — who can obtain an ol-superset-client
        token but holds none of its roles — from self-registering an account
        through the REST API.
        """
        return any(role_key in AUTH_ROLES_MAPPING for role_key in role_keys)

    def _get_roles_from_keycloak_roles(self, role_keys: list[str]) -> list[object]:
        """Map Keycloak role_keys to Superset roles.

        Args:
            role_keys: List of Keycloak role keys from JWT token

        Returns:
            List of Superset role objects
        """
        roles = []

        # Default to Public role if no role_keys provided
        if not role_keys:
            public_role = self.find_role("Public")
            if public_role:
                roles.append(public_role)

        # Expand through AUTH_ROLES_MAPPING so the JWT path is consistent with
        # the OAuth path (which FAB expands via AUTH_ROLES_MAPPING automatically).
        # Use dict.fromkeys to deduplicate while preserving order — Keycloak can
        # emit the same client role twice when it is assigned both directly and
        # via a composite realm role.
        for superset_role_name in dict.fromkeys(self._expand_role_keys(role_keys)):
            superset_role = self.find_role(superset_role_name)
            if superset_role:
                roles.append(superset_role)

        return roles

    def _create_user_from_jwt(self, jwt_data: dict[str, object]) -> "User | None":
        """Create new Superset user from JWT claims (dynamic provisioning).

        This method is called when a valid JWT is received but the user does not
        yet exist in the Superset database. It automatically creates the user
        with roles derived from the JWT's role_keys claim.

        Args:
            jwt_data: Decoded JWT token data

        Returns:
            The newly created user object, or None if creation failed
        """
        username = str(jwt_data.get("preferred_username", ""))
        email = str(jwt_data.get("email", ""))
        first_name = str(jwt_data.get("given_name", ""))
        last_name = str(jwt_data.get("family_name", ""))
        role_keys = self._role_keys_from_jwt(jwt_data)

        if not username:
            logging.error("Cannot create user: JWT missing 'preferred_username' claim")
            return None

        # Auto-provisioning allow-list: only create accounts for principals that
        # were explicitly granted a Superset role in Keycloak (surfaced in
        # role_keys). This blocks a merely-authenticated realm member from
        # self-registering a Superset account via the REST API, even though their
        # token passes audience validation.
        if not self._has_authorized_role_key(role_keys):
            logging.warning(
                "Refusing to auto-provision user '%s' from JWT: no authorized "
                "role_keys present (have %s)",
                username,
                role_keys,
            )
            return None

        try:
            # Get roles from Keycloak role_keys claim.
            # Service accounts carry role_keys in their client-credentials JWT
            # (the ol_platform_admin client role is assigned to the service account
            # in Keycloak, surfaced via UserClientRoleProtocolMapper), so they go
            # through the same path as regular users.
            roles = self._get_roles_from_keycloak_roles(role_keys)

            # An authorized role_key that resolves to no existing Superset role
            # means the governance roles were not imported; refuse rather than
            # create a role-less account.
            if not roles:
                logging.warning(
                    "Refusing to auto-provision user '%s' from JWT: role_keys %s "
                    "map to no existing Superset role",
                    username,
                    role_keys,
                )
                return None

            # Create the user
            logging.info(
                "Creating new user from JWT: username=%s, email=%s, roles=%s",
                username,
                email,
                [getattr(r, "name", str(r)) for r in roles if r],
            )

            user = self.add_user(
                username=username,
                first_name=first_name or username,
                last_name=last_name or "",
                email=email or f"{username}@example.com",
                role=roles,
            )

            if not user:
                return None

            logging.info("Successfully created user '%s'", username)
            return user  # noqa: TRY300

        except Exception:
            logging.exception(
                "Failed to auto-create user '%s' from JWT",
                username,
            )
            return None

    def load_user_jwt(self, _jwt_header, jwt_data):
        """
        Load or create user from JWT token claims.

        This method is called when API access uses JWT tokens. It:
        1. Looks up the user in Superset database by preferred_username
        2. If user doesn't exist, automatically creates them from JWT claims
        3. Maps Keycloak roles to Superset permissions via role_keys claim
        4. Returns the user if active, None otherwise

        Args:
            _jwt_header: JWT header (unused)
            jwt_data: Decoded JWT token data

        Returns:
            The user object if found/created and active, None otherwise
        """
        username = jwt_data.get("preferred_username")

        if not username:
            logging.error("JWT missing 'preferred_username' claim")
            return None

        # Try to find existing user
        user = self.find_user(username=username)

        # If user doesn't exist, create them dynamically from JWT claims
        if user is None:
            logging.info(
                "User '%s' not found in database; attempting to create from JWT",
                username,
            )
            user = self._create_user_from_jwt(jwt_data)
        elif user.is_active:
            # Sync roles on every JWT request, mirroring AUTH_ROLES_SYNC_AT_LOGIN
            # for the OAuth path. This ensures role changes in Keycloak (including
            # granting the service account ol_platform_admin) take effect without
            # requiring the user record to be deleted and recreated.
            role_keys = self._role_keys_from_jwt(jwt_data)
            roles = self._get_roles_from_keycloak_roles(role_keys)
            if roles:
                user.roles = roles
                self.update_user(user)

        # Return user if found/created and active
        if user and user.is_active:
            # Set flask g.user to JWT user, we can't do it on before request
            g.user = user
            return user

        if user and not user.is_active:
            logging.warning("User '%s' found but is inactive", username)

        return None


CUSTOM_SECURITY_MANAGER = CustomSsoSecurityManager
# Allow for managing users and roles via API
FAB_ADD_SECURITY_API = True

# ---------------------------------------------------
# Feature flags
# ---------------------------------------------------
# Feature flags that are set by default go here. Their values can be
# overwritten by those specified under FEATURE_FLAGS in superset_config.py
# For example, DEFAULT_FEATURE_FLAGS = { 'FOO': True, 'BAR': False } here
# and FEATURE_FLAGS = { 'BAR': True, 'BAZ': True } in superset_config.py
# will result in combined feature flags of { 'FOO': True, 'BAR': True, 'BAZ': True }

FEATURE_FLAGS: dict[str, bool] = {
    "KV_STORE": False,
    # When this feature is enabled, nested types in Presto will be
    # expanded into extra columns and/or arrays. This is experimental,
    # and doesn't work with all nested types.
    "PRESTO_EXPAND_DATA": False,
    # Exposes API endpoint to compute thumbnails
    "THUMBNAILS": False,
    "SHARE_QUERIES_VIA_KV_STORE": False,
    "TAGGING_SYSTEM": False,
    "SQLLAB_BACKEND_PERSISTENCE": True,
    "LISTVIEWS_DEFAULT_CARD_VIEW": False,
    # When True, this escapes HTML (rather than rendering it) in Markdown components
    "ESCAPE_MARKDOWN_HTML": False,
    "DASHBOARD_CROSS_FILTERS": True,
    # Feature is under active development and breaking changes are expected
    "DASHBOARD_VIRTUALIZATION": False,
    "GLOBAL_ASYNC_QUERIES": False,
    "EMBEDDED_SUPERSET": False,
    # Enables Alerts and reports new implementation
    "ALERT_REPORTS": True,
    "DASHBOARD_RBAC": False,  # TMM 2023-11-28 - Apparently this feature doesn't properly work and is not actively supported.  # noqa: E501
    "ENABLE_ADVANCED_DATA_TYPES": False,
    # Enabling ALERTS_ATTACH_REPORTS, the system sends email and slack message
    # with screenshot and link
    # Disables ALERTS_ATTACH_REPORTS, the system DOES NOT generate screenshot
    # for report with type 'alert' and sends email and slack message with only link;
    # for report with type 'report' still send with email and slack message with
    # screenshot and link
    "ALERTS_ATTACH_REPORTS": True,
    # Allow users to export full CSV of table viz type.
    # This could cause the server to run out of memory or compute.
    "ALLOW_FULL_CSV_EXPORT": False,
    "ALLOW_ADHOC_SUBQUERY": False,
    "USE_ANALAGOUS_COLORS": False,
    # Apply RLS rules to SQL Lab queries, so a role whose datasets carry row-level
    # filters can be given SQL Lab without seeing past them. SQL Lab replaces each
    # table whose dataset has a filter for the user's roles with a filtered subquery.
    # A table with no dataset gets no filter, so a role with database_access reads
    # those tables unfiltered.
    "RLS_IN_SQLLAB": True,
    # Enable caching per impersonation key (e.g username) in a datasource where user
    # impersonation is enabled
    "CACHE_IMPERSONATION": False,
    # Enable caching per user key for Superset cache (not database cache impersonation)
    "CACHE_QUERY_BY_USER": False,
    # Enable sharing charts with embedding
    "EMBEDDABLE_CHARTS": True,
    "DRILL_TO_DETAIL": True,
    "DRILL_BY": False,
    "DATAPANEL_CLOSED_BY_DEFAULT": False,
    "HORIZONTAL_FILTER_BAR": False,
    # The feature is off by default, and currently only supported in Presto and Postgres,  # noqa: E501
    # and Bigquery.
    # It also needs to be enabled on a per-database basis, by adding the key/value pair
    # `cost_estimate_enabled: true` to the database `extra` attribute.
    "ESTIMATE_QUERY_COST": False,
    # Allow users to enable ssh tunneling when creating a DB.
    # Users must check whether the DB engine supports SSH Tunnels
    # otherwise enabling this flag won't have any effect on the DB.
    "SSH_TUNNELING": False,
    "AVOID_COLORS_COLLISION": True,
    # Set to False to only allow viewing own recent activity
    # or to disallow users from viewing other users profile page
    # Do not show user info or profile in the menu
    "MENU_HIDE_USER_INFO": False,
    # Allows users to add a ``superset://`` DB that can query across databases. This is
    # an experimental feature with potential security and performance risks, so use with
    # caution. If the feature is enabled you can also set a limit for how much data is
    # returned from each database in the ``SUPERSET_META_DB_LIMIT`` configuration value
    # in this file.
    # TMM 2023-11-28 - This seems like a similar cross-database query set data source
    # we've seen cause a lot of annoying bugs and bad UX in a previous BI tool.
    "ENABLE_SUPERSET_META_DB": False,
    # Set to True to replace Selenium with Playwright to execute reports and thumbnails.
    # Unlike Selenium, Playwright reports support deck.gl visualizations
    # Enabling this feature flag requires installing "playwright" pip package
    "PLAYWRIGHT_REPORTS_AND_THUMBNAILS": False,
    # Set to True to enable Jinja templating in queries in SQL Lab and Explore
    "ENABLE_TEMPLATE_PROCESSING": True,
    "ENABLE_EXTENSIONS": True,
}

LOCAL_EXTENSIONS = ["/app/extensions/nl-explorer"]


# def FLASK_APP_MUTATOR(app):
#     """Register the NL Explorer plugin (Blueprint + REST API) with Superset."""
#     try:
#         from nl_explorer.entrypoint import register

#         register(app)
#     except Exception:
#         logging.getLogger(__name__).exception("Failed to register NL Explorer plugin")


# Default configurator will consume the LOG_* settings below


# Custom logger for auditing queries. This can be used to send ran queries to a
# structured immutable store for auditing purposes. The function is called for
# every query ran, in both SQL Lab and charts/dashboards.
QUERY_LOGGER = None

# Maximum number of rows returned for any analytical database query
SQL_MAX_ROW = 500000

# Disable the Superset 6.1.0 streaming CSV export path for chart data.
# That path re-runs the query inside a new app context (no active request
# scope) which fails against Trino, yielding __STREAM_ERROR__:Export failed.
# Setting the threshold above SQL_MAX_ROW means no chart will trigger it;
# all CSV exports use the proven in-memory path instead.
# Revisit once the streaming path is validated against the Trino driver.
CSV_STREAMING_ROW_THRESHOLD = 1_000_000

# SQLALCHEMY Settings
# Values based on number of instances and DB type and connections
# Formula is LEAST({DBInstanceClassMemory/9531392},5000)
SQLALCHEMY_POOL_SIZE = 40  # Base pool size per process
SQLALCHEMY_MAX_OVERFLOW = 20  # Additional connections allowed when pool is full
SQLALCHEMY_POOL_TIMEOUT = 30  # Seconds to wait for a connection from the pool
# Postgresql paramater group sets idle_in_transaction_session_timeout to 24 hours
SQLALCHEMY_POOL_RECYCLE = 43200  # 12 hours
SQLALCHEMY_POOL_PRE_PING = True  # Enable connection validation


SUPERSET_WEBSERVER_TIMEOUT = 300  # 5 minutes timeout for HTTP requests

# Caching Settings
cache_base = {
    "CACHE_TYPE": "RedisCache",
    "CACHE_DEFAULT_TIMEOUT": 86400,
    "CACHE_REDIS_URL": f"rediss://default:{REDIS_TOKEN}@{REDIS_HOST}:6379/0",
}
FILTER_STATE_CACHE_CONFIG = {"CACHE_KEY_PREFIX": "superset_filter_cache", **cache_base}
EXPLORE_FORM_DATA_CACHE_CONFIG = {
    "CACHE_KEY_PREFIX": "superset_form_cache",
    **cache_base,
}
CACHE_CONFIG = {"CACHE_KEY_PREFIX": "superset_metadata_cache", **cache_base}
DATA_CACHE_CONFIG = {"CACHE_KEY_PREFIX": "superset_chart_cache", **cache_base}

# Set this API key to enable Mapbox visualizations
MAPBOX_API_KEY = os.environ.get("MAPBOX_API_KEY", "")

# Adding http headers to allow iframe embedding
ENABLE_CORS = True
HTTP_HEADERS = {"X-Frame-Options": "ALLOWALL"}


LOG_RETENTION_DAYS = 180
# Rows deleted per hourly run. Production logged about 6,800 rows a day in the 180
# days to 2026-12-11, so this keeps up and clears a backlog in batches the
# database absorbs. logs has no index on dttm, so each run scans the table for
# rows past retention, which is why it runs hourly and not every minute.
LOG_PRUNE_MAX_ROWS_PER_RUN = 50_000


class CeleryConfig:  # pylint: disable=too-few-public-methods
    # Build redis URLs from env (REDIS_HOST/PORT provided by chart, REDIS_TOKEN from
    # env)
    broker_url = f"rediss://default:{REDIS_TOKEN}@{REDIS_HOST}:{REDIS_PORT}/1?ssl_cert_reqs=optional"
    imports = ("superset.sql_lab", "superset.tasks.scheduler")
    result_backend = f"rediss://default:{REDIS_TOKEN}@{REDIS_HOST}:{REDIS_PORT}/2?ssl_cert_reqs=optional"
    worker_prefetch_multiplier = 1
    task_acks_late = True
    task_track_started = True
    task_send_sent_event = True
    task_annotations = {  # noqa: RUF012
        "sql_lab.get_sql_results": {
            "rate_limit": "100/s",
        },
    }
    beat_scheduler = "redbeat.RedBeatScheduler"
    beat_schedule = {  # noqa: RUF012
        "reports.scheduler": {
            "task": "reports.scheduler",
            "schedule": crontab(minute="*", hour="*"),
            "options": {"expires": 3600},
        },
        "reports.prune_log": {
            "task": "reports.prune_log",
            "schedule": crontab(minute=0, hour=0),
        },
        # The logs table keeps filter values, including learner emails typed into
        # lookups. ol-data-platform loads it into the warehouse append-only, with
        # that text cut out, so Superset itself needs only recent rows.
        "prune_logs": {
            "task": "prune_logs",
            "schedule": crontab(minute=30, hour="*"),
            "kwargs": {
                "retention_period_days": LOG_RETENTION_DAYS,
                "max_rows_per_run": LOG_PRUNE_MAX_ROWS_PER_RUN,
            },
        },
    }


CELERY_CONFIG = CeleryConfig  # pylint: disable=invalid-name
RESULTS_BACKEND = RedisCache(
    db=2,
    host=REDIS_HOST,
    key_prefix="superset_results",
    password=REDIS_TOKEN,
    port=int(REDIS_PORT),
    ssl=True,
    ssl_cert_reqs=CERT_OPTIONAL,
    username="default",
)

#########################
# Notification Settings #
########################
# smtp server configuration
EMAIL_NOTIFICATIONS = True  # all the emails are sent using dryrun
SMTP_HOST = "email.us-east-1.amazonaws.com"
SMTP_STARTTLS = True
SMTP_SSL = False
SMTP_PORT = 587
SMTP_MAIL_FROM = "ol-data@mit.edu"
# If True creates a default SSL context with ssl.Purpose.CLIENT_AUTH using the
# default system root CA certificates.
SMTP_SSL_SERVER_AUTH = False
ENABLE_CHUNK_ENCODING = False

# ---------------------------------------------------
# NL Explorer Plugin Configuration
# ---------------------------------------------------
# Keys must match what nl_explorer.llm_service and nl_explorer.api read:
#   llm_service: cfg.get("model"), cfg.get("api_key"), cfg.get("api_base"),
#                cfg.get("max_tokens"), cfg.get("streaming")
#   api.py:      cfg.get("max_datasets_in_context")
# AWS credentials come from IRSA; region from AWS_DEFAULT_REGION env var.
# NL_EXPLORER_CONFIG = {
#     "model": os.environ.get(
#         "NL_EXPLORER_MODEL",
#         "bedrock/us.anthropic.claude-3-5-sonnet-20241022-v2:0",
#     ),
#     "max_tokens": 4096,
#     "streaming": True,
#     "max_datasets_in_context": 20,
# }


# def COMMON_BOOTSTRAP_OVERRIDES_FUNC(
#     _bootstrap_data: dict[str, object],
# ) -> dict[str, object]:
#     """Inject NL Explorer org-level config into every page's bootstrapData.

#     This data is forwarded from the parent Superset frame to the NL Explorer
#     iframe via postMessage and then included in every LLM API call, allowing
#     server-controlled instructions to be appended to the system prompt without
#     embedding them in the frontend bundle.
#     """
#     _default_suffix = (
#         "You are deployed at MIT Open Learning. "
#         "Datasets follow MIT OpenLearning naming conventions. "
#         "Prefer clear, concise answers suitable for a higher-education"
#         " analytics audience."
#     )
#     return {
#         "nl_explorer": {
#             "system_prompt_suffix": os.environ.get(
#                 "NL_EXPLORER_SYSTEM_PROMPT_SUFFIX", _default_suffix
#             ),
#         }
#     }


# ---------------------------------------------------
# Dynamic Credential Interpolation (Vault / K8s)
# ---------------------------------------------------
# Analytical databases can store ${ENV_VAR_NAME} placeholders in their
# SQLAlchemy URI (username, password, host, or database fields) instead of
# hard-coded credentials.  At connection time, DB_CONNECTION_MUTATOR resolves
# those placeholders from the process environment, where Vault Secrets Operator
# injects short-lived dynamic credentials as Kubernetes secret environment
# variables.
#
# Example SQLAlchemy URI entered in the Superset UI:
#   postgresql+psycopg2://${STARROCKS_DB_USER}:${STARROCKS_DB_PASS}@host:5432/db
#
# The corresponding env vars must be present in the container (provided via a
# VaultStaticSecret / VaultDynamicSecret K8s resource mounted as envFrom).

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _interpolate_env_vars(value: str | None) -> str | None:
    """Replace every ${VAR_NAME} token with os.environ[VAR_NAME].

    Tokens whose corresponding environment variable is absent are left
    unchanged and a warning is emitted so operators can diagnose
    misconfigured secret mounts quickly.
    """
    if value is None or not _ENV_VAR_PATTERN.search(value):
        return value

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        env_value = os.environ.get(var_name)
        if env_value is None:
            logging.warning(
                "DB_CONNECTION_MUTATOR: environment variable '%s' not found; "
                "leaving placeholder unreplaced in URI",
                var_name,
            )
            return match.group(0)
        return env_value

    return _ENV_VAR_PATTERN.sub(_replace, value)


# ---------------------------------------------------
# MCP Server Configuration
# ---------------------------------------------------
# The MCP server runs as a separate Kubernetes Deployment (superset-mcp)
# alongside the main Superset web pods.  It exposes the Superset MCP API at
# /mcp, routed through the existing Gateway listener at https://{domain}/mcp.
#
# Authentication re-uses the Keycloak RS256 JWT tokens already issued for
# Superset UI access.  The MCP server validates incoming Bearer tokens against
# the Keycloak JWKS endpoint and resolves the Superset user by
# preferred_username, which mirrors the existing
# CustomSsoSecurityManager.load_user_jwt path.
#
# Multi-pod session state is backed by Redis DB 3 (distinct from the Superset
# metadata cache on DB 0, Celery broker on DB 1, and Celery results on DB 2)
# so that all MCP replicas share session context.
#
# Requires: fastmcp package in the Superset image (pip install fastmcp).

# The bind address and port are not configurable from here: `superset mcp run`
# takes them as CLI flags, and the chart's supersetMcp.command already passes
# --host 0.0.0.0 with the port from supersetMcp.service.port.
#
# Public-facing base URL for MCP-generated links (e.g. chart preview URLs).
# Injected at runtime via SUPERSET_MCP_PUBLIC_URL env var set in Pulumi.
MCP_SERVICE_URL = os.environ.get("SUPERSET_MCP_PUBLIC_URL")

# JWT authentication via Keycloak RS256 JWKS endpoint.
# OIDC_URL is the Keycloak realm base URL injected from the oidc k8s secret
# (e.g. https://keycloak.example.com/realms/master).
MCP_AUTH_ENABLED = True
MCP_JWT_ALGORITHM = "RS256"
MCP_JWKS_URI = OIDC_JWKS_URI if OIDC_URL else None
# Keycloak sets the 'iss' claim to the realm URL.
MCP_JWT_ISSUER = OIDC_URL


def _mcp_user_resolver(app: object, access_token: object) -> str:  # noqa: ARG001
    """Resolve a Superset username from a validated Keycloak JWT.

    Tries ``preferred_username`` first (the canonical Keycloak claim), then
    falls back to ``username``, ``email``, and the ``sub`` subject claim in
    that order.  The primary ``preferred_username`` path aligns with
    ``CustomSsoSecurityManager.load_user_jwt``; the additional fallbacks handle
    machine/service-account tokens that may omit ``preferred_username``.
    """
    payload: dict[str, object] = getattr(access_token, "payload", {})
    return (
        str(payload.get("preferred_username") or "")
        or str(payload.get("username") or "")
        or str(payload.get("email") or "")
        or str(getattr(access_token, "subject", "") or "")
        or ""
    )


MCP_USER_RESOLVER = _mcp_user_resolver

# Redis-backed session store so all MCP replicas share session state.
# Uses Redis DB 3 — distinct from metadata cache (DB 0), Celery broker (DB 1),
# and Celery results backend (DB 2).
MCP_STORE_CONFIG = {
    "enabled": True,
    "CACHE_REDIS_URL": f"rediss://default:{REDIS_TOKEN}@{REDIS_HOST}:{REDIS_PORT}/3",
    "event_store_max_events": 100,
    "event_store_ttl": 3600,
}

# Response caching for read-heavy tool calls (dashboard/dataset listings).
# Mutating and non-deterministic tools are always excluded.
MCP_CACHE_CONFIG = {
    "enabled": True,
    "CACHE_KEY_PREFIX": "superset_mcp_cache",
    "list_tools_ttl": 300,
    "list_resources_ttl": 300,
    "list_prompts_ttl": 300,
    "read_resource_ttl": 3600,
    "get_prompt_ttl": 3600,
    "call_tool_ttl": 3600,
    # No per-item size cap: upstream documents max_item_size but
    # _build_caching_settings() never forwards it to FastMCP's
    # ResponseCachingMiddleware, so setting it would be inert.
    "excluded_tools": [
        "execute_sql",
        "generate_dashboard",
        "generate_chart",
        "update_chart",
    ],
}


def DB_CONNECTION_MUTATOR(  # noqa: N802
    uri: URL,
    params: dict[str, object],
    username: str,  # noqa: ARG001
    security_manager: object,  # noqa: ARG001
    source: object,  # noqa: ARG001
) -> tuple[URL, dict[str, object]]:
    """Interpolate ${ENV_VAR_NAME} placeholders in analytical DB connection URIs.

    Called by Superset immediately before each SQLAlchemy engine is created for
    an analytical (non-metadata) database.  Replaces placeholder tokens in the
    URI components with values sourced from the process environment so that
    Vault dynamic credentials (rotated by Vault Secrets Operator) are always
    current without requiring the connection string to be updated in the UI.

    Only URIs that contain at least one ${...} token incur any overhead; all
    other connections pass through unchanged.
    """
    raw_username = uri.username
    raw_password = str(uri.password) if uri.password else None
    raw_host = uri.host
    raw_database = uri.database

    components = [raw_username, raw_password, raw_host, raw_database]
    if not any(_ENV_VAR_PATTERN.search(c) for c in components if c is not None):
        return uri, params

    new_username = _interpolate_env_vars(raw_username)
    new_password = _interpolate_env_vars(raw_password)
    new_host = _interpolate_env_vars(raw_host)
    new_database = _interpolate_env_vars(raw_database)

    uri = uri.set(
        username=new_username,
        password=new_password,
        host=new_host,
        database=new_database,
    )
    return uri, params


# ---------------------------------------------------
# STARROCKS DIALECT / SQLALCHEMY 1.4 COMPATIBILITY
# ---------------------------------------------------
# Reflecting any StarRocks table with a PARTITION BY clause raises
# `TypeError: unhashable type: 'ReflectedPartitionInfo'`, which surfaces as an
# HTTP 500 on every endpoint that has to reflect a new dataset (dataset create,
# /get_or_create/). In production this blocked three Iceberg-partitioned
# datasets from ever being created -- organization_administration_report,
# tfact_problem_events, tfact_studentmodule_problems -- failing the nightly
# Dagster sync run for 11 runs straight.
#
# The collision is between two upstreams, neither of which is wrong alone:
#
#   * SQLAlchemy 1.4's @reflection.cache builds its cache key from *every*
#     kwarg it is handed -- `tuple((k, v) for k, v in kw.items() if k !=
#     "info_cache")` -- and Inspector.reflect_table merges the dialect's
#     get_table_options() result into table.dialect_kwargs before splatting
#     them into get_columns(). (SQLAlchemy 2.0 filters that key by type, so
#     this only bites on 1.x, which is what Superset 6 pins.)
#   * The starrocks dialect returns its reflected table options as plain
#     non-frozen dataclasses, so `__hash__` is None and the key can't be
#     hashed.
#
# Give those dataclasses a hash derived from __str__ -- the dialect's own
# canonical DDL rendering of the fields, so objects that compare equal always
# hash equal. Discovered by iteration rather than by name so a dialect upgrade
# that adds another reflected option is covered too.
#
# Remove once the dialect ships hashable reflection objects (or Superset moves
# to SQLAlchemy 2.0).
try:
    import dataclasses

    from starrocks.engine import interfaces as _starrocks_interfaces
except ImportError:  # dialect absent or restructured -- nothing to patch
    logging.getLogger(__name__).debug(
        "starrocks.engine.interfaces not importable; skipping reflection shim"
    )
else:
    for _name in dir(_starrocks_interfaces):
        _candidate = getattr(_starrocks_interfaces, _name)
        if (
            isinstance(_candidate, type)
            and dataclasses.is_dataclass(_candidate)
            and _candidate.__hash__ is None
        ):
            _candidate.__hash__ = lambda self: hash(str(self))
