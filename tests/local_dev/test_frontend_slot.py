"""Tests for local-dev/scripts/frontend-slot.py."""

import contextlib
import importlib.util
import os
import signal
import socket
import ssl
import subprocess
import sys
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


def _repo(path: Path, origin: str = "git@github.com:mitodl/mit-learn.git") -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "remote", "add", "origin", origin)
    (path / "page.tsx").write_text("one\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    return path


@pytest.fixture
def slots(monkeypatch):
    """Point the four slots at free ports on this machine's loopback."""
    ports = {}
    for name in frontend_slot.SLOTS:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            ports[name] = probe.getsockname()[1]
    monkeypatch.setattr(frontend_slot, "SLOTS", ports)
    monkeypatch.setattr(frontend_slot, "_bind_address", lambda: "127.0.0.1")
    return ports


def _listen(port: int) -> socket.socket:
    listener = socket.socket()
    listener.bind(("127.0.0.1", port))
    listener.listen()
    return listener


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    """Return a worktree that serve accepts, against a stand-in cluster."""
    path = _repo(tmp_path / "wt")
    (path / "node_modules/.bin").mkdir(parents=True)
    (path / "node_modules/.bin/next").write_text("")
    deployment: dict[str, Any] = {
        "spec": {"template": {"spec": {"containers": [{"env": []}]}}}
    }
    monkeypatch.setattr(frontend_slot, "_worktree", lambda: path)
    monkeypatch.setattr(
        frontend_slot,
        "_cluster_settings",
        lambda: (deployment, "mit.test", tmp_path / "rootCA.pem"),
    )
    monkeypatch.setattr(frontend_slot, "_exit_on_signals", lambda: None)
    return path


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


def test_a_dev_server_listens_on_the_slots_address_only(tmp_path):
    command = frontend_slot.dev_command(tmp_path, "127.0.0.1", 3102)

    # next dev reads PORT from the environment but not HOSTNAME, so without
    # --hostname it listens on every interface.
    assert command[command.index("--hostname") + 1] == "127.0.0.1"
    assert command[command.index("--port") + 1] == "3102"


def test_list_shows_which_slots_are_free(slots, capsys):
    with _listen(slots["wt2"]):
        frontend_slot.list_slots()

    assert capsys.readouterr().out.splitlines() == [
        f"{name}  :{port}  {'in use' if name == 'wt2' else 'free'}"
        for name, port in slots.items()
    ]


@pytest.mark.usefixtures("worktree")
def test_serve_refuses_a_slot_in_use_before_installing_anything(slots, monkeypatch):
    ran = []
    monkeypatch.setattr(frontend_slot, "_run", lambda command, *_: ran.append(command))

    with (
        _listen(slots["wt1"]),
        pytest.raises(frontend_slot.SlotError, match=r"wt1.*in use"),
    ):
        frontend_slot.serve("wt1")
    assert not ran


def test_serve_refuses_a_slot_another_serve_took_during_its_build(
    worktree, slots, monkeypatch
):
    taken = []

    def build(*_):
        taken.append(_listen(slots["wt1"]))
        return worktree

    def server(*_):
        pytest.fail("started a server on a port in use")

    monkeypatch.setattr(frontend_slot, "_run", lambda *_: None)
    monkeypatch.setattr(frontend_slot, "_build", build)
    monkeypatch.setattr(frontend_slot, "_serve", server)
    try:
        with pytest.raises(frontend_slot.SlotError, match=r"wt1.*in use"):
            frontend_slot.serve("wt1")
    finally:
        for listener in taken:
            listener.close()


def test_readiness_fails_as_soon_as_the_server_exits():
    server = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    server.wait()
    started = time.monotonic()

    with pytest.raises(frontend_slot.SlotError, match="exited with 3"):
        frontend_slot._wait_ready(
            "https://127.0.0.1:9/", "b", ssl.create_default_context(), server
        )
    assert time.monotonic() - started < 5


# Imports the script, stands in a sleep for the server and reports its pid.
SERVE_HARNESS = """
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("frontend_slot", sys.argv[1])
slot = importlib.util.module_from_spec(spec)
sys.modules["frontend_slot"] = slot
spec.loader.exec_module(slot)
def ready(server):
    with open(sys.argv[2], "w") as out:
        out.write(str(server.pid))
slot._exit_on_signals()
slot._serve([sys.executable, "-c", "import time; time.sleep(60)"], pathlib.Path(),
            {}, ready)
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_stopping_serve_stops_its_server(tmp_path, signum):
    pid_file = tmp_path / "pid"
    serve = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", SERVE_HARNESS, str(SCRIPT), str(pid_file)]
    )
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text():
            assert time.monotonic() < deadline, "serve never started its server"
            time.sleep(0.05)
        server = int(pid_file.read_text())
        serve.send_signal(signum)

        assert serve.wait(timeout=15) == 128 + signum
        with pytest.raises(ProcessLookupError):
            os.kill(server, 0)
    finally:
        serve.kill()
        if pid_file.exists() and pid_file.read_text():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("parent", ["dev", "my dev"])
def test_the_main_checkout_is_refused(tmp_path, parent):
    # Tilt builds and serves the main checkout; a yarn install there can
    # restart what it serves.
    main = _repo(tmp_path / parent / "mit-learn")
    (main / "node_modules/.bin").mkdir(parents=True)
    (main / "node_modules/.bin/next").write_text("")

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "serve", "wt1"],
        cwd=main,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "worktree" in result.stderr


def test_server_env_is_the_deployments_with_the_slots_address():
    deployment = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "env": [
                                {"name": "NEXT_PUBLIC_ORIGIN", "value": "https://x"},
                                {"name": "NEXT_PUBLIC_SITE_NAME", "value": "MIT Learn"},
                                {"name": "PORT", "value": "3000"},
                                {"name": "HOSTNAME", "value": "0.0.0.0"},  # noqa: S104
                                {"name": "NODE_EXTRA_CA_CERTS", "value": "/etc/ca"},
                                {"name": "NEXT_PUBLIC_VERSION", "value": "abc"},
                            ]
                        }
                    ]
                }
            }
        }
    }

    env = frontend_slot.server_env(
        deployment, "wt2", "mit.test", "127.0.0.1", Path("/ca/rootCA.pem")
    )

    assert env["NEXT_PUBLIC_SITE_NAME"] == "MIT Learn"
    assert env["NEXT_PUBLIC_ORIGIN"] == "https://wt2.learn.mit.test"
    assert env["PORT"] == "3102"
    assert env["HOSTNAME"] == "127.0.0.1"
    assert env["NODE_EXTRA_CA_CERTS"] == "/ca/rootCA.pem"
    # It would replace the build ID the slot's readiness check looks for.
    assert "NEXT_PUBLIC_VERSION" not in env


def test_a_worktree_without_node_modules_fails_before_touching_the_cluster(
    tmp_path,
):
    worktree = tmp_path / "wt"
    _git(_repo(tmp_path / "main"), "worktree", "add", "-q", str(worktree))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Any kubectl call fails the test.
    (bin_dir / "kubectl").write_text("#!/bin/sh\necho called >&2\nexit 99\n")
    (bin_dir / "kubectl").chmod(0o755)

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "serve", "wt1"],
        cwd=worktree,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "yarn install" in result.stderr
    assert "called" not in result.stderr
