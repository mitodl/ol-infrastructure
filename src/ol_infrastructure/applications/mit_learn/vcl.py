"""MIT Learn's Fastly VCL snippets and redirect dictionaries.

``__main__`` deploys these and ``tests/vcl/mit_learn/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.

The snippets that test ``req.backend`` (stripping or SigV4-signing the S3
requests) stay in ``__main__``: they name Fastly-generated backends, and the
signing snippet embeds an access key.
"""

import textwrap
from pathlib import Path
from string import Template

from ol_infrastructure.lib.falco import VclSnippet, VclSuite
from ol_infrastructure.lib.fastly_shared_vcl import PERMANENT_REDIRECT_NO_STORE
from ol_infrastructure.lib.security_txt import SECURITY_TXT_SNIPPETS

SNIPPETS_DIR = Path(__file__).resolve().parent.joinpath("snippets")

# Query params that actually change what the Next.js origin renders, used to
# narrow the Fastly cache key (see snippets/cache_key_query_whitelist.vcl).
# See https://github.com/mitodl/hq/issues/12925 for the traffic analysis.
#
# The "search facet" and "application" groups mirror SERVER_KEYED_PARAMS in
# mit-learn's frontends/main/src/common/searchParams.ts entry-for-entry (that
# registry makes reading an unregistered param a frontend type error, so the
# two lists are meant to move together) -- keep the param names and grouping
# in the same order as that list so a diff between the two is easy to read.
# The trailing "drawer" group is specific to this repo: LearningResourceDrawer
# reads those params directly (exempt from mit-learn's registry) but they
# still select distinct SSR HTML variants of the force-dynamic root layout,
# so they need the same cache-key protection.
CACHE_KEY_QUERY_PARAM_WHITELIST = [
    # React Server Component marker. Its value is a per-navigation token, so
    # the VCL snippet normalizes it to a constant instead of keying on it
    # directly -- see the snippet for that logic.
    "_rsc",
    # Search facet params.
    "aggregations",
    "certification",
    "certification_type",
    "completeness_penalty",
    "content_file_score_weight",
    "course_feature",
    "delivery",
    "department",
    "dev_mode",
    "free",
    "id",
    "level",
    "limit",
    "max_incompleteness_penalty",
    "min_score",
    "ocw_topic",
    "offered_by",
    "offset",
    "platform",
    "professional",
    "program_boost",
    "q",
    "resource_category",
    "resource_type",
    "resource_type_group",
    "score_cutoff",
    "search_mode",
    "show_ocw_files",
    "slop",
    "sortby",
    "staleness_horizon_years",
    "staleness_penalty",
    "topic",
    "yearly_decay_percent",
    # Application params.
    "resource",
    "page",
    "vector_search",
    "playlist",
    "t",
    "token",
    "error_code",
    "content_type",
    "next",
    "enrollment_status",
    "error_type",
    "enrollment_title",
    "enrollment_org_id",
    "order_status",
    "order_id",
    "account_action",
    "account_action_status",
    "is_new_user",
    "status",
    "modules",
    "needs_attention",
    "show",
    # LearningResourceDrawer params (not in mit-learn's registry).
    "syllabus",
    "syllabus_only",
    "recommender",
]

# Exact path -> path on the same host, 301 (snippets/redirect_recv.vcl).
PATH_REDIRECTS = {
    "/dashboard/organization/mit": "/dashboard/organization/mit-universal-ai",
    "/universal-learning/ai": "/organizational-learning",
    "/news/systems-thinking-examples-in-the-workplace-how-top-performers-solve-complex-problems": "/articles/systems-thinking-examples-in-the-workplace-how-top-performers-solve-complex-problems",  # noqa: E501
    "/news/what-is-an-ai-governance-framework-a-leaders-guide": "/articles/what-is-an-ai-governance-framework-a-leaders-guide",  # noqa: E501
}

# First path segment -> replacement segment, 301 (snippets/redirect_recv.vcl).
PREFIX_REDIRECTS: dict[str, str] = {}


def _snippet_file(name: str) -> str:
    return SNIPPETS_DIR.joinpath(name).read_text()


def cache_key_snippet_content(query_params: list[str]) -> str:
    """Render snippets/cache_key_query_whitelist.vcl for a query param whitelist.

    :param query_params: Query params that stay in the cache key.
    :returns: The snippet content.
    :rtype: str
    """
    return Template(_snippet_file("cache_key_query_whitelist.vcl")).substitute(
        whitelist_expr=(" +\n    querystring.filtersep() +\n    ").join(
            f'"{param}"' for param in query_params
        )
    )


def mit_learn_snippets(
    *,
    frontend_domain: str,
    legacy_frontend_domain: str,
    image_optimization: bool,
) -> list[VclSnippet]:
    """Build the snippets for one MIT Learn Fastly service.

    :param frontend_domain: The domain the service serves MIT Learn on.
    :param legacy_frontend_domain: The old domain, redirected to frontend_domain.
    :param image_optimization: Whether Fastly Image Optimization is enabled.
    :returns: The snippets. ``__main__`` deploys them with the security.txt
        snippets and the four S3 snippets that test req.backend.
    :rtype: list[VclSnippet]
    """
    snippets = [
        VclSnippet(
            name="handle domain redirect",
            content=textwrap.dedent(
                rf"""
                if (req.restarts == 0) {{
                  set req.http.orig-req-url = req.url;
                }}
                unset req.http.Cookie;
                # Only this service decides which requests use the image optimizer
                unset req.http.X-Fastly-Imageopto-Api;

                # If the request is for the old DNS name, redirect
                if (req.http.host == "{legacy_frontend_domain}") {{
                  error 618 "redirect-host";
                }}
                """
            ),
            type="recv",
            priority=10,
        ),
        VclSnippet(
            content=textwrap.dedent(
                r"""
            declare local var.is_media_request BOOL;
            set var.is_media_request = false;
            if( req.url ~ "^/media" ) {
              set var.is_media_request = true;
              unset req.http.Cookie;
            }"""
            ),
            name="Route media requests to S3",
            priority=200,
            type="recv",
        ),
        VclSnippet(
            content=textwrap.dedent(
                r"""
            declare local var.is_ocw_request BOOL;
            set var.is_ocw_request = false;
            if (req.url.path ~ "^/courses/o/") {
              set req.url = regsub(
                req.url, "^/courses/o/", "/ocw-course-v3/courses/"
              );
            }
            if (req.url.path ~ "^/static_shared/") {
              set var.is_ocw_request = true;
            }
            if (req.url.path ~ "^/ocw-course-v3/") {
              set var.is_ocw_request = true;
              # The image optimizer reads its parameters from the query string
              if (!req.http.X-Fastly-Imageopto-Api) {
                set req.url = querystring.remove(req.url);
                # Letters and digits only: the dot in a course slug such as
                # 14.126-game-theory-spring-2024 does not start an extension
                if (req.url !~ "\.[a-zA-Z0-9]+$") {
                  set req.url = regsub(req.url, "/?$", "/index.html");
                }
              }
              unset req.http.Cookie;
            }"""
            ),
            name="Route OCW courses to S3",
            priority=200,
            type="recv",
        ),
        VclSnippet(
            name="Fetch large OCW course files in segments",
            content=_snippet_file("ocw_segmented_caching.vcl"),
            type="recv",
            # Runs after "Route OCW courses to S3" (priority 200), which rewrites
            # /courses/o/ to the /ocw-course-v3/ path this snippet checks.
            priority=210,
        ),
        VclSnippet(
            name="Stream OCW course videos",
            content=_snippet_file("ocw_mp4_streaming.vcl"),
            type="fetch",
        ),
        VclSnippet(
            name="Build cache key from whitelisted query params",
            content=cache_key_snippet_content(CACHE_KEY_QUERY_PARAM_WHITELIST),
            type="recv",
            # After the S3/media routing above, so it sees req.url post
            # rewrite (e.g. the OCW snippet's querystring.remove), and well
            # before the cache lookup that always follows vcl_recv.
            priority=250,
        ),
        VclSnippet(
            content="unset bereq.http.X-Cache-Key-Url;",
            name="Strip internal cache-key header before backend fetch on miss",
            type="miss",
        ),
        VclSnippet(
            content="unset bereq.http.X-Cache-Key-Url;",
            name="Strip internal cache-key header before backend fetch on pass",
            type="pass",
        ),
        VclSnippet(
            name="Redirect for to correct domain",
            content=textwrap.dedent(
                rf"""
                # redirect to the correct host/domain
                if (obj.status == 618 && obj.response == "redirect-host") {{
                  set obj.status = 302;
                  set obj.http.Location = "https://" + "{frontend_domain}" + req.url.path + if (std.strlen(req.url.qs) > 0, "?" req.url.qs, "");
                  return (deliver);
                }}
                """  # noqa: E501
            ),
            type="error",
        ),
        VclSnippet(
            name="handle route dictionary redirect",
            content=_snippet_file("redirect_recv.vcl"),
            type="recv",
            priority=10,
        ),
        VclSnippet(
            name="Disable stale-while-revalidate when acting as a shield",
            content=_snippet_file("shield_stale_while_revalidate_guard.vcl"),
            type="recv",
            # After the priority-10 redirect snippets, which exit via `error` and so
            # never reach a cache lookup, and before the priority-200 S3 routing,
            # which this is independent of. 100 is Fastly's default, so this only
            # makes the existing order explicit.
            priority=100,
        ),
        VclSnippet(
            name="deliver route dictionary redirect",
            content=_snippet_file("redirect_deliver.vcl"),
            type="error",
        ),
        VclSnippet(
            name="Set proper Content-Type for media files",
            content=_snippet_file("set_media_content_type.vcl"),
            type="fetch",
        ),
        VclSnippet(
            name="Serve Learn 404 page for OCW requests",
            content=_snippet_file("ocw_404_deliver.vcl"),
            type="deliver",
        ),
        VclSnippet(
            name="Strip noindex header from NextJS backend",
            content="unset resp.http.X-Robots-Tag;",
            type="deliver",
        ),
        PERMANENT_REDIRECT_NO_STORE,
    ]
    if image_optimization:
        snippets.extend(
            [
                VclSnippet(
                    name="Send OCW course images through the image optimizer",
                    content=_snippet_file("ocw_image_optimization.vcl"),
                    type="recv",
                    # After "handle domain redirect" drops a client's copy of the
                    # header, and before "Route OCW courses to S3" reads it.
                    priority=150,
                ),
                VclSnippet(
                    name="Let browsers cache optimized OCW images",
                    content=_snippet_file("ocw_image_cache_control.vcl"),
                    type="deliver",
                ),
            ]
        )
    return snippets


def vcl_suite() -> VclSuite:
    """Build the falco suite for the QA service's VCL.

    QA rather than Production because Production doesn't enable Fastly Image
    Optimization yet, and QA is the service that deploys every snippet.

    :returns: The suite ``tests/vcl/mit_learn/`` runs against.
    :rtype: VclSuite
    """
    return VclSuite(
        name="mit_learn",
        # __main__.py deploys these alongside mit_learn_snippets().
        snippets=SECURITY_TXT_SNIPPETS
        + mit_learn_snippets(
            frontend_domain="rc.learn.mit.edu",
            legacy_frontend_domain="mitopen-rc.odl.mit.edu",
            image_optimization=True,
        ),
        dictionaries={
            "path_redirects": PATH_REDIRECTS,
            "prefix_redirects": PREFIX_REDIRECTS,
        },
    )
