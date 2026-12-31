"""Where local-dev's shared Valkey listens and how an app connects to it.

``local-dev/infra/modules/cache.py`` runs the server from these values and the
app programs build their URLs from them.
"""

VALKEY_NAME = "valkey"
VALKEY_NAMESPACE = "local-infra"
VALKEY_HOST = f"{VALKEY_NAME}.{VALKEY_NAMESPACE}.svc.cluster.local"
# TLS and a password on the default port, as on the deployed ElastiCache
# clusters.
VALKEY_TLS_PORT = 6379
# The same password without TLS, for Open edX only: lehrer's pods don't mount
# local-dev's CA bundle, so they can't verify the certificate.
VALKEY_PLAINTEXT_PORT = 6380
# Written out in the hand-written apps' manifests too.
VALKEY_PASSWORD = "localdev"  # noqa: S105  # pragma: allowlist secret


def valkey_url(db: int) -> str:
    """Return the URL of logical database ``db``, in the deployed stacks' form."""
    return f"rediss://default:{VALKEY_PASSWORD}@{VALKEY_HOST}:{VALKEY_TLS_PORT}/{db}"


def valkey_celery_url(db: int) -> str:
    """Return ``valkey_url`` with the parameter Celery requires on ``rediss://``."""
    return f"{valkey_url(db)}?ssl_cert_reqs=required"
