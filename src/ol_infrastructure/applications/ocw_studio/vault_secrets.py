"""OCW Studio's Vault-backed environment variables.

The deployed program creates VSO resources from this (k8s_secrets.py); a local
program can build its Secret's keys from ``secret_env_names``.
"""

from pulumi import Output

from ol_infrastructure.lib.secret_env import Template, VaultSecret, env_names

APP_SECRET = "ocw-studio-collected"  # noqa: S105  # pragma: allowlist secret


def vault_secrets(
    *,
    env_suffix: str,
    database_mount: str | Output[str],
    database_host: str,
) -> list[VaultSecret]:
    """Describe every Vault path the app reads and the variables it supplies.

    :param env_suffix: The stack's environment suffix (``ci``, ``qa``,
        ``production``), which names its AWS role.
    :param database_mount: The Vault database engine's mount.
    :param database_host: ``host:port`` of the app's database.
    """
    return [
        # The app does not support IAM roles for service accounts, so it reads
        # dynamic AWS credentials from Vault instead.
        VaultSecret(
            name="aws-ocw-studio",
            kind="dynamic",
            mount="aws-mitx",
            path=f"creds/ocw-studio-app-{env_suffix}",
            env={
                "AWS_ACCESS_KEY_ID": ("access_key",),
                "AWS_SECRET_ACCESS_KEY": ("secret_key",),
            },
        ),
        VaultSecret(
            name="postgres-ocw-studio",
            kind="dynamic",
            mount=database_mount,
            path="creds/app",
            env={
                "DATABASE_URL": Template(
                    'postgres://{{ get .Secrets "username" }}'
                    ':{{ get .Secrets "password" }}'
                    f"@{database_host}/ocw_studio"
                ),
            },
        ),
        VaultSecret(
            name=APP_SECRET,
            kind="static",
            mount="secret-ocw-studio",
            mount_type="kv-v2",
            path="collected",
            env={
                "DRIVE_SERVICE_ACCOUNT_CREDS": ("google", "drive_service_json"),
                "GIT_TOKEN": ("github", "user_token"),
                "GITHUB_APP_PRIVATE_KEY": ("github", "app_private_key"),
                "GITHUB_WEBHOOK_KEY": ("github", "shared_secret"),
                "OPEN_CATALOG_WEBHOOK_KEY": ("open_catalog_webhook_key",),
                "SECRET_KEY": ("django", "secret_key"),
                "SENTRY_DSN": ("sentry_dsn",),
                "SOCIAL_AUTH_SAML_IDP_X509": ("saml", "idp_x509"),
                "SOCIAL_AUTH_SAML_SP_PRIVATE_KEY": ("saml", "sp_private_key"),
                "SOCIAL_AUTH_SAML_SP_PUBLIC_CERT": ("saml", "sp_public_cert"),
                "STATUS_TOKEN": ("django", "status_token"),
                "THREEPLAY_API_KEY": ("threeplay", "api_key"),
                "THREEPLAY_CALLBACK_KEY": ("threeplay", "callback_key"),
                "VIDEO_S3_TRANSCODE_ENDPOINT": ("transcode_endpoint",),
                "WAYBACK_MACHINE_ACCESS_KEY": ("wayback", "access_key"),
                "WAYBACK_MACHINE_SECRET_KEY": ("wayback", "secret_key"),
                "YT_ACCESS_TOKEN": ("youtube", "access_token"),
                "YT_CLIENT_ID": ("youtube", "client_id"),
                "YT_CLIENT_SECRET": ("youtube", "client_secret"),
                "YT_REFRESH_TOKEN": ("youtube", "refresh_token"),
            },
        ),
        VaultSecret(
            name="global-mailgun",
            kind="static",
            mount="secret-global",
            mount_type="kv-v2",
            path="mailgun",
            env={"MAILGUN_KEY": ("api_key",)},
        ),
        VaultSecret(
            name="ocw-studio-concourse-api-bearer-token",
            kind="static",
            mount="secret-concourse",
            mount_type="kv-v2",
            path="ocw/api-bearer-token",
            env={"API_BEARER_TOKEN": ("value",)},
        ),
        VaultSecret(
            name="ocw-studio-concourse-web",
            kind="static",
            mount="secret-concourse",
            mount_type="kv-v2",
            path="web",
            env={"CONCOURSE_PASSWORD": ("admin_password",)},
        ),
        # Keycloak OIDC credentials for python-social-auth.
        VaultSecret(
            name="ocw-studio-keycloak-sso",
            kind="static",
            mount="secret-operations",
            mount_type="kv-v1",
            path="sso/ocw-studio",
            env={
                "SOCIAL_AUTH_KEYCLOAK_KEY": ("client_id",),
                "SOCIAL_AUTH_KEYCLOAK_SECRET": ("client_secret",),
                "SOCIAL_AUTH_KEYCLOAK_AUTHORIZATION_URL": Template(
                    '{{ printf "%s/protocol/openid-connect/auth"'
                    ' (get .Secrets "url") }}'
                ),
                "SOCIAL_AUTH_KEYCLOAK_ACCESS_TOKEN_URL": Template(
                    '{{ printf "%s/protocol/openid-connect/token"'
                    ' (get .Secrets "url") }}'
                ),
            },
        ),
    ]


def secret_env_names() -> list[str]:
    """Return the variables ``vault_secrets`` writes.

    The arguments only reach paths, mounts and template text, so empty ones
    yield the same names.
    """
    return env_names(vault_secrets(env_suffix="", database_mount="", database_host=""))
