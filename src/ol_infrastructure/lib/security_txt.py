"""The /.well-known/security.txt (RFC 9116) our Fastly services answer themselves.

Library only, like ocw_site/vcl.py, so the falco prek hook can import it: the
stacks wrap these snippets through ``lib.fastly.security_txt_snippets()``.
"""

from ol_infrastructure.lib.falco import VclSnippet

# RFC 9116 wants Expires less than a year out, and readers ignore the file once it
# passes. Platform Engineering renews it; the reminder is a GitHub issue due a month
# before. Renewing is this one line.
SECURITY_TXT_EXPIRES = "2027-11-30T23:59:59Z"

SECURITY_TXT = f"""\
Contact: mailto:ol-security@mit.edu
Expires: {SECURITY_TXT_EXPIRES}
Policy: https://github.com/mitodl/.github/blob/main/SECURITY.md
Preferred-Languages: en
"""

# A synthetic-response code no stack uses for anything else.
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
            f'  synthetic {{"{SECURITY_TXT}"}};\n'
            "  return (deliver);\n"
            "}"
        ),
    ),
]
