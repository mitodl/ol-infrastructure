"""Run git in a throwaway repository, for tests of scripts that read history."""

import subprocess
from pathlib import Path


def run_git(repo: Path, *args: str) -> str:
    """Run ``git *args`` in *repo*, fail on a non-zero exit, return stripped stdout."""
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
