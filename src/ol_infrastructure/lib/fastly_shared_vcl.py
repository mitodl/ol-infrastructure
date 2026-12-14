"""Fastly VCL snippets that several services deploy.

Standard library only, like :mod:`ol_infrastructure.lib.falco`, so a service's falco
suite can include them and the falco prek hook can still import it without the
project installed. A service with a ``vcl.py`` lists them in its own snippets,
so one declaration both deploys and tests them; one without a falco suite adds
them through the helpers in :mod:`ol_infrastructure.lib.fastly`.
"""

from pathlib import Path

from ol_infrastructure.lib.falco import VclSnippet

SNIPPETS_DIR = Path(__file__).resolve().parent.joinpath("snippets")

# Priority 900 runs it after every other deliver snippet, so it sees any
# Cache-Control they set.
PERMANENT_REDIRECT_NO_STORE = VclSnippet(
    name="Keep browsers from caching permanent redirects",
    type="deliver",
    content=SNIPPETS_DIR.joinpath("permanent_redirect_no_store.vcl").read_text(),
    priority=900,
)
