"""Learn AI's Fastly VCL snippets.

``__main__`` deploys these and ``tests/vcl/learn_ai/`` tests them through
:mod:`ol_infrastructure.lib.falco`, so both read the same definitions. Standard
library only, so the falco prek hook can import it.

The SigV4 signing snippets the stack adds for its S3 backend are built from
access keys at deploy time and are not part of the suite.
"""

import textwrap
from pathlib import Path

from ol_infrastructure.lib.falco import VclSnippet, VclSuite

FILES_DIR = Path(__file__).resolve().parent.joinpath("files")


def learn_ai_snippets(frontend_domain: str) -> list[VclSnippet]:
    """Build the frontend snippets for one Learn AI Fastly service.

    :param frontend_domain: The domain the service serves the frontend on.
    :returns: The snippets, in the order the service declares them.
    :rtype: list[VclSnippet]
    """
    return [
        VclSnippet(
            name="Add frontend to path",
            type="recv",
            content=FILES_DIR.joinpath("frontend_path_prefix.vcl").read_text(),
        ),
        VclSnippet(
            name="Return custom 404 page",
            type="deliver",
            content=FILES_DIR.joinpath("custom_404.vcl").read_text(),
        ),
        VclSnippet(
            name="Redirect for to correct domain",
            type="error",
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
        ),
    ]


def vcl_suite() -> VclSuite:
    """Build the falco suite for the Production service's VCL.

    :returns: The suite ``tests/vcl/learn_ai/`` runs against.
    :rtype: VclSuite
    """
    return VclSuite(
        name="learn_ai",
        snippets=learn_ai_snippets("learn-ai.ol.mit.edu"),
    )
