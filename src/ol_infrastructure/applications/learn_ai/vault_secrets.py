"""learn-ai's Vault-backed environment variables.

The deployed program takes the database and Opik secrets' VSO templates from
this description, writes the keys of ``secret-learn-ai/secrets`` to Vault itself
from the sops file and refuses one this description lacks; the local-dev
program builds its Secret's keys from ``secret_env_names``. That static secret
still syncs every key of its Vault path (``includes=["*"]``) rather than a
template per variable, so for it the description is checked, not rendered.
"""

from collections.abc import Iterable

from pulumi import Output

from bridge.lib.constants import LEARN_AI_OIDC_VAULT_PATH
from ol_infrastructure.lib.opik import (
    OPIK_KEYCLOAK_SECRET_TEMPLATES,
    OPIK_SDK_VAULT_MOUNT,
    opik_sdk_vault_path,
)
from ol_infrastructure.lib.secret_env import (
    Template,
    VaultSecret,
    env_names,
    secret_named,
)


def vault_secrets(
    *,
    database_mount: str | Output[str],
    database_host: str,
    database_name: str,
) -> list[VaultSecret]:
    """Describe every Vault path the app reads and the variables it supplies.

    :param database_mount: The Vault database engine's mount.
    :param database_host: ``host:port`` of the app's database.
    :param database_name: The app's database.
    """
    return [
        VaultSecret(
            name="learn-ai-db-creds",
            kind="dynamic",
            mount=database_mount,
            path="creds/app",
            env={
                "DATABASE_URL": Template(
                    'postgres://{{ get .Secrets "username"}}'
                    ':{{ get .Secrets "password" }}'
                    f"@{database_host}/{database_name}"
                ),
            },
        ),
        # The union of every stack's secrets.<env>.yaml plus the PostHog keys and
        # Sentry DSN the program adds; a stack may write a subset. Each key is the
        # variable's own name, because the program writes the file's keys as is.
        VaultSecret(
            name="learn-ai-secrets",
            kind="static",
            mount="secret-learn-ai",
            mount_type="kv-v2",
            path="secrets",
            env={
                "AI_ZENDESK_OAUTH_CLIENT_ID": ("AI_ZENDESK_OAUTH_CLIENT_ID",),
                "AI_ZENDESK_OAUTH_CLIENT_SECRET": ("AI_ZENDESK_OAUTH_CLIENT_SECRET",),
                "GEMINI_API_KEY": ("GEMINI_API_KEY",),
                "LANGSMITH_API_KEY": ("LANGSMITH_API_KEY",),
                "LEARN_ACCESS_TOKEN": ("LEARN_ACCESS_TOKEN",),
                "MAILGUN_KEY": ("MAILGUN_KEY",),
                "MAILGUN_RECIPIENT_OVERRIDE": ("MAILGUN_RECIPIENT_OVERRIDE",),
                "MAILGUN_SENDER_DOMAIN": ("MAILGUN_SENDER_DOMAIN",),
                "MAILGUN_URL": ("MAILGUN_URL",),
                "OPENAI_API_KEY": ("OPENAI_API_KEY",),
                "POSTHOG_PERSONAL_API_KEY": ("POSTHOG_PERSONAL_API_KEY",),
                "POSTHOG_PROJECT_API_KEY": ("POSTHOG_PROJECT_API_KEY",),
                "SECRET_KEY": ("SECRET_KEY",),
                "SENTRY_DSN": ("SENTRY_DSN",),
                "STATUS_TOKEN": ("STATUS_TOKEN",),
                "TOGETHERAI_API_KEY": ("TOGETHERAI_API_KEY",),
            },
        ),
        VaultSecret(
            name="learn-ai-opik-keycloak",
            kind="static",
            mount=OPIK_SDK_VAULT_MOUNT,
            mount_type="kv-v1",
            path=opik_sdk_vault_path("learn-ai"),
            env={
                name: Template(text)
                for name, text in OPIK_KEYCLOAK_SECRET_TEMPLATES.items()
            },
        ),
    ]


def memory_exchange_secret() -> VaultSecret:
    """Describe learn-ai's learner-memory exchange client, read where memory is on.

    ol-learn-ai-client (``secret-operations/sso/learn-ai``, which the keycloak
    substructure's olapps.py writes) exchanges a learner's forwarded session
    token for one the memory service accepts (``ol_llm.memory``). It is not in
    ``vault_secrets``, so environments without the memory service and local dev
    don't get it.
    """
    return VaultSecret(
        name="learn-ai-memory-exchange",
        kind="static",
        mount="secret-operations",
        mount_type="kv-v1",
        path=LEARN_AI_OIDC_VAULT_PATH,
        env={
            "OL_LLM_MEMORY_EXCHANGE_CLIENT_ID": Template(
                '{{ get .Secrets "client_id" }}'
            ),
            "OL_LLM_MEMORY_EXCHANGE_CLIENT_SECRET": Template(
                '{{ get .Secrets "client_secret" }}'
            ),
            # The secret's url is the olapps realm's.
            "OL_LLM_MEMORY_TOKEN_URL": Template(
                '{{ get .Secrets "url" }}/protocol/openid-connect/token'
            ),
        },
    )


# Named fields rather than all of .Secrets, so the variable is always the shape
# ol-llm reads whatever else the Vault secret gains.
ANONYMOUS_ID_KEYRING_TEMPLATE = (
    '{"current": {{ get .Secrets "current" | toJson }}, '
    '"keys": {{ get .Secrets "keys" | toJson }}}'
)


def anonymous_id_secret() -> VaultSecret:
    """Describe the platform-wide keyring for anonymous users' LLM trace ids.

    ol-llm's ``anonymous_user_id`` hashes an anonymous user's session identifier
    under its ``current`` key, so every app derives the same id from the same
    identifier, and reads ``OL_LLM_ANONYMOUS_ID_KEYRING`` as
    ``{"current": "1", "keys": {"1": "..."}}``. The secret holds those two fields,
    per environment, in ``secret-global`` from the vault secrets substructure's
    sops file. It is not in ``vault_secrets``, so local dev doesn't get it.
    """
    return VaultSecret(
        name="learn-ai-llm-anonymous-id",
        kind="static",
        mount="secret-global",
        mount_type="kv-v2",
        path="llm_anonymous_id",
        env={"OL_LLM_ANONYMOUS_ID_KEYRING": Template(ANONYMOUS_ID_KEYRING_TEMPLATE)},
    )


def undescribed_static_keys(keys: Iterable[str]) -> list[str]:
    """Return the keys among ``keys`` that ``learn-ai-secrets`` does not describe."""
    static = secret_named(
        vault_secrets(database_mount="", database_host="", database_name=""),
        "learn-ai-secrets",
    )
    return sorted(set(keys) - set(static.env))


def secret_env_names() -> list[str]:
    """Return the variables ``vault_secrets`` writes.

    The arguments only reach mounts and template text, so empty ones yield the
    same names.
    """
    return env_names(
        vault_secrets(database_mount="", database_host="", database_name="")
    )
