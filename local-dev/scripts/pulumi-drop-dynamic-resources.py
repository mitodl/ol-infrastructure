#!/usr/bin/env python3
"""Drop every Pulumi dynamic resource from a stack's state.

Usage: pulumi-drop-dynamic-resources.py <project-dir> <stack>

A dynamic provider gets only the props recorded in state on refresh, so the
keycloak_scim resources log in with the client secret of the cluster that
created them. Against a replaced cluster that secret no longer exists, every
refresh fails with 401, and the stack can never apply. start.sh runs this when
it sees a replaced cluster, and the next apply recreates what it dropped.

Exits 0 when nothing is left to drop, including when the stack does not exist,
and 1 when the stack could not be read or a delete failed, so start.sh can keep
its marker and try again. "Could not read" has to stay distinct from "nothing
there", or a broken pulumi CLI would make the cleanup look done.
"""

import json
import os
import subprocess
import sys

DYNAMIC_TYPE = "pulumi-python:dynamic:Resource"

project_dir, stack = sys.argv[1], sys.argv[2]
env = {**os.environ, "PULUMI_CONFIG_PASSPHRASE": ""}


def pulumi(*args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["pulumi", *args],  # noqa: S607
        cwd=project_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


try:
    stacks = [entry["name"] for entry in json.loads(pulumi("stack", "ls", "--json"))]
    if stack not in stacks:
        sys.exit(0)
    # A stack that was created but never applied has no resources, and some
    # pulumi versions export its deployment as null.
    deployment = json.loads(pulumi("stack", "export", "--stack", stack))["deployment"]
    resources = (deployment or {}).get("resources") or []
    # Dependents first: `pulumi state delete` refuses to remove a resource that
    # something else still depends on or is parented to.
    for resource in reversed(resources):
        if resource["type"] != DYNAMIC_TYPE:
            continue
        pulumi("state", "delete", "--stack", stack, "--yes", resource["urn"])
        print(f"Dropped {resource['urn'].rsplit('::', 1)[-1]}")  # noqa: T201
except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
    detail = getattr(error, "stderr", None) or error
    print(f"Could not reset {stack} in {project_dir}: {detail}", file=sys.stderr)  # noqa: T201
    sys.exit(1)
