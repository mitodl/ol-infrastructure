"""The /.well-known/security.txt (RFC 9116) our Fastly services answer themselves.

Library only, like ocw_site/vcl.py, so the falco prek hook can import it: the
stacks wrap these snippets through ``lib.fastly.security_txt_snippets()``.
"""

from ol_infrastructure.lib.falco import VclSnippet

CONTACT = "mailto:ol-security@mit.edu"
POLICY = "https://github.com/mitodl/.github/blob/main/SECURITY.md"

# RFC 9116 requires Expires and recommends less than a year out. Fastly computes it
# per request, a year from now, so it never needs renewing and deploys see no diff.
EXPIRES_VCL = 'strftime({"%Y-%m-%dT%H:%M:%SZ"}, time.add(now, 365d))'

# Fastly's convention for internal "error" signals is 600-699: no real HTTP status, so
# it can't be confused with an origin's. Our services already use 600-606 and 618.
_ERROR_CODE = 670

# The same pair edxapp uses for its redirects: recv raises a synthetic error and
# the error snippet answers it. Priority 1 runs ahead of each site's own snippets.
SECURITY_TXT_SNIPPETS = [
    VclSnippet(
        name="Serve security.txt",
        type="recv",
        priority=1,
        # TLS only, as RFC 9116 requires: plain HTTP falls through to the service's
        # usual redirect to HTTPS.
        content=(
            'if (req.url.path == "/.well-known/security.txt" && req.is_ssl) {\n'
            f'  error {_ERROR_CODE} "security.txt";\n'
            "}"
        ),
    ),
    VclSnippet(
        name="Respond with security.txt",
        type="error",
        priority=1,
        content=(
            f'if (obj.status == {_ERROR_CODE} && obj.response == "security.txt") {{\n'
            "  set obj.status = 200;\n"
            '  set obj.response = "OK";\n'
            '  set obj.http.Content-Type = "text/plain; charset=utf-8";\n'
            f'  synthetic {{"Contact: {CONTACT}\nExpires: "}} {EXPIRES_VCL}'
            f' {{"\nPolicy: {POLICY}\nPreferred-Languages: en\n"}};\n'
            "  return (deliver);\n"
            "}"
        ),
    ),
]
