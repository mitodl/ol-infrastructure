# ruff: noqa: E501
"""MITx Online's Fastly VCL snippets: the redirects to MIT Learn and S3 media routing.

``__main__`` deploys these and ``tests/vcl/mitxonline/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.

The snippets that strip or SigV4-sign the S3 request test ``req.backend``, a
Fastly-generated backend, and the signing one embeds an access key, so they stay
in ``__main__``.
"""

import textwrap

from ol_infrastructure.lib.falco import VclSnippet, VclSuite
from ol_infrastructure.lib.fastly_shared_vcl import PERMANENT_REDIRECT_NO_STORE
from ol_infrastructure.lib.security_txt import SECURITY_TXT_SNIPPETS


def mitxonline_snippets(learn_frontend_domain: str) -> list[VclSnippet]:
    """Build the snippets for one MITx Online Fastly service.

    :param learn_frontend_domain: The MIT Learn domain pages redirect to.
    :returns: The snippets. ``__main__`` deploys them with the security.txt
        snippets and the S3 snippets that test req.backend.
    :rtype: list[VclSnippet]
    """

    # UAI B2C paths that should redirect to MIT Learn.
    uai_b2c_redirects: dict[str, str] = {
        "/programs/program-v1:UAI+B2C/": f"https://{learn_frontend_domain}/programs/program-v1:UAI+B2C",
        "/programs/program-v1:UAI+B2C.1/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.1",
        "/programs/program-v1:UAI+B2C.2/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.2",
        "/programs/program-v1:UAI+B2C.3/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.3",
        "/programs/program-v1:UAI+B2C.4/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.4",
        "/programs/program-v1:UAI+B2C.5/": f"https://{learn_frontend_domain}/courses/p/program-v1:UAI+B2C.5",
        "/courses/course-v1:UAI_SOURCE+UAI.SE.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.SE.1",
        "/courses/course-v1:UAI_SOURCE+UAI.MLTL.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.MLTL.1",
        "/courses/course-v1:UAI_SOURCE+UAI.PM.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.PM.1",
        "/courses/course-v1:UAI_SOURCE+UAI.ST.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.ST.1",
        "/courses/course-v1:UAI_SOURCE+UAI.ENT.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.ENT.1",
        "/courses/course-v1:UAI_SOURCE+UAI.HAIM.1/": f"https://{learn_frontend_domain}/courses/course-v1:UAI_SOURCE+UAI.HAIM.1/",
    }
    uai_b2c_redirect_vcl = "\n".join(
        f'if (req.url.path == "{path}" || req.url.path == "{path_without_slash}") {{\n'
        f'  set req.http.x-redir-location = "{target}";\n'
        f"  error 602;\n"
        f"}}"
        for path, target in uai_b2c_redirects.items()
        for path_without_slash in [path.removesuffix("/")]
    )

    # Course and program product pages redirect 1:1 to their MIT Learn counterparts.
    # Matches only the top-level /courses/{readable_id} and /programs/{readable_id}
    # routes. Reachable child pages do exist under some of these (e.g. flexible-
    # pricing request forms), but this rule intentionally matches only a single
    # path segment after the prefix, leaving those untouched - not because they're
    # unreachable, but because redirecting them isn't in scope yet. Uses a distinct
    # error code (603) from the UAI B2C redirects (602) above so this is fully
    # additive.
    course_program_redirect_vcl = "\n".join(
        f'if (req.url.path ~ "^/{prefix}/([^/]+)/?$") {{\n'
        f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/{prefix}/" re.group.1;\n'
        f"  error 603;\n"
        f"}}"
        for prefix in ("courses", "programs")
    )

    # Catalog pages redirect to MIT Learn's unit catalog view - no per-page mapping,
    # every /catalog/* path (and any sub-filter/department) goes to the same fixed
    # destination. Bare /courses/ and /programs/ (no ID) are included here too,
    # since they're the index/listing views for those sections - the per-ID
    # redirect above requires a non-empty path segment, so it never matches these.
    # Uses a distinct error code (604) from the course/program redirects (603) and
    # UAI B2C redirects (602) so this is fully additive.
    catalog_redirect_vcl = (
        f'if (req.url.path ~ "^/catalog(/.*)?$" || req.url.path ~ "^/(courses|programs)/?$") {{\n'
        f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/c/unit/mitx";\n'
        f"  error 604;\n"
        f"}}"
    )

    # Home page redirects to MIT Learn's unit catalog view too - per hq#12506,
    # matches only the exact site root, not any deeper path, so /cms and
    # /staff-dashboard (and everything else) are unaffected by construction.
    # Applies to all requests regardless of login state - there's no distinct
    # logged-in experience at bare "/" today for this to disrupt. Uses a
    # distinct error code (605) from the catalog (604), course/program (603),
    # and UAI B2C (602) redirects above so this is fully additive.
    home_redirect_vcl = (
        f'if (req.url.path == "/") {{\n'
        f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/c/unit/mitx";\n'
        f"  error 605;\n"
        f"}}"
    )

    # Legacy certificate links (shared on LinkedIn, CVs, emails) redirect to the
    # matching MIT Learn certificate page - per hq#14307. Both sites use the same
    # UUID, so no lookup is needed. Any single path segment is forwarded, not just
    # well-formed UUIDs: Learn 404s on unknown IDs, which beats the 500 MITx Online
    # serves for hex-but-not-UUID ones like /certificate/11/ (hq#14605). Uses a
    # distinct error code (606) from the redirects above.
    certificate_redirect_vcl = "\n".join(
        f'if (req.url.path ~ "^/certificate/{legacy_prefix}([^/]+)/?$") {{\n'
        f'  set req.http.x-redir-location = "https://{learn_frontend_domain}/certificate/{learn_type}/" re.group.1;\n'
        f"  error 606;\n"
        f"}}"
        for legacy_prefix, learn_type in (("", "course"), ("program/", "program"))
    )

    return [
        VclSnippet(
            content="unset req.http.X-Is-Media;",
            name="Drop the media marker from client requests",
            # Before the redirects, which leave vcl_recv early, so a marker the
            # client sent never reaches vcl_deliver.
            priority=1,
            type="recv",
        ),
        VclSnippet(
            content=uai_b2c_redirect_vcl,
            name="Redirect UAI B2C paths to MIT Learn",
            priority=100,
            type="recv",
        ),
        VclSnippet(
            content=course_program_redirect_vcl,
            name="Redirect course and program pages to MIT Learn",
            # Runs after the UAI B2C redirects (priority 100) so that their
            # exact-match overrides (e.g. program-v1:UAI+B2C.1 -> /courses/p/...)
            # take precedence over this generic 1:1 redirect.
            priority=150,
            type="recv",
        ),
        VclSnippet(
            content=catalog_redirect_vcl,
            name="Redirect catalog pages to MIT Learn",
            # /catalog/* doesn't overlap with /courses/* or /programs/*, so
            # ordering relative to the other recv snippets isn't load-bearing -
            # placed after them for readability only.
            priority=160,
            type="recv",
        ),
        VclSnippet(
            content=home_redirect_vcl,
            name="Redirect home page to MIT Learn",
            # Exact match on "/" only, so it can't shadow /cms, /staff-dashboard,
            # or any other path - ordering relative to the other recv snippets
            # isn't load-bearing, placed after them for readability only.
            priority=170,
            type="recv",
        ),
        VclSnippet(
            content=certificate_redirect_vcl,
            name="Redirect certificate pages to MIT Learn",
            # /certificate/* doesn't overlap any other redirect, so ordering
            # isn't load-bearing - placed after them for readability only.
            priority=180,
            type="recv",
        ),
        VclSnippet(
            content=textwrap.dedent("""\
            if (obj.status == 602) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle UAI B2C external redirects",
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent("""\
            if (obj.status == 603) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle course and program redirects to MIT Learn",
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent("""\
            if (obj.status == 604) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                if (obj.http.Location !~ "\\?") {
                  set obj.http.Location = obj.http.Location "?" req.url.qs;
                } else {
                  set obj.http.Location = obj.http.Location "&" req.url.qs;
                }
              }
              return(deliver);
            }"""),
            name="Handle catalog redirects to MIT Learn",
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent("""\
            if (obj.status == 605) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                # 605's Location is a fixed URL with no query string, so a
                # plain "?" append is always correct here.
                set obj.http.Location = obj.http.Location "?" req.url.qs;
              }
              return(deliver);
            }"""),
            name="Handle home page redirects to MIT Learn",
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent("""\
            if (obj.status == 606) {
              set obj.status = 301;
              set obj.response = "Moved Permanently";
              set obj.http.Location = req.http.x-redir-location;
              set obj.http.Cache-Control = "no-store";
              if (req.url.qs != "") {
                # 606's Location never carries a query string, so a plain
                # "?" append is always correct here.
                set obj.http.Location = obj.http.Location "?" req.url.qs;
              }
              return(deliver);
            }"""),
            name="Handle certificate redirects to MIT Learn",
            type="error",
        ),
        VclSnippet(
            content=textwrap.dedent(r"""
            declare local var.is_media_request BOOL;
            set var.is_media_request = false;
            if( req.url ~ "^/media" ) {
              set var.is_media_request = true;
              # Tells vcl_deliver, where local variables don't reach.
              set req.http.X-Is-Media = "1";
              set req.url = regsub(req.url, "^/media/(.*)$", "/\1");
              unset req.http.Cookie;
            }"""),
            name="Route media requests to S3",
            priority=200,
            type="recv",
        ),
        VclSnippet(
            # Certificates are public, so their signature images are too, but
            # they shouldn't turn up in image search (hq#14969). The path has no
            # /media here: the snippet above strips it. Don't disallow the path
            # in robots.txt instead: crawlers would then never see this header.
            content=textwrap.dedent("""\
            if (req.http.X-Is-Media && req.url.path ~ "^/signatures/") {
              set resp.http.X-Robots-Tag = "noindex, noimageindex";
            }"""),
            name="Keep signature images out of search engines",
            type="deliver",
        ),
        PERMANENT_REDIRECT_NO_STORE,
    ]


def vcl_suite() -> VclSuite:
    """Build the falco suite for the Production service's VCL.

    :returns: The suite ``tests/vcl/mitxonline/`` runs against.
    :rtype: VclSuite
    """
    return VclSuite(
        name="mitxonline",
        # __main__.py deploys these alongside mitxonline_snippets().
        snippets=SECURITY_TXT_SNIPPETS + mitxonline_snippets("learn.mit.edu"),
    )
