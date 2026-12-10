"""Tests for local-dev/scripts/frontend-slot.py."""

import dataclasses
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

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
GRACE = frontend_slot.GRACE_SECONDS
NOW = 1_000_000.0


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


def _claim(
    worktree: str,
    claimed_at: float = NOW,
    pid: int = 1,
    started: str = "",
    mode: str = "build",
):
    return frontend_slot.Claim(
        worktree=worktree,
        pid=pid,
        started=started,
        claimed_at=claimed_at,
        build_id="b",
        mode=mode,
    )


def _process(*argv: str) -> subprocess.Popen[bytes]:
    """Start a process whose command line includes argv."""
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", "import time; time.sleep(30)", *argv]
    )


def _all_live(_claim) -> bool:
    return True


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


def test_a_worktree_gets_back_the_slot_it_holds():
    claims = {"wt1": _claim("/other"), "wt3": _claim("/mine")}

    slot, evict = frontend_slot.pick_slot(claims, "/mine", NOW, _all_live)

    # Its running server is stopped before the new one starts.
    assert (slot, evict) == ("wt3", claims["wt3"])


def test_a_dead_claim_counts_as_free():
    claims = {"wt1": _claim("/dead"), "wt2": _claim("/live")}

    slot, evict = frontend_slot.pick_slot(
        claims, "/new", NOW, lambda claim: claim.worktree != "/dead"
    )

    assert (slot, evict) == ("wt1", None)


def test_when_all_are_held_the_oldest_claim_past_the_grace_period_is_taken():
    claims = {
        f"wt{n}": _claim(f"/wt{n}", claimed_at=NOW - GRACE - n) for n in range(1, 5)
    }

    slot, evict = frontend_slot.pick_slot(claims, "/new", NOW, _all_live)

    assert (slot, evict) == ("wt4", claims["wt4"])


def test_when_every_claim_is_recent_it_fails_naming_the_holders():
    claims = {f"wt{n}": _claim(f"/wt{n}", claimed_at=NOW - 60) for n in range(1, 5)}

    with pytest.raises(frontend_slot.SlotsBusyError) as busy:
        frontend_slot.pick_slot(claims, "/new", NOW, _all_live)

    assert "/wt2" in str(busy.value)
    assert "wt2" in str(busy.value)


def test_a_claim_is_live_only_while_its_pid_is_the_process_it_started(tmp_path):
    server = _process("server.js")
    try:
        started = frontend_slot.process_start(server.pid)
        assert frontend_slot.is_live(
            _claim(str(tmp_path), pid=server.pid, started=started)
        )
        # The same pid and command line, but a process started at another
        # time: the server died and its pid was reused.
        reused = _claim(
            str(tmp_path), pid=server.pid, started="Thu Jan  1 00:00:00 1970"
        )
        assert not frontend_slot.is_live(reused)
    finally:
        server.kill()
        server.wait()


def test_a_dev_server_listens_on_the_slots_address_only(tmp_path):
    command = frontend_slot.dev_command(tmp_path, "127.0.0.1", 3102)

    # next dev reads PORT from the environment but not HOSTNAME, so without
    # --hostname it listens on every interface.
    assert command[command.index("--hostname") + 1] == "127.0.0.1"
    assert command[command.index("--port") + 1] == "3102"
    # How is_live recognises it.
    assert "next dev" in " ".join(command)


def test_a_building_claim_is_never_evicted():
    claims = {
        f"wt{n}": _claim(f"/wt{n}", claimed_at=NOW - GRACE - n) for n in range(1, 5)
    }
    # Stopping it would leave its build running and its server to come.
    claims["wt4"].mode = "building"

    slot, evict = frontend_slot.pick_slot(claims, "/new", NOW, _all_live)

    assert (slot, evict) == ("wt3", claims["wt3"])


def test_serving_again_while_this_worktree_builds_fails():
    claims = {"wt2": _claim("/mine", mode="building")}

    with pytest.raises(frontend_slot.SlotError, match="building"):
        frontend_slot.pick_slot(claims, "/mine", NOW, _all_live)


def test_stop_leaves_a_building_claim_alone(tmp_path):
    builder = _process("frontend-slot")
    state = tmp_path / "state"
    slots = state / "ol-local-dev/slots/slots.json"
    slots.parent.mkdir(parents=True)
    claim = _claim(
        str(tmp_path),
        pid=builder.pid,
        started=frontend_slot.process_start(builder.pid),
        mode="building",
    )
    slots.write_text(json.dumps({"wt1": dataclasses.asdict(claim)}))
    try:
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(SCRIPT), "stop", "--all"],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "XDG_STATE_HOME": str(state),
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert builder.poll() is None
        assert "wt1" in json.loads(slots.read_text())
        assert "building" in result.stderr
    finally:
        builder.kill()
        builder.wait()


@pytest.mark.parametrize("parent", ["dev", "my dev"])
def test_the_main_checkout_is_refused(tmp_path, parent):
    # Tilt builds and serves the main checkout; a yarn install there can
    # restart what it serves.
    main = _repo(tmp_path / parent / "mit-learn")
    (main / "node_modules/.bin").mkdir(parents=True)
    (main / "node_modules/.bin/next").write_text("")

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "serve"],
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
        [sys.executable, str(SCRIPT), "serve"],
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
