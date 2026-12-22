"""Tests for local-dev/scripts/frontend-slot.py."""

import importlib.util
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "local-dev/scripts/frontend-slot.py"


def _load():
    spec = importlib.util.spec_from_file_location("frontend_slot", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["frontend_slot"] = module
    spec.loader.exec_module(module)
    return module


frontend_slot = _load()


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True)  # noqa: S603, S607


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "page.tsx").write_text("one\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    return path


def _deployment(image: str = "registry/nextjs:tilt-1") -> dict[str, Any]:
    return {
        "spec": {
            "template": {
                "spec": {
                    "volumes": [{"name": "ca", "configMap": {"name": "ca-bundle"}}],
                    "containers": [
                        {
                            "image": image,
                            "env": [
                                {"name": "NEXT_PUBLIC_ORIGIN", "value": "https://x"},
                                {"name": "NEXT_PUBLIC_SITE_NAME", "value": "MIT Learn"},
                                {
                                    "name": "NEXT_PUBLIC_ANALYTICS_API_BASE_URL",
                                    "valueFrom": {"configMapKeyRef": {"name": "a"}},
                                },
                                {"name": "NEXT_PUBLIC_VERSION", "value": "abc"},
                            ],
                            "volumeMounts": [{"name": "ca", "mountPath": "/etc/ca"}],
                        }
                    ],
                }
            }
        }
    }


def test_build_id_is_stable_until_the_working_tree_changes(tmp_path):
    worktree = _repo(tmp_path / "wt")
    first = frontend_slot.build_id(worktree)

    assert frontend_slot.build_id(worktree) == first
    (worktree / "page.tsx").write_text("two\n")
    edited = frontend_slot.build_id(worktree)
    assert edited != first
    (worktree / "new.tsx").write_text("")
    assert frontend_slot.build_id(worktree) not in {first, edited}


def test_build_id_differs_between_worktrees_at_the_same_commit(tmp_path):
    first = _repo(tmp_path / "a")
    second = tmp_path / "b"
    _git(first, "worktree", "add", "-q", str(second))

    assert frontend_slot.build_id(first) != frontend_slot.build_id(second)


def test_a_slot_pod_runs_the_deployments_image_and_environment_at_the_slot():
    deployment = _deployment()
    pod = frontend_slot.pod_manifest(deployment, "wt2", "mit.test", Path("/wt"))

    assert pod["metadata"]["name"] == "mitlearn-frontend-wt2"
    # The slot's Service selects its pod by this label.
    assert pod["metadata"]["labels"] == {"ol-local-dev/frontend-slot": "wt2"}
    assert pod["metadata"]["annotations"]["ol-local-dev/worktree"] == "/wt"
    (container,) = pod["spec"]["containers"]
    source = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == source["image"]
    assert container["volumeMounts"] == source["volumeMounts"]
    assert pod["spec"]["volumes"] == deployment["spec"]["template"]["spec"]["volumes"]
    # Commands run there; clearing a slot can remove the image's WORKDIR.
    assert container["workingDir"] == "/app"
    env = {e["name"]: e for e in container["env"]}
    assert env["NEXT_PUBLIC_ORIGIN"]["value"] == "https://wt2.learn.mit.test"
    assert env["NEXT_PUBLIC_SITE_NAME"]["value"] == "MIT Learn"
    assert env["NEXT_PUBLIC_ANALYTICS_API_BASE_URL"]["valueFrom"]
    # The image's local-dev stage sets development, which breaks prerendering.
    assert env["NODE_ENV"]["value"] == "production"
    # It would replace the build ID the slot's readiness check looks for.
    assert "NEXT_PUBLIC_VERSION" not in env
    # A cold build peaks at about 5.5 GiB.
    assert container["resources"]["limits"]["memory"] == "8Gi"


@pytest.mark.parametrize(
    ("pod", "expected"),
    [
        pytest.param(None, "create", id="no pod"),
        pytest.param("same", "reuse", id="this worktree's pod"),
        pytest.param("new image", "replace", id="the deployment changed"),
        pytest.param("failed", "replace", id="the pod stopped"),
        # `stop wt1`, then `serve wt1` from another worktree: a deleted pod
        # runs until its grace period ends, but no longer holds the slot.
        pytest.param("deleting", "replace", id="the pod is being deleted"),
    ],
)
def test_serve_keeps_a_slots_pod_only_while_it_matches(pod, expected):
    manifest = frontend_slot.pod_manifest(_deployment(), "wt1", "mit.test", Path("/wt"))
    running = {
        "metadata": dict(manifest["metadata"]),
        "status": {"phase": "Failed" if pod == "failed" else "Running"},
    }
    if pod == "deleting":
        running["metadata"]["deletionTimestamp"] = "2026-12-11T12:00:00Z"
        running["metadata"]["annotations"] = {
            **running["metadata"]["annotations"],
            frontend_slot.WORKTREE: "/other",
        }
    if pod == "new image":
        manifest = frontend_slot.pod_manifest(
            _deployment("registry/nextjs:tilt-2"), "wt1", "mit.test", Path("/wt")
        )

    action = frontend_slot.pod_action(running if pod else None, manifest)

    assert action == expected


def test_serve_refuses_a_slot_another_worktree_holds():
    held = frontend_slot.pod_manifest(_deployment(), "wt1", "mit.test", Path("/other"))
    held["status"] = {"phase": "Running"}
    manifest = frontend_slot.pod_manifest(_deployment(), "wt1", "mit.test", Path("/wt"))

    with pytest.raises(frontend_slot.SlotError, match=r"wt1 serves /other.*stop wt1"):
        frontend_slot.pod_action(held, manifest)


def test_serve_refuses_a_published_frontend_image():
    # Tilt runs the published production image when there is no learn-frontend
    # checkout; it has no node_modules or yarn cache to build with.
    deployment = _deployment("mitodl/mit-learn-nextjs-app:0.12.3")

    with pytest.raises(frontend_slot.SlotError, match="published image"):
        frontend_slot.pod_manifest(deployment, "wt1", "mit.test", Path("/wt"))


def test_serve_runs_from_a_learn_frontend_checkout(tmp_path, monkeypatch):
    checkout = _repo(tmp_path / "wt")
    _git(checkout, "remote", "add", "origin", "git@github.com:mitodl/learn-frontend")
    monkeypatch.chdir(checkout)

    assert frontend_slot._worktree() == checkout.resolve()


def test_serve_refuses_a_checkout_of_another_repo(tmp_path, monkeypatch):
    # mit-learn, the backend's repo, is the likeliest place to run this by
    # mistake.
    checkout = _repo(tmp_path / "wt")
    _git(checkout, "remote", "add", "origin", "https://github.com/mitodl/mit-learn")
    monkeypatch.chdir(checkout)

    with pytest.raises(frontend_slot.SlotError, match="learn-frontend worktree"):
        frontend_slot._worktree()


def test_clearing_a_slot_keeps_only_installed_dependencies_and_the_build_cache(
    tmp_path,
):
    app = tmp_path / "app"
    kept = [
        "node_modules/react/index.js",
        "frontends/api/node_modules/x/index.js",
        ".yarn/cache/react.zip",
        ".yarn/install-state.gz",
        "frontends/main/.next/cache/turbopack/0001",
    ]
    removed = [
        "package.json",
        ".yarn/releases/yarn.cjs",
        "frontends/main/src/page.tsx",
        "frontends/main/.next/server/page.js",
        "frontends/main/.next/standalone/frontends/main/server.js",
        "frontends/old/only-in-the-image.tsx",
    ]
    for path in kept + removed:
        (app / path).parent.mkdir(parents=True, exist_ok=True)
        (app / path).write_text("")

    subprocess.run(  # noqa: S603
        ["sh", "-c", frontend_slot.CLEAR, "sh", str(app)],  # noqa: S607
        check=True,
    )

    assert all((app / path).exists() for path in kept)
    assert not any((app / path).exists() for path in removed)
    # An empty directory left behind would still be an app router segment.
    assert not (app / "frontends/old").exists()
    assert not (app / "frontends/main/src").exists()


def _tool_path(tmp_path: Path) -> str:
    """Return a PATH with what TIED needs, as the slot image has it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "sleep", "ps", "setsid"):
        if found := shutil.which(tool):
            (bin_dir / tool).symlink_to(found)
    if not (bin_dir / "setsid").exists():
        # macOS has no setsid command; the slot image's busybox does.
        (bin_dir / "setsid").write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            "os.setsid()\nos.execvp(sys.argv[1], sys.argv[1:])\n"
        )
        (bin_dir / "setsid").chmod(0o755)
    return str(bin_dir)


def test_a_command_run_in_a_slot_runs_until_its_caller_goes_away(tmp_path):
    pid_file = tmp_path / "pid"
    tied = subprocess.Popen(  # noqa: S603
        [  # noqa: S607
            "sh",
            "-c",
            frontend_slot.TIED,
            "sh",
            "sh",
            "-c",
            f'echo $$ > "{pid_file}"; exec sleep 60',
        ],
        stdin=subprocess.PIPE,
        env={"PATH": _tool_path(tmp_path)},
    )
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text().strip():
            assert time.monotonic() < deadline, "the command never started"
            time.sleep(0.05)
        command = int(pid_file.read_text())
        time.sleep(0.5)
        assert _alive(command), "the command stopped while its caller was there"

        # What kubectl exec's stdin does when the script running it dies.
        assert tied.stdin
        tied.stdin.close()

        tied.wait(timeout=10)
        deadline = time.monotonic() + 10
        while _alive(command):
            assert time.monotonic() < deadline, "the command outlived its caller"
            time.sleep(0.05)
    finally:
        tied.kill()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie has exited; only its parent's wait is missing.
    state = subprocess.run(  # noqa: S603
        ["ps", "-o", "stat=", "-p", str(pid)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_readiness_keeps_waiting_through_a_stalled_response(monkeypatch):
    # Headers arrive, then the body never does: reading it times out.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    accepted = []

    def stall():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            accepted.append(conn)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")

    threading.Thread(target=stall, daemon=True).start()
    monkeypatch.setattr(frontend_slot, "REQUEST_SECONDS", 0.2)
    port = listener.getsockname()[1]
    try:
        with pytest.raises(frontend_slot.SlotError, match="not ready after 2s"):
            frontend_slot.wait_ready(
                f"http://127.0.0.1:{port}/", "b", ssl.create_default_context(), 2
            )
    finally:
        listener.close()
        for conn in accepted:
            conn.close()


def test_list_shows_each_slots_holder(monkeypatch, capsys):
    pods = [
        {
            "metadata": {
                "labels": {"ol-local-dev/frontend-slot": "wt3"},
                "annotations": {
                    "ol-local-dev/worktree": "/wt",
                    "ol-local-dev/build": "wt-abc",
                },
            },
            "status": {"phase": "Running"},
        },
        # Stopped, but still in its grace period: serve would take the slot.
        {
            "metadata": {
                "labels": {"ol-local-dev/frontend-slot": "wt1"},
                "annotations": {"ol-local-dev/worktree": "/old"},
                "deletionTimestamp": "2026-12-14T00:00:00Z",
            },
            "status": {"phase": "Running"},
        },
    ]
    monkeypatch.setattr(frontend_slot, "_slot_pods", lambda: pods)

    frontend_slot.list_slots()

    assert capsys.readouterr().out.splitlines() == [
        "wt1  free",
        "wt2  free",
        "wt3  /wt  wt-abc  Running",
        "wt4  free",
    ]


def test_a_bad_invocation_is_a_one_line_usage_error(capsys):
    assert frontend_slot.main(["serve", "wt9"]) == 2

    err = capsys.readouterr().err
    assert err.startswith("frontend-slot: ")
    assert "wt9" in err
    assert len(err.splitlines()) == 1
