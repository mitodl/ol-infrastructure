"""Tests for the MIT Learn Next.js frontend's environment definition."""

from typing import Any

import pytest

from ol_infrastructure.applications.mit_learn_nextjs import definition


def _bindings(**overrides):
    fields: dict[str, Any] = {
        "origin": "https://rc.learn.mit.edu",
        "api_base_url": "https://api.rc.learn.mit.edu",
        "mitxonline_legacy_base_url": "https://rc.mitxonline.mit.edu",
        "csrf_cookie_name": "learn_rc_csrftoken",
        "learn_ai_csrf_cookie_name": "learn_ai_qa_csrftoken",
    }
    return definition.MitLearnNextjsBindings(**(fields | overrides))


def test_api_host_paths_are_the_values_the_stacks_used_to_configure():
    """QA's nextjs:mitxonline_base_url and nextjs:*_endpoint, before they were
    derived from the API host.
    """
    env = definition.environment_variables(_bindings())
    assert env["NEXT_PUBLIC_MITX_ONLINE_BASE_URL"] == (
        "https://api.rc.learn.mit.edu/mitxonline"
    )
    assert {
        name: env[name]
        for name in (
            "NEXT_PUBLIC_LEARN_AI_RECOMMENDATION_ENDPOINT",
            "NEXT_PUBLIC_LEARN_AI_SYLLABUS_ENDPOINT",
            "NEXT_PUBLIC_LEARN_AI_SEARCH_SUMMARY_ENDPOINT",
            "NEXT_PUBLIC_LEARN_AI_SUPPORT_ENDPOINT",
        )
    } == {
        "NEXT_PUBLIC_LEARN_AI_RECOMMENDATION_ENDPOINT": (
            "https://api.rc.learn.mit.edu/ai/http/recommendation_agent/"
        ),
        "NEXT_PUBLIC_LEARN_AI_SYLLABUS_ENDPOINT": (
            "https://api.rc.learn.mit.edu/ai/http/syllabus_agent/"
        ),
        "NEXT_PUBLIC_LEARN_AI_SEARCH_SUMMARY_ENDPOINT": (
            "https://api.rc.learn.mit.edu/ai/http/search_summary_agent/"
        ),
        "NEXT_PUBLIC_LEARN_AI_SUPPORT_ENDPOINT": (
            "https://api.rc.learn.mit.edu/ai/http/support_agent/"
        ),
    }


def test_bindings_reach_their_variables_and_shared_values_are_present():
    env = definition.environment_variables(_bindings())
    assert env["NEXT_PUBLIC_ORIGIN"] == "https://rc.learn.mit.edu"
    assert env["NEXT_PUBLIC_MITOL_API_BASE_URL"] == "https://api.rc.learn.mit.edu"
    assert env["NEXT_PUBLIC_MITX_ONLINE_LEGACY_BASE_URL"] == (
        "https://rc.mitxonline.mit.edu"
    )
    assert env["NEXT_PUBLIC_CSRF_COOKIE_NAME"] == "learn_rc_csrftoken"
    assert env["NEXT_PUBLIC_LEARN_AI_CSRF_COOKIE_NAME"] == "learn_ai_qa_csrftoken"
    assert definition.LOCAL_AND_DEPLOYED_ENV.items() <= env.items()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (None, ""),
        ("https://analytics.rc.learn.mit.edu", "https://analytics.rc.learn.mit.edu"),
    ],
)
def test_the_analytics_url_is_always_set(url, expected):
    env = definition.environment_variables(_bindings(analytics_api_base_url=url))
    assert env["NEXT_PUBLIC_ANALYTICS_API_BASE_URL"] == expected


def test_the_environments_own_values_win():
    env = definition.environment_variables(
        _bindings(
            environment_variables={
                "NEXT_PUBLIC_SITE_NAME": "Other",
                "NEXT_PUBLIC_SENTRY_ENV": "rc",
            }
        )
    )
    assert env["NEXT_PUBLIC_SITE_NAME"] == "Other"
    assert env["NEXT_PUBLIC_SENTRY_ENV"] == "rc"
