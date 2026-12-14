"""The Fastly redirector's VCL snippets and path redirect dictionary.

``__main__`` deploys these and ``tests/vcl/fastly_redirector/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.
"""

import json
from pathlib import Path

from ol_infrastructure.lib.falco import VclSnippet, VclSuite
from ol_infrastructure.lib.fastly_shared_vcl import PERMANENT_REDIRECT_NO_STORE

PROJECT_DIR = Path(__file__).resolve().parent
SNIPPETS_DIR = PROJECT_DIR.joinpath("snippets")
OVS_REDIRECT_DICT_PATH = PROJECT_DIR.joinpath("ovs_redirect_dict.json")

SNIPPETS = [
    VclSnippet(
        name="recvRedirects",
        type="recv",
        content=SNIPPETS_DIR.joinpath("recv_redirects.vcl").read_text(),
    ),
    VclSnippet(
        name="routeRedirects",
        type="error",
        content=SNIPPETS_DIR.joinpath("route_redirects.vcl").read_text(),
    ),
    PERMANENT_REDIRECT_NO_STORE,
]


def ovs_redirect_dictionary() -> dict[str, str]:
    """Load the ``redirects`` edge dictionary items Production deploys.

    :returns: Request path -> ``<status>|<keep|discard>|<target>``.
    :rtype: dict[str, str]
    """
    return json.loads(OVS_REDIRECT_DICT_PATH.read_text())


def vcl_suite() -> VclSuite:
    """Build the falco suite for the Production service's VCL.

    ``domain_redirects`` holds a subset of ``redirects:domains`` from
    ``Pulumi.Production.yaml``: the MITx Online hosts moved to learn.mit.edu, and
    one host whose target has a path.

    :returns: The suite ``tests/vcl/fastly_redirector/`` runs against.
    :rtype: VclSuite
    """
    return VclSuite(
        name="fastly_redirector",
        snippets=SNIPPETS,
        dictionaries={
            "redirects": ovs_redirect_dictionary(),
            "domain_redirects": {
                "courses.mitxonline.mit.edu": "https://courses.learn.mit.edu",
                "preview.mitxonline.mit.edu": "https://preview.courses.learn.mit.edu",
                "studio.mitxonline.mit.edu": "https://studio.courses.learn.mit.edu",
                "starcellbio.mit.edu": "https://github.com/starteam/starcellbio_html",
            },
        },
    )
