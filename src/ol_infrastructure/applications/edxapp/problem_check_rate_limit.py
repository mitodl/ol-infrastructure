"""APISIX route match and plugin for the LMS problem_check rate limit.

Kept apart from k8s_resources.py, which builds a boto client at import through
k8s_configmaps, so the APISIX integration tests can import these without AWS
credentials or a region.
"""

from typing import Any

from pulumi import Output

from ol_infrastructure.components.services.apisix import OLApisixPluginConfig

# The Check button on a capa problem POSTs here:
# /courses/<course key>/xblock/<usage key>/handler/xmodule_handler/problem_check
PROBLEM_CHECK_PATH_REGEX = (
    r"^/courses/[^/]+/xblock/[^/]+/handler/xmodule_handler/problem_check/?$"
)
# Databases 0 and 1 on the edxapp Redis are the Django cache and the Celery broker
# (secrets_builder.py and config_builder.py).
PROBLEM_CHECK_RATE_LIMIT_REDIS_DATABASE = 2


def problem_check_route_exprs(session_cookie_name: str) -> list[dict[str, Any]]:
    """Match a logged-in learner's problem_check submission.

    Anything else, including a request without the session cookie, falls through
    to the LMS catch-all route, so the rate limit never keys on ``remote_addr``.
    That address is the Fastly edge for traffic relayed through Fastly, which
    many learners share.
    """
    return [
        {
            "subject": {"scope": "Variable", "name": "request_method"},
            "op": "Equal",
            "value": "POST",
        },
        {
            "subject": {"scope": "Path"},
            "op": "RegexMatch",
            "value": PROBLEM_CHECK_PATH_REGEX,
        },
        {
            "subject": {"scope": "Cookie", "name": session_cookie_name},
            "op": "RegexMatch",
            "value": ".",
        },
    ]


def problem_check_rate_limit_plugin(
    *,
    session_cookie_name: str,
    count: int,
    time_window: int,
    redis_host: str | Output[str],
    redis_secret_name: str,
) -> OLApisixPluginConfig:
    """Cap problem_check submissions per LMS session.

    The counter lives in Redis because a ``local`` counter is per gateway pod, and
    one learner's requests spread across all of them: 113-161 per pod across 5
    pods over two hours on 2026-12-02. ``redis_password`` comes from
    ``redis_secret_name`` through secretRef.

    ``allow_degradation`` lets requests through if Redis is unreachable, so the
    limiter can never take problem submission down with it.
    """
    return OLApisixPluginConfig(
        name="limit-count",
        secretRef=redis_secret_name,
        config={
            "count": count,
            "time_window": time_window,
            "key_type": "var",
            "key": f"cookie_{session_cookie_name}",
            "rejected_code": 429,
            "rejected_msg": (
                "Too many answer submissions from this session. Wait and try again."
            ),
            "policy": "redis",
            "redis_host": redis_host,
            "redis_port": 6379,
            "redis_database": PROBLEM_CHECK_RATE_LIMIT_REDIS_DATABASE,
            "redis_ssl": True,
            "redis_ssl_verify": True,
            "redis_server_name": redis_host,
            "redis_timeout": 200,
            "allow_degradation": True,
        },
    )
