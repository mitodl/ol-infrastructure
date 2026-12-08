#!/usr/bin/env python3
r"""Print how production builds each named Open edX MFE, as JSON for Tilt.

local-dev/apps/openedx/Tiltfile builds the legacy MFEs itself and calls this
at load time, so the repository, branch and Node version it builds come from
the same OpenEdxApplicationVersion entries in
src/bridge/settings/openedx/version_matrix.py that the production MFE pipeline
builds from, rather than being restated in the Tiltfile.

Usage (from the repository root; it imports bridge, so it needs the project
environment):
    uv run --project . python local-dev/scripts/openedx-mfe-versions.py \
        --release master --deployment mitxonline learning authoring

Prints {"<mfe>": {"repo": ..., "branch": ..., "node_version": ...}, ...}.
Exits non-zero, naming what is missing, when the release or deployment is not
in the matrix or an MFE has no entry under it, so a Tiltfile load fails
instead of building something production does not.
"""

import argparse
import json
import sys

from bridge.settings.openedx.version_matrix import ReleaseMap


def main() -> int:
    """Print the MFEs' build versions as JSON; return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--deployment", required=True)
    parser.add_argument("mfes", nargs="+")
    args = parser.parse_args()

    deployments = ReleaseMap.get(args.release)
    if deployments is None:
        sys.stderr.write(
            f"release {args.release!r} is not in version_matrix.ReleaseMap\n"
        )
        return 1
    versions = deployments.get(args.deployment)
    if versions is None:
        sys.stderr.write(
            f"deployment {args.deployment!r} has no entry under release"
            f" {args.release!r} in version_matrix.ReleaseMap\n"
        )
        return 1

    # MFEs only: an IDA's runtime_version is a Python version, which must not
    # reach the build as a Node version.
    by_name = {
        str(version.application): version
        for version in versions
        if version.application_type == "MFE"
    }
    missing = [mfe for mfe in args.mfes if mfe not in by_name]
    if missing:
        sys.stderr.write(
            f"no version_matrix entry for {', '.join(missing)} under"
            f" {args.release}/{args.deployment}\n"
        )
        return 1

    json.dump(
        {
            mfe: {
                "repo": by_name[mfe].git_origin,
                "branch": by_name[mfe].release_branch,
                "node_version": by_name[mfe].runtime_version,
            }
            for mfe in args.mfes
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
