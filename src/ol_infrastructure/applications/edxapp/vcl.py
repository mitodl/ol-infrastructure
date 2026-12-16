# ruff: noqa: E501
"""edxapp's Fastly VCL snippets: MFE routing, Site Project routing and redirects.

``__main__`` deploys these and ``tests/vcl/edxapp/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.
"""

import textwrap

from ol_infrastructure.lib.falco import VclSnippet, VclSuite
from ol_infrastructure.lib.security_txt import SECURITY_TXT_SNIPPETS

# AI-dubbed videos, served from the edxapp storage bucket. The S3 key is the URL
# path, so the bucket backend needs no rewrite.
DUBBED_VIDEOS_PATH_REGEX = "^/media/dubbed-videos/"


def mfe_path_regex(mfe_paths: list[str]) -> str:
    """Match a request path under any of the legacy MFEs' path prefixes.

    :param mfe_paths: The MFE path names, e.g. ``learn``.
    :returns: A VCL regex whose first group is the MFE path name.
    :rtype: str
    """
    return "^/({})/".format("|".join(mfe_paths))


def site_project_snippets(
    site_project_deployment: str,
    site_project_mfe_apps: list[str],
    site_project_root_apps: list[str],
) -> list[VclSnippet]:
    """Build the OEP-65 Site Project routing snippets.

    :param site_project_deployment: The Site Project deployment name.
    :param site_project_mfe_apps: MFE apps the Site Project serves under /apps/.
    :param site_project_root_apps: MFE apps it serves at their legacy /<name> path.
    :returns: The snippets.
    :rtype: list[VclSnippet]
    :raises ValueError: If mfe_apps is empty, or gradebook is a root app without
        instructor-dashboard in mfe_apps.
    """
    snippets: list[VclSnippet] = []
    if not site_project_mfe_apps:
        msg = (
            "edxapp:site_project.mfe_apps must be a non-empty list "
            "when edxapp:site_project is configured"
        )
        raise ValueError(msg)
    _sp = site_project_deployment
    _apps_alt = "|".join(site_project_mfe_apps)
    # gradebook's "back to dashboard" link resolves to the Site Project's
    # /apps/instructor-dashboard route, which only loads if Fastly serves it.
    if (
        "gradebook" in site_project_root_apps
        and "instructor-dashboard" not in site_project_mfe_apps
    ):
        msg = (
            "edxapp:site_project.root_apps lists gradebook, which requires "
            "instructor-dashboard in edxapp:site_project.mfe_apps"
        )
        raise ValueError(msg)
    # root_apps keep the legacy MFE's own path. This recv rewrite runs before the
    # backend is chosen, so a listed path is served the Site Project's
    # index.html instead of the legacy build in the MFE bucket.
    _root_apps_branch = ""
    if site_project_root_apps:
        _root_alt = "|".join(site_project_root_apps)
        _root_apps_branch = (
            f' else if (req.url.path ~ "^/({_root_alt})(/|$)") {{\n'
            '  set req.http.X-Site-Project = "1";\n'
            f'  set req.url = "/{_sp}-site/index.html";\n'
            "  unset req.http.Cookie;\n"
            "}"
        )
    snippets.append(
        VclSnippet(
            content=textwrap.dedent(
                f"""\
                unset req.http.X-Site-Project;
                if (req.url.path ~ "^/apps/{_sp}-site/") {{
                  set req.http.X-Site-Project = "1";
                  set req.url = regsub(req.url.path, "^/apps/", "/");
                  unset req.http.Cookie;
                }} else if (req.url.path ~ "^/apps/({_apps_alt})(/|$)") {{
                  set req.http.X-Site-Project = "1";
                  set req.url = "/{_sp}-site/index.html";
                  unset req.http.Cookie;
                }}"""
            )
            + _root_apps_branch,
            name="Handle Site Project routing",
            priority=90,
            type="recv",
        )
    )
    # index.html is the SPA entry point; it must never be cached so deploys
    # take effect immediately.  Versioned chunk files may be cached indefinitely.
    snippets.append(
        VclSnippet(
            content=textwrap.dedent(
                f"""\
                if (req.url ~ "/{_sp}-site/index\\.html$") {{
                  set beresp.ttl = 0s;
                  set beresp.http.Cache-Control = "no-cache, no-store, must-revalidate";
                }}"""
            ),
            name="No-cache for Site Project index.html",
            type="fetch",
        )
    )
    return snippets


def edxapp_snippets(
    mfe_regex: str, *, serve_dubbed_videos: bool = False
) -> list[VclSnippet]:
    """Build the MFE and redirect snippets for one edxapp Fastly service.

    :param mfe_regex: The MFE path regex from :func:`mfe_path_regex`.
    :param serve_dubbed_videos: Whether the service routes
        :data:`DUBBED_VIDEOS_PATH_REGEX` to the storage bucket, with segmented
        caching and a CORS header on its responses.
    :returns: The snippets, in the order the service declares them.
    :rtype: list[VclSnippet]
    """
    s3_path_condition = f'req.url.path ~ "{mfe_regex}"'
    if serve_dubbed_videos:
        s3_path_condition += f' || req.url.path ~ "{DUBBED_VIDEOS_PATH_REGEX}"'
    snippets = [
        VclSnippet(
            content=textwrap.dedent(
                """\
                if (table.contains(marketing_redirects, req.url.path)) {
                  error 618 "redirect";
                }"""
            ),
            name="Interrupt Redirected Requests",
            type="recv",
        ),
        VclSnippet(
            content=textwrap.dedent(
                f"""\
                if ({s3_path_condition}) {{
                  set req.url = req.url.path;
                  unset req.http.Cookie;
                }}"""
            ),
            name="Strip headers to S3 backend",
            type="recv",
        ),
        VclSnippet(
            content=textwrap.dedent(
                """\
                if (req.url.path ~ "^/asset-v1:") {
                  # Fetch snippets run ahead of the default Cache-Control
                  # checks, so apply them before returning early.
                  if (beresp.http.Cache-Control ~ "(?:private|no-store)") {
                    return (pass);
                  }
                  # The LMS attaches a session cookie to responses for new
                  # visitors, which asset downloads don't need. Drop it so
                  # public assets stay cacheable.
                  unset beresp.http.Set-Cookie;
                  set beresp.ttl = 30s;
                  return (deliver);
                }
                """
            ),
            name="Shorten the TTL for assets uploaded in studio",
            type="fetch",
        ),
        VclSnippet(
            content=textwrap.dedent(
                f"""\
                if (beresp.status == 404 && req.url.path ~ "{mfe_regex}") {{
                  error 600 "### Custom Response";
                }}"""
            ),
            name="Manage 404 On S3 Origin for MFE",
            type="fetch",
        ),
        VclSnippet(
            content=textwrap.dedent(
                f"""\
                declare local var.mfe_path STRING;
                if (obj.status == 600) {{
                  set var.mfe_path = regsub(req.url.path, "{mfe_regex}.*", "\\1");
                  set req.url = "/" + var.mfe_path + "/index.html";
                  restart;
                }}"""
            ),
            name="Fetch site index for MFE custom error",
            priority=120,
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent(
                """\
                if (obj.status == 618 && obj.response == "redirect") {
                  set obj.status = 302;
                  set obj.http.Location = table.lookup(marketing_redirects, req.url.path) + if (req.url.qs, "?" req.url.qs, "");
                  return (deliver);
                }"""
            ),
            name="Route Redirect Requests",
            type="error",
        ),
    ]
    if serve_dubbed_videos:
        # mp4 renditions can exceed what Fastly caches as one object, and players
        # seek with Range requests, so cache them in segments.
        snippets.append(
            VclSnippet(
                content=textwrap.dedent(
                    f"""\
                    if (req.url.path ~ "{DUBBED_VIDEOS_PATH_REGEX}") {{
                      set req.enable_segmented_caching = true;
                    }}"""
                ),
                name="Segmented caching for dubbed videos",
                type="recv",
            )
        )
        # The objects are public-read. Without this, Fastly could cache a
        # response to a request with no Origin, which S3 sends without CORS
        # headers, and serve it to Studio's cross-origin player.
        snippets.append(
            VclSnippet(
                content=textwrap.dedent(
                    f"""\
                    if (req.url.path ~ "{DUBBED_VIDEOS_PATH_REGEX}") {{
                      set resp.http.Access-Control-Allow-Origin = "*";
                    }}"""
                ),
                name="CORS for dubbed videos",
                type="deliver",
            )
        )
    return snippets


def vcl_suite() -> VclSuite:
    """Build the falco suite for the MITx Online QA service's VCL.

    The MFEs and Site Project mirror ``Pulumi.mitxonline.QA.yaml``. Pulumi
    doesn't manage the ``marketing_redirects`` items, so the one here is a
    fixture for the tests.

    :returns: The suite ``tests/vcl/edxapp/`` runs against.
    :rtype: VclSuite
    """
    mfe_regex = mfe_path_regex(
        [
            "admin-console",
            "authoring",
            "communications",
            "discuss",
            "gradebook",
            "learn",
            "ora-grading",
        ]
    )
    return VclSuite(
        name="edxapp",
        # __main__.py deploys these in this order.
        snippets=SECURITY_TXT_SNIPPETS
        + site_project_snippets(
            "mitxonline", ["instructor-dashboard"], ["admin-console", "gradebook"]
        )
        + edxapp_snippets(mfe_regex, serve_dubbed_videos=True),
        dictionaries={
            "marketing_redirects": {"/about": "https://mitxonline.mit.edu/about-us"}
        },
    )
