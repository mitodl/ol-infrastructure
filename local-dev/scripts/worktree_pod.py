"""kubectl and worktree-copy helpers for the scripts that run a worktree in a pod.

test-in-pod.py and frontend-slot.py import this from beside them: `uv run`
puts a script's own directory on the import path.
"""

import os
import subprocess
import tarfile
from pathlib import Path
from typing import IO, cast

KUBECTL = ("kubectl", "--context", "local-dev")


def kubectl(*args: str, stdin: str | None = None) -> str:
    """Run kubectl against local-dev and return its stdout, raising on failure."""
    return subprocess.run(  # noqa: S603
        [*KUBECTL, *args],
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def source_files(worktree: Path) -> list[str]:
    """Return the worktree's tracked and untracked, non-ignored files."""
    listed = subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), "ls-files", "-z", "-co", "--exclude-standard"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # Files deleted from the working tree are still listed as tracked.
    return [
        path for path in listed.split("\0") if path and os.path.lexists(worktree / path)
    ]


def copy_worktree(
    worktree: Path,
    namespace: str,
    pod: str,
    directory: str,
    container: str | None = None,
) -> None:
    """Stream the worktree's source files into a directory in the pod."""
    pick = ("-c", container) if container else ()
    untar = ("--", "tar", "-x", "-C", directory)
    copy = subprocess.Popen(  # noqa: S603
        [*KUBECTL, "-n", namespace, "exec", "-i", pod, *pick, *untar],
        stdin=subprocess.PIPE,
    )
    pipe = cast(IO[bytes], copy.stdin)  # set by stdin=PIPE
    try:
        with tarfile.open(fileobj=pipe, mode="w|") as tar:
            for path in source_files(worktree):
                tar.add(worktree / path, arcname=path, recursive=False)
        pipe.close()
    except BrokenPipeError:
        # kubectl exec has failed; its exit code and stderr say why.
        pass
    if copy.wait():
        raise subprocess.CalledProcessError(copy.returncode, copy.args)
