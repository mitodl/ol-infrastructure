"""Tests for local-dev/scripts/test-in-pod.py."""

import fcntl
import importlib.util
import io
import json
import re
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "local-dev/scripts/test-in-pod.py"
IMAGE = "k3d-registry.localhost:5000/mitodl_mitxonline-app:tilt-abc"
SIDECAR_IMAGE = "valkey/valkey:local-infra"
DEPLOYMENT = {
    "spec": {
        "template": {
            "metadata": {"labels": {"app": "mitxonline"}},
            "spec": {
                "containers": [
                    {"name": "sidecar", "image": "nginx"},
                    # mit-learn's app container.
                    {"name": "app", "image": IMAGE},
                    {
                        "name": "mitxonline-app",
                        "image": IMAGE,
                        "livenessProbe": {"httpGet": {"path": "/health"}},
                        "env": [{"name": "FEATURE_x", "value": "True"}],
                    },
                ]
            },
        }
    }
}

# Records every call as a JSON line in FAKE_KUBECTL_DIR/calls.jsonl, saving
# the stdin of `create` and `exec -i` calls to stdin-<n>. FAKE_KUBECTL_RULES
# is a JSON list of [substring of the joined arguments, stdout, exit code,
# optional seconds to sleep first]; the first match answers, printing to
# stderr when the code is nonzero, and an unmatched call prints nothing and
# exits 0. FAKE_KUBECTL_SLEEP delays every psql call
# by that many seconds.
FAKE_KUBECTL = """\
import json, os, sys, time
args = sys.argv[1:]
joined = " ".join(args)
directory = os.environ["FAKE_KUBECTL_DIR"]
calls = os.path.join(directory, "calls.jsonl")
record = {"args": args}
if "create" in args or "-i" in args:
    count = sum(1 for _ in open(calls)) if os.path.exists(calls) else 0
    record["stdin"] = os.path.join(directory, f"stdin-{count}")
    with open(record["stdin"], "wb") as saved:
        saved.write(sys.stdin.buffer.read())
with open(calls, "a") as log:
    log.write(json.dumps(record) + "\\n")
if "psql" in args:
    time.sleep(float(os.environ.get("FAKE_KUBECTL_SLEEP", "0")))
for substring, out, code, *pause in json.loads(os.environ["FAKE_KUBECTL_RULES"]):
    if substring in joined:
        time.sleep(*pause or [0])
        print(out, file=sys.stderr if code else sys.stdout, flush=True)
        sys.exit(code)
"""


def _load():
    spec = importlib.util.spec_from_file_location("test_in_pod", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


test_in_pod = _load()


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True)  # noqa: S603, S607


def _git_repo(path: Path, origin: str = "git@github.com:mitodl/mitxonline.git"):
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "remote", "add", "origin", origin)
    return path


def _env(tmp_path, rules=(), *, sleep=0.0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(f"#!{sys.executable}\n{FAKE_KUBECTL}")
    kubectl.chmod(0o755)
    calls = tmp_path / "calls"
    calls.mkdir(exist_ok=True)
    rules = [
        *rules,
        ["get deployment", json.dumps(DEPLOYMENT), 0],
        ["get statefulset valkey", SIDECAR_IMAGE, 0],
    ]
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "FAKE_KUBECTL_DIR": str(calls),
        "FAKE_KUBECTL_RULES": json.dumps(rules),
    }
    if sleep:
        env["FAKE_KUBECTL_SLEEP"] = str(sleep)
    return env


def _run(cwd, tmp_path, *args, rules=(), check=True):
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=_env(tmp_path, rules),
        capture_output=True,
        text=True,
        check=check,
    )


def _calls(tmp_path) -> list[dict[str, Any]]:
    log = tmp_path / "calls/calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def _sql(tmp_path) -> list[str]:
    return [c["args"][-1] for c in _calls(tmp_path) if "psql" in c["args"]]


def _registry(tmp_path) -> Path:
    return tmp_path / "state/ol-local-dev/test-dbs.json"


def _manifest(worktree: Path) -> dict[str, Any]:
    return test_in_pod.pod_manifest(
        test_in_pod.APPS["mitxonline"], IMAGE, SIDECAR_IMAGE, "wt_x_12345678", worktree
    )


def test_name_is_stable_for_a_path(tmp_path):
    assert test_in_pod.database_name(
        tmp_path, "mitxonline"
    ) == test_in_pod.database_name(tmp_path, "mitxonline")


def test_same_basename_different_paths_get_different_names(tmp_path):
    first = test_in_pod.database_name(tmp_path / "a" / "fix-x", "mitxonline")
    second = test_in_pod.database_name(tmp_path / "b" / "fix-x", "mitxonline")

    assert first != second


def test_two_apps_at_the_same_path_get_different_names(tmp_path):
    # A worktree created where another app's worktree was removed must not
    # reuse that app's test databases.
    assert test_in_pod.database_name(
        tmp_path, "mitxonline"
    ) != test_in_pod.database_name(tmp_path, "mit-learn")


def test_name_is_a_short_safe_identifier(tmp_path):
    name = test_in_pod.database_name(
        tmp_path / ("My.Feature Branch" + "x" * 80), "mitxonline"
    )

    assert re.fullmatch(r"wt_[a-z0-9_]{1,30}_[0-9a-f]{8}", name)
    assert len(f"test_{name}_gw15") <= 63


def test_pod_env_is_the_worktree_database_plus_cluster_services(tmp_path):
    pod = _manifest(tmp_path)

    env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    assert env["DATABASE_URL"].endswith(
        "@local-pg-rw.local-infra.svc.cluster.local:5432/wt_x_12345678"
    )
    assert env["MITX_ONLINE_DB_DISABLE_SSL"] == "True"
    # Test settings come from the app's own pytest config, not from here.
    assert set(env) == {
        "DATABASE_URL",
        "MITX_ONLINE_DB_DISABLE_SSL",
        "PYTEST_ADDOPTS",
        "PYTHONUNBUFFERED",
        "CELERY_BROKER_URL",
        "CELERY_RESULT_BACKEND",
        "REDIS_URL",
    }


def test_each_pod_runs_its_own_valkey(tmp_path):
    pod = _manifest(tmp_path)

    (valkey,) = pod["spec"]["initContainers"]
    # A native sidecar: it is up before the tests start and stops with the pod.
    assert valkey["restartPolicy"] == "Always"
    assert valkey["image"] == SIDECAR_IMAGE
    assert valkey["startupProbe"]["exec"]["command"] == ["valkey-cli", "ping"]
    # Concurrent runs of one app share no cache keys, locks or Celery queues.
    for app in test_in_pod.APPS.values():
        assert {
            app.env[key]
            for key in ("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")
        } == {"redis://localhost:6379/0"}


def test_runs_pytest_in_a_pod_and_deletes_it_after_a_failure(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    pod = test_in_pod.pod_name(
        test_in_pod.database_name(worktree.resolve(), "mitxonline")
    )
    rules = [["sh -c", "1 failed", 3]]

    result = _run(worktree, tmp_path, "--", "-x", "courses", rules=rules, check=False)

    assert result.returncode == 3
    # pytest's output passes through.
    assert "1 failed" in result.stdout + result.stderr
    (create,) = [c for c in _calls(tmp_path) if "create" in c["args"]]
    created = json.loads(Path(create["stdin"]).read_text())
    assert created["metadata"]["name"] == pod
    # The Deployment's labels would put the pod behind the app's Service, its
    # probes would restart it mid-run, and its sidecars never exit.
    assert created["metadata"]["labels"] == {"ol-local-dev/test-in-pod": "true"}
    (container,) = created["spec"]["containers"]
    assert container["image"] == IMAGE
    assert not [key for key in container if key.endswith("Probe")]
    assert "FEATURE_x" not in {e["name"] for e in container["env"]}
    # The image local-infra's Valkey runs, so the node already has it.
    (valkey,) = created["spec"]["initContainers"]
    assert valkey["image"] == SIDECAR_IMAGE
    # Other worktrees' running test pods are left alone.
    (sweep,) = [
        c["args"] for c in _calls(tmp_path) if {"-l", "delete"} <= set(c["args"])
    ]
    assert "--field-selector=status.phase!=Running,status.phase!=Pending" in sweep
    (run,) = [c["args"] for c in _calls(tmp_path) if "sh" in c["args"]]
    assert run[-2:] == ["-x", "courses"]
    assert run[: run.index("--")][-2:] == ["-c", "tests"]
    last = _calls(tmp_path)[-1]["args"]
    assert "delete" in last
    assert pod in last


def test_copies_tracked_and_untracked_files_but_not_ignored_or_deleted(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    (worktree / ".gitignore").write_text("*.pyc\n")
    (worktree / "kept.py").write_text("x = 1\n")
    (worktree / "deleted.py").write_text("")
    _git(worktree, "add", ".")
    (worktree / "deleted.py").unlink()
    (worktree / "new.py").write_text("")
    (worktree / "ignored.pyc").write_text("")

    _run(worktree, tmp_path)

    (copy,) = [c for c in _calls(tmp_path) if "tar" in c["args"]]
    with tarfile.open(fileobj=io.BytesIO(Path(copy["stdin"]).read_bytes())) as tar:
        assert sorted(tar.getnames()) == [".gitignore", "kept.py", "new.py"]
        kept = tar.extractfile("kept.py")
        assert kept
        assert kept.read() == b"x = 1\n"


def test_unknown_app_exits_2(tmp_path):
    worktree = _git_repo(tmp_path / "wt", "git@github.com:mitodl/unknown.git")

    result = _run(worktree, tmp_path, check=False)

    assert result.returncode == 2
    assert "mitxonline" in result.stderr


def test_missing_deployment_exits_1_without_creating_a_pod(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    result = _run(
        worktree,
        tmp_path,
        rules=[["get deployment", "NotFound", 1]],
        check=False,
    )

    assert result.returncode == 1
    assert "mitxonline-app" in result.stderr
    assert not [c for c in _calls(tmp_path) if "create" in c["args"]]


def test_a_published_image_exits_1_without_creating_a_pod(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    published = json.dumps(DEPLOYMENT).replace(IMAGE, "mitodl/mitxonline-app:latest")

    result = _run(
        worktree, tmp_path, rules=[["get deployment", published, 0]], check=False
    )

    assert result.returncode == 1
    assert "check out mitxonline" in result.stderr
    assert not [c for c in _calls(tmp_path) if "create" in c["args"]]
    assert not _sql(tmp_path)
    assert not _registry(tmp_path).exists()


def test_sweep_drops_xdist_databases_of_gone_worktrees_only(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    live = test_in_pod.database_name(tmp_path / "live", "mitxonline")
    (tmp_path / "live").mkdir()
    gone = test_in_pod.database_name(tmp_path / "gone", "mitxonline")
    _registry(tmp_path).parent.mkdir(parents=True)
    _registry(tmp_path).write_text(
        json.dumps({gone: str(tmp_path / "gone"), live: str(tmp_path / "live")})
    )
    listed = [gone, f"test_{gone}", f"test_{gone}_gw0", f"test_{gone}_gw1"]
    rules = [
        # An unrelated database in the answer must not be dropped either.
        ["FROM pg_database", "\n".join([*listed, f"test_{live}"]), 0],
        ["pg_stat_activity", "0", 0],
    ]

    _run(worktree, tmp_path, rules=rules)

    drops = [sql for sql in _sql(tmp_path) if sql.startswith("DROP DATABASE")]
    assert drops == [f'DROP DATABASE "{db}"' for db in listed]
    assert gone not in json.loads(_registry(tmp_path).read_text())
    assert live in json.loads(_registry(tmp_path).read_text())


def test_sweep_skips_a_database_in_use(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    gone = test_in_pod.database_name(tmp_path / "gone", "mitxonline")
    _registry(tmp_path).parent.mkdir(parents=True)
    _registry(tmp_path).write_text(json.dumps({gone: str(tmp_path / "gone")}))
    rules = [["FROM pg_database", f"test_{gone}", 0], ["pg_stat_activity", "1", 0]]

    _run(worktree, tmp_path, rules=rules)

    assert not [s for s in _sql(tmp_path) if s.startswith("DROP DATABASE")]
    assert gone in json.loads(_registry(tmp_path).read_text())


def test_sweep_failure_still_runs_the_tests(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    gone = test_in_pod.database_name(tmp_path / "gone", "mitxonline")
    _registry(tmp_path).parent.mkdir(parents=True)
    _registry(tmp_path).write_text(json.dumps({gone: str(tmp_path / "gone")}))

    result = _run(worktree, tmp_path, rules=[["psql", "", 1]])

    assert result.returncode == 0
    assert "could not" in result.stderr
    assert [c for c in _calls(tmp_path) if "sh" in c["args"]]
    assert gone in json.loads(_registry(tmp_path).read_text())


def test_outside_a_git_repo_exits_2(tmp_path):
    outside = tmp_path / "plain"
    outside.mkdir()

    result = _run(outside, tmp_path, check=False)

    assert result.returncode == 2
    assert "worktree" in result.stderr


def test_overlapping_runs_keep_each_others_registry_entries(tmp_path):
    first = _git_repo(tmp_path / "first")
    second = _git_repo(tmp_path / "second")
    gone = test_in_pod.database_name(tmp_path / "gone", "mitxonline")
    _registry(tmp_path).parent.mkdir(parents=True)
    _registry(tmp_path).write_text(json.dumps({gone: str(tmp_path / "gone")}))

    # The first run sweeps slowly; the second starts and finishes meanwhile.
    slow = subprocess.Popen(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        cwd=first,
        env=_env(tmp_path, [["FROM pg_database", "", 0]], sleep=2),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)
    _run(second, tmp_path, rules=[["psql", "", 1]])
    assert slow.wait(timeout=30) == 0

    registry = json.loads(_registry(tmp_path).read_text())
    assert test_in_pod.database_name(first.resolve(), "mitxonline") in registry
    assert test_in_pod.database_name(second.resolve(), "mitxonline") in registry


def test_arguments_without_double_dash_exit_2(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    result = _run(worktree, tmp_path, "-n", "4", check=False)

    assert result.returncode == 2
    assert "--" in result.stderr
    assert not (tmp_path / "calls/calls.jsonl").exists()


def test_a_killed_pytest_is_reported_as_out_of_memory(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    result = _run(worktree, tmp_path, rules=[["sh -c", "", 137]], check=False)

    assert result.returncode == 137
    assert "memory" in result.stderr
    assert "-n" in result.stderr


@pytest.mark.parametrize(
    ("lock_matches", "ran"),
    [
        (True, "pytest -x"),
        (False, "uv run --no-sync -- pytest -x"),
    ],
)
def test_pod_script_runs_pytest_from_the_environment_it_synced(
    tmp_path, lock_matches, ran
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ran.log"
    stubs = {
        "cmp": f"exit {0 if lock_matches else 1}",
        "uv": f'[ "$1" = sync ] || echo "uv $*" >> {log}',
        "pytest": f'echo "pytest $*" >> {log}',
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)

    subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", _load().POD_SCRIPT, "sh", "-x"],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        check=True,
        capture_output=True,
    )

    assert log.read_text().splitlines() == [ran]


def test_creates_the_worktree_database_only_when_missing(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    name = test_in_pod.database_name(worktree.resolve(), "mitxonline")

    _run(worktree, tmp_path, rules=[[f"datname = '{name}'", "", 0]])
    _run(worktree, tmp_path, rules=[[f"datname = '{name}'", "1", 0]])

    # Code run outside pytest-django, such as a subprocess, connects to it.
    creates = [sql for sql in _sql(tmp_path) if sql.startswith("CREATE DATABASE")]
    assert creates == [f'CREATE DATABASE "{name}"']


def test_a_second_run_from_the_same_worktree_exits_1(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    name = test_in_pod.database_name(worktree.resolve(), "mitxonline")
    lock_file = tmp_path / f"state/ol-local-dev/{name}.lock"
    lock_file.parent.mkdir(parents=True)

    with lock_file.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run(worktree, tmp_path, check=False)

    assert result.returncode == 1
    assert "another run" in result.stderr
    assert not (tmp_path / "calls/calls.jsonl").exists()


def test_refuses_to_start_beyond_the_concurrent_run_limit(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    running = "pod/test-wt-a-11111111\npod/test-wt-b-22222222"

    result = _run(worktree, tmp_path, rules=[["get pods", running, 0]], check=False)

    assert result.returncode == 1
    assert "test-wt-a-11111111" in result.stderr
    assert "postgres_memory_limit" in result.stderr
    assert not [c for c in _calls(tmp_path) if "create" in c["args"]]
    # A pod still starting counts, or runs started together all get past.
    (listing,) = [
        c["args"]
        for c in _calls(tmp_path)
        if "get" in c["args"] and "pods" in c["args"]
    ]
    assert "--field-selector=status.phase!=Succeeded,status.phase!=Failed" in listing


def test_runs_count_and_create_one_at_a_time(tmp_path):
    worktree = _git_repo(tmp_path / "wt")
    lock_file = tmp_path / "state/ol-local-dev/runs.lock"
    lock_file.parent.mkdir(parents=True)
    log = tmp_path / "calls/calls.jsonl"

    with lock_file.open("w") as lock:
        # Another run is between counting the pods and creating its own.
        fcntl.flock(lock, fcntl.LOCK_EX)
        run = subprocess.Popen(  # noqa: S603
            [sys.executable, str(SCRIPT)],
            cwd=worktree,
            env=_env(tmp_path),
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 20
        while not (log.exists() and "--ignore-not-found" in log.read_text()):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        time.sleep(1)
        assert not [
            c for c in _calls(tmp_path) if "get" in c["args"] and "pods" in c["args"]
        ]

    run.communicate(timeout=20)
    assert run.returncode == 0
    assert [c for c in _calls(tmp_path) if "create" in c["args"]]


def test_a_kubectl_failure_is_reported_without_a_traceback(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    result = _run(
        worktree, tmp_path, rules=[["create", "error: forbidden", 1]], check=False
    )

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "forbidden" in result.stderr


@pytest.mark.parametrize(
    ("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)]
)
def test_a_signal_mid_run_deletes_the_pod(tmp_path, signum, code):
    worktree = _git_repo(tmp_path / "wt")
    run = subprocess.Popen(  # noqa: S603
        [sys.executable, str(SCRIPT)],
        cwd=worktree,
        env=_env(tmp_path, [["sh -c", "", 0, 30]]),
        stderr=subprocess.PIPE,
        text=True,
    )
    log = tmp_path / "calls/calls.jsonl"
    deadline = time.monotonic() + 20
    while not (log.exists() and "sh" in log.read_text()):
        assert time.monotonic() < deadline
        time.sleep(0.1)

    run.send_signal(signum)
    _, stderr = run.communicate(timeout=20)

    assert run.returncode == code
    assert "Traceback" not in stderr
    assert "interrupted; deleting pod test-wt-" in stderr
    assert "delete" in _calls(tmp_path)[-1]["args"]


def _created_env(tmp_path) -> dict[str, str]:
    (create,) = [c for c in _calls(tmp_path) if "create" in c["args"]]
    container = json.loads(Path(create["stdin"]).read_text())["spec"]["containers"][0]
    return {e["name"]: e["value"] for e in container["env"]}


@pytest.mark.parametrize(
    ("service", "expected"), [("service/starrocks", True), ("", False)]
)
def test_starrocks_host_is_set_only_when_the_cluster_runs_starrocks(
    tmp_path, service, expected
):
    worktree = _git_repo(tmp_path / "wt", "git@github.com:mitodl/mit-learn.git")

    _run(worktree, tmp_path, rules=[["get service starrocks", service, 0]])

    # Unset, mit-learn's StarRocks integration tests skip.
    assert ("STARROCKS_HOST" in _created_env(tmp_path)) is expected


def test_env_flags_set_and_override_pod_variables(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    _run(
        worktree,
        tmp_path,
        *("-e", "EXTRA=1", "-e", "REDIS_URL=redis://elsewhere:6379/0"),
        *("--", "-x"),
    )

    env = _created_env(tmp_path)
    assert env["EXTRA"] == "1"
    assert env["REDIS_URL"] == "redis://elsewhere:6379/0"
    (run,) = [c["args"] for c in _calls(tmp_path) if "sh" in c["args"]]
    assert run[-1] == "-x"


def test_an_env_flag_without_a_value_exits_2(tmp_path):
    worktree = _git_repo(tmp_path / "wt")

    result = _run(worktree, tmp_path, "-e", "NO_EQUALS_SIGN", "--", check=False)

    assert result.returncode == 2
    assert "KEY=VALUE" in result.stderr
