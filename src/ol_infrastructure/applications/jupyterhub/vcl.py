"""The course-notebook JupyterHub's Fastly VCL snippets.

``fastly_service`` deploys these and ``tests/vcl/jupyterhub/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.

The rule the snippets keep: nothing a learner's pod answers is ever stored in
the cache. A learner can rewrite the static files their own pod serves, so the
only cacheable origin is the bucket that the image build publishes to.
"""

from ol_infrastructure.lib.falco import VclSnippet, VclSuite

# Backend names. Both are already legal VCL identifiers, so Fastly's generated
# identifier is the name with F_ in front.
APISIX_BACKEND = "apisix"
STATIC_BUCKET_BACKEND = "static_bucket"

# The request paths the bucket can answer, capturing the object key. This is
# the key scheme of publish_jupyter_static.py in ol_concourse: the path below
# /user/<name>/, for a file whose name carries a webpack content hash. A file
# without one (favicons, index.html) was never published, so asking the bucket
# for it would only add a round trip. A hashed file from a package the build
# does not publish, such as the OL extensions, still costs that round trip
# before the pod serves it.
#
# No backslashes and no %: a VCL "..." string passes backslashes to PCRE as
# written and reads % as the start of a hex escape.
STATIC_REQUEST_PATTERN = (
    "^/user/[^/]+/("
    "(?:static/(?:lab|notebook)|lab/extensions)/"
    "(?:[^/]+/)*(?:[^/]*[._-])?[0-9a-f]{16,}[.][^/]*"
    ")$"
)

STATIC_CACHE_CONTROL = "public, max-age=31536000, immutable"
# The bucket stores files uncompressed. Fonts and images are left alone.
COMPRESSIBLE_EXTENSIONS = ("css", "eot", "html", "js", "json", "map", "svg", "ttf")
# How long requests for a key the bucket lacks skip the cache lookup queue. An
# image is pushed a minute or two before its static files are published.
BUCKET_MISS_PASS_SECONDS = 60


def jupyterhub_snippets() -> list[VclSnippet]:
    """Build the snippets for the JupyterHub Fastly service.

    :returns: The snippets, in the order the service declares them.
    :rtype: list[VclSnippet]
    """
    apisix = f"F_{APISIX_BACKEND}"
    bucket = f"F_{STATIC_BUCKET_BACKEND}"
    bucket_request = f"""\
unset bereq.http.Nb-Origin;
unset bereq.http.Nb-Original-Url;
if (req.backend == {bucket}) {{
  unset bereq.http.Cookie;
}}
"""
    return [
        VclSnippet(
            name="Route static bundles to the bucket and pass the rest",
            type="recv",
            content=f"""\
if (!req.http.Fastly-SSL) {{
  error 801 "Force SSL";
}}
if (req.method == "FASTLYPURGE") {{
  # A purge of a bucket key evicts it for every learner.
  set req.http.Fastly-Purge-Requires-Auth = "1";
}}
if (req.http.Upgrade) {{
  set req.backend = {apisix};
  # falco does not know the WebSockets handoff.
  # falco-ignore-next-line
  return (upgrade);
}}
if (req.restarts == 0) {{
  unset req.http.Nb-Original-Url;
}}
if (req.http.Nb-Original-Url) {{
  # The bucket did not have it. The pod serves it, under the URL the client
  # asked for: configurable-http-proxy routes on /user/<name>.
  set req.url = req.http.Nb-Original-Url;
  unset req.http.Nb-Original-Url;
  set req.backend = {apisix};
  set req.http.Nb-Origin = "apisix-fallback";
  return (pass);
}}
if (req.method ~ "^(GET|HEAD|FASTLYPURGE)$"
    && req.url.path ~ "{STATIC_REQUEST_PATTERN}") {{
  # The URL becomes the object key, which is also the cache key: one object
  # for every learner, whatever /user/<name> and ?v= they asked with.
  set req.http.Nb-Original-Url = req.url;
  set req.url = regsub(req.url.path, "{STATIC_REQUEST_PATTERN}", "/\\1");
  set req.backend = {bucket};
  set req.http.Nb-Origin = "bucket";
  return (lookup);
}}
set req.backend = {apisix};
set req.http.Nb-Origin = "apisix";
return (pass);
""",
        ),
        VclSnippet(
            name="Keep cookies from the bucket - miss",
            type="miss",
            content=bucket_request,
            priority=50,
        ),
        VclSnippet(
            name="Keep cookies from the bucket - pass",
            type="pass",
            content=bucket_request,
            priority=50,
        ),
        VclSnippet(
            name="Cache bucket objects only",
            type="fetch",
            content=f"""\
if (req.backend != {bucket}) {{
  # Spawn progress is server-sent events.
  set beresp.do_stream = true;
  return (pass);
}}
if (beresp.status != 200) {{
  # vcl_deliver sends the request to the pod instead. Pass rather than an
  # uncacheable deliver, which would queue concurrent requests for this key
  # behind one another.
  set beresp.ttl = {BUCKET_MISS_PASS_SECONDS}s;
  return (pass);
}}
unset beresp.http.Set-Cookie;
unset beresp.http.x-amz-id-2;
unset beresp.http.x-amz-request-id;
unset beresp.http.x-amz-server-side-encryption;
set beresp.http.Cache-Control = "{STATIC_CACHE_CONTROL}";
set beresp.ttl = 31536000s;
set beresp.http.Vary = "Accept-Encoding";
if (req.http.Accept-Encoding == "gzip"
    && req.url.ext ~ "^({"|".join(COMPRESSIBLE_EXTENSIONS)})$") {{
  set beresp.gzip = true;
}}
return (deliver);
""",
        ),
        VclSnippet(
            name="Fall back to the pod and report the origin",
            type="deliver",
            content="""\
if (req.http.Nb-Original-Url && req.restarts == 0
    && resp.status != 200 && resp.status != 206 && resp.status != 304) {
  restart;
}
set resp.http.X-Nb-Edge = req.http.Nb-Origin + " " + fastly_info.state;
""",
        ),
    ]


def vcl_suite() -> VclSuite:
    """Build the suite that falco lints and tests.

    The SigV4 signing snippets are left out: their content holds the signer's
    key, which only exists as a Pulumi output.

    :returns: The JupyterHub suite.
    :rtype: VclSuite
    """
    return VclSuite(
        name="jupyterhub",
        snippets=jupyterhub_snippets(),
        backends=[f"F_{APISIX_BACKEND}", f"F_{STATIC_BUCKET_BACKEND}"],
    )
