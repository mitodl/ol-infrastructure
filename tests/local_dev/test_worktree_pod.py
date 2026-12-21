"""Tests for local-dev/scripts/worktree_pod.py."""

import subprocess
from pathlib import Path

import pytest
import worktree_pod


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True)  # noqa: S603, S607


def test_the_copy_is_the_worktrees_unignored_files_that_exist(tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _git(worktree, "init", "-q")
    (worktree / "deleted.tsx").write_text("")
    _git(worktree, "add", ".")
    (worktree / ".gitignore").write_text("ignored.txt\n")
    (worktree / "ignored.txt").write_text("")
    (worktree / "new.tsx").write_text("")
    (worktree / "deleted.tsx").unlink()

    # deleted.tsx is still tracked, but tar would fail on it.
    assert sorted(worktree_pod.source_files(worktree)) == [".gitignore", "new.tsx"]


def test_a_copy_into_a_pod_that_fails_reports_kubectls_exit(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _git(worktree, "init", "-q")
    # More than a pipe buffer, so the write fails once kubectl has exited.
    (worktree / "large.bin").write_bytes(b"x" * 4_000_000)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text('#!/bin/sh\necho "pods not found" >&2\nexit 1\n')
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    with pytest.raises(subprocess.CalledProcessError) as error:
        worktree_pod.copy_worktree(worktree, "ns", "pod", "/work")

    assert error.value.returncode == 1
