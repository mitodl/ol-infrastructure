"""The environment the MIT Learn Next.js frontend gets wherever it runs.

The deployed program (``__main__.py``) and the local-dev program
(``local-dev/apps/mit-learn-nextjs/pulumi``) both build the frontend's env from
``environment_variables``; each keeps its own Deployment, since the deployed one
is a raw Deployment behind Traefik rather than ``OLApplicationK8s`` (decided
2026-09-28, docs/plans/local-dev-deployed-parity.md "Decisions"). What differs
between environments arrives as ``MitLearnNextjsBindings``.

Nothing in this module may read Pulumi config, a stack reference, a cloud API,
or ``os.environ``, so that importing it needs no provider.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ol_infrastructure.applications.learn_ai import definition as learn_ai
from ol_infrastructure.applications.mitxonline import definition as mitxonline

# Values that hold wherever the frontend runs, a developer's cluster included. A
# value belongs here only if local-dev wants it too; anything true of the
# deployed stacks alone (analytics tags, Sentry, PostHog, OpenTelemetry) is set
# by the deployed program.
LOCAL_AND_DEPLOYED_ENV = {
    "NEXT_PUBLIC_MITOL_AXIOS_WITH_CREDENTIALS": "true",
    "NEXT_PUBLIC_MITOL_SUPPORT_EMAIL": "mitlearn-support@mit.edu",
    # MITx Online's CSRF_COOKIE_NAME, the same in every environment.
    "NEXT_PUBLIC_MITX_ONLINE_CSRF_COOKIE_NAME": "csrf_mitxonline",
    "NEXT_PUBLIC_SITE_NAME": "MIT Learn",
}

# The learn-ai agents the frontend calls, by the variable naming each. learn-ai
# serves them on MIT Learn's API host under its path prefix, where they see the
# logged-in Learn user (learn_ai.definition's prefixed routes).
LEARN_AI_AGENTS = {
    "NEXT_PUBLIC_LEARN_AI_RECOMMENDATION_ENDPOINT": "recommendation_agent",
    "NEXT_PUBLIC_LEARN_AI_SEARCH_SUMMARY_ENDPOINT": "search_summary_agent",
    "NEXT_PUBLIC_LEARN_AI_SUPPORT_ENDPOINT": "support_agent",
    "NEXT_PUBLIC_LEARN_AI_SYLLABUS_ENDPOINT": "syllabus_agent",
}


class MitLearnNextjsBindings(BaseModel):
    """Everything about the frontend's environment that differs between clusters."""

    model_config = ConfigDict(extra="forbid")

    origin: str
    """The frontend's own URL, e.g. ``https://learn.mit.edu``."""
    api_base_url: str
    """MIT Learn's API, e.g. ``https://api.learn.mit.edu``. MITx Online and
    learn-ai are served on the same host under their path prefixes."""
    mitxonline_legacy_base_url: str
    """MITx Online's own host, for links to pages Learn does not serve."""
    analytics_api_base_url: str | None = None
    """ol-analytics-api's Learn-scoped host. Unset, the org analytics dashboard
    reports itself unavailable."""
    csrf_cookie_name: str
    """mit-learn's CSRF_COOKIE_NAME in that environment."""
    learn_ai_csrf_cookie_name: str
    """learn-ai's CSRF_COOKIE_NAME in that environment."""
    environment_variables: dict[str, Any] = Field(default_factory=dict)
    """This environment's other values, applied over the ones built here."""


def environment_variables(bindings: MitLearnNextjsBindings) -> dict[str, Any]:
    """Return the frontend's environment for these bindings.

    :param bindings: The environment being rendered for.
    :returns: ``LOCAL_AND_DEPLOYED_ENV`` and the URLs derived from the bindings,
        under ``bindings.environment_variables``.
    :rtype: dict[str, Any]
    """
    api = bindings.api_base_url
    return {
        **LOCAL_AND_DEPLOYED_ENV,
        "NEXT_PUBLIC_ORIGIN": bindings.origin,
        "NEXT_PUBLIC_MITOL_API_BASE_URL": api,
        "NEXT_PUBLIC_MITX_ONLINE_BASE_URL": f"{api}/{mitxonline.API_PATH_PREFIX}",
        "NEXT_PUBLIC_MITX_ONLINE_LEGACY_BASE_URL": bindings.mitxonline_legacy_base_url,
        # Set empty rather than left out, as deployed stacks without the API
        # have always set it.
        "NEXT_PUBLIC_ANALYTICS_API_BASE_URL": bindings.analytics_api_base_url or "",
        "NEXT_PUBLIC_CSRF_COOKIE_NAME": bindings.csrf_cookie_name,
        "NEXT_PUBLIC_LEARN_AI_CSRF_COOKIE_NAME": bindings.learn_ai_csrf_cookie_name,
        **{
            name: f"{api}/{learn_ai.API_PATH_PREFIX}/http/{agent}/"
            for name, agent in LEARN_AI_AGENTS.items()
        },
        **bindings.environment_variables,
    }
