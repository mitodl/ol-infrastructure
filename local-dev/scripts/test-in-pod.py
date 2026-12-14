#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cyclopts>=4.4.0"]
# ///
"""Run an app worktree's pytest suite in a short-lived pod in local-dev.

Run from inside a worktree (or the main checkout) of an app in APPS, with
pytest's arguments after `--`:

    uv run <ol-infrastructure>/local-dev/scripts/test-in-pod.py -- -n 4 courses

`-e KEY=VALUE`, before the `--` and repeatable, sets a variable in the pod
over the script's own. It cannot change a key the app's pytest config sets
without `skip_if_set`, since pytest-env overwrites those.

It starts a pod from the image of the app's running Deployment,
copies the worktree's files into it (tracked and untracked, minus anything
gitignored), runs pytest there and deletes the pod. The pod runs its own
Valkey, reaches Postgres and the app's other services by their cluster names,
and has the image's system packages, so nothing but uv and kubectl is needed
on the host.

The pod gets none of the Deployment's environment, which turns on features
and integrations the test suites don't expect. It gets the worktree's database
and the addresses of local-dev's services (APPS); the app's own pytest config
supplies everything else.

Each worktree gets its own database, `<name>`, named after the worktree's
path and app. Django's test runner creates `test_<name>` (and pytest-xdist
`test_<name>_gw0`...), and the stable name keeps the apps' `--reuse-db`
working across runs. Each run also drops the databases of worktrees that no
longer exist, unless something is still connected to them; it remembers which
database belongs to which worktree in
${XDG_STATE_HOME:-~/.local/state}/ol-local-dev/test-dbs.json.
"""

import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import IO, Annotated, Any, NamedTuple, cast

import cyclopts

DB_HOST = "local-pg-rw.local-infra.svc.cluster.local"
# pragma: allowlist nextline secret
DB_URL = "postgres://app:localdev@" + DB_HOST + ":5432/{name}"
# Over TCP inside the Postgres pod: its Unix socket uses peer auth, which
# rejects `app`.
PSQL_URL = (
    "postgresql://app:localdev@127.0.0.1:5432/postgres"  # pragma: allowlist secret
)
KUBECTL = ["kubectl", "--context", "local-dev"]
# Each pod's own Valkey sidecar, so concurrent runs of one app share no cache
# keys, locks or Celery queues.
VALKEY = "redis://localhost:6379/0"
LABEL = "ol-local-dev/test-in-pod"
UNTAR = ("tar", "-x", "-C", "/work")
# `kubectl exec` arguments that pick the tests container over the Valkey one.
IN_TESTS = ("-c", "tests", "--")
# What `kubectl exec` returns when the kernel's OOM killer ends pytest.
SIGKILLED = 128 + signal.SIGKILL
# A pod whose run was killed before it could delete it stops after this long.
DEADLINE_SECONDS = 60 * 60
# Test pods allowed to run at once, across apps. Postgres's default limits fit
# two `-n 4` runs beside the running stack.
MAX_RUNS = int(os.environ.get("TEST_IN_POD_MAX_RUNS", "2"))
# Runs in the pod, from the copied worktree, with pytest's arguments as "$@".
POD_SCRIPT = """\
set -e
set -- pytest "$@"
if ! cmp -s uv.lock /src/uv.lock; then
    echo "test-in-pod: installing this worktree's dependencies" >&2
    uv sync --frozen --no-install-project
    set -- uv run --no-sync -- "$@"
fi
if [ -x scripts/test/stub-data.sh ]; then ./scripts/test/stub-data.sh; fi
MEDIA_ROOT="$(mktemp -d)"
export MEDIA_ROOT
exec "$@"
"""


@dataclass(frozen=True)
class App:
    namespace: str
    deployment: str
    container: str
    ssl_flag: str
    # The pod's memory limit: the measured peak of a full `-n 4` run, plus room.
    memory: str
    # The app's services, at local-dev's addresses. Test settings belong in
    # the app's own pytest config (pytest-env).
    env: dict[str, str] = field(default_factory=dict)
    # Set only when local-infra has the Service of that name: optional services,
    # whose tests skip when their variables are unset.
    optional_env: dict[str, dict[str, str]] = field(default_factory=dict)


APPS = {
    "mitxonline": App(
        namespace="mitxonline",
        deployment="mitxonline-app",
        container="mitxonline-app",
        ssl_flag="MITX_ONLINE_DB_DISABLE_SSL",
        memory="3Gi",
        env={
            "CELERY_BROKER_URL": VALKEY,
            "CELERY_RESULT_BACKEND": VALKEY,
            "REDIS_URL": VALKEY,
        },
    ),
    "mit-learn": App(
        namespace="mit-learn",
        deployment="mitlearn-webapp",
        container="app",
        ssl_flag="MITOL_DB_DISABLE_SSL",
        memory="5Gi",
        env={
            "CELERY_BROKER_URL": VALKEY,
            "CELERY_RESULT_BACKEND": VALKEY,
            "REDIS_URL": VALKEY,
        },
        # Runs only with data-platform in enabled_apps.
        optional_env={
            "starrocks": {
                "STARROCKS_HOST": "starrocks.local-infra.svc.cluster.local",
            },
        },
    ),
}

# Every name this script hands out matches this, so registry names are checked
# against it before they go into SQL.
SAFE_NAME = re.compile(r"wt_[a-z0-9_]+")


def database_name(worktree: Path, repo: str) -> str:
    """Return `wt_<directory name>_<hash of repo and path>`: stable, unique, short.

    The repo is hashed too, so a worktree created where another app's worktree
    was removed doesn't reuse that app's test databases.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", worktree.name.lower()).strip("_")[:30]
    digest = hashlib.sha1(f"{repo}:{worktree}".encode(), usedforsecurity=False)
    return f"wt_{slug or 'x'}_{digest.hexdigest()[:8]}"


def pod_name(name: str) -> str:
    return "test-" + name.replace("_", "-")


def pod_manifest(  # noqa: PLR0913
    app: App,
    image: str,
    valkey_image: str,
    name: str,
    worktree: Path,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = {
        **app.env,
        "DATABASE_URL": DB_URL.format(name=name),
        app.ssl_flag: "True",
        "PYTEST_ADDOPTS": "--no-cov",
        "PYTHONUNBUFFERED": "1",
        **(extra_env or {}),
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name(name),
            "namespace": app.namespace,
            "labels": {LABEL: "true"},
            "annotations": {"ol-local-dev/worktree": str(worktree)},
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": DEADLINE_SECONDS,
            "terminationGracePeriodSeconds": 1,
            "volumes": [{"name": "work", "emptyDir": {}}],
            # A native sidecar (an init container that keeps running): the
            # tests container starts once its startup probe passes.
            "initContainers": [
                {
                    "name": "valkey",
                    "image": valkey_image,
                    "restartPolicy": "Always",
                    "args": ["valkey-server", "--save", "", "--appendonly", "no"],
                    "startupProbe": {
                        "exec": {"command": ["valkey-cli", "ping"]},
                        "periodSeconds": 1,
                        "failureThreshold": 30,
                    },
                    "resources": {
                        "requests": {"cpu": "10m", "memory": "16Mi"},
                        "limits": {"memory": "64Mi"},
                    },
                }
            ],
            "containers": [
                {
                    "name": "tests",
                    "image": image,
                    "command": ["sleep", str(DEADLINE_SECONDS)],
                    "workingDir": "/work",
                    "env": [{"name": k, "value": v} for k, v in env.items()],
                    "volumeMounts": [{"name": "work", "mountPath": "/work"}],
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "512Mi"},
                        "limits": {"memory": app.memory},
                    },
                }
            ],
        },
    }


def _git(*args: str) -> str | None:
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _repo_name() -> str:
    origin = _git("remote", "get-url", "origin")
    if origin:
        return re.split(r"[/:]", origin.removesuffix(".git").rstrip("/"))[-1]
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent.name if common else ""


def _log(message: str) -> None:
    sys.stderr.write(f"test-in-pod: {message}\n")


def _reason(error: Exception) -> str:
    stderr = getattr(error, "stderr", None)
    return stderr.strip() if isinstance(stderr, str) and stderr.strip() else str(error)


def _kubectl(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(  # noqa: S603
        [*KUBECTL, *args],
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _psql(sql: str) -> str:
    return _kubectl(
        *("-n", "local-infra", "exec", "local-pg-1", "--"),
        *("psql", PSQL_URL, "-tAc", sql),
    )


def _sweep(registry: dict[str, str]) -> None:
    """Drop the databases of registered worktrees that no longer exist."""
    for name, path in list(registry.items()):
        if Path(path).exists() or not SAFE_NAME.fullmatch(name):
            continue
        own = re.compile(rf"(test_)?{name}|test_{name}_gw[0-9]+")
        # Interpolated names have matched SAFE_NAME or `own`: [a-z0-9_] only.
        listed = _psql(
            "SELECT datname FROM pg_database "  # noqa: S608
            f"WHERE datname IN ('{name}', 'test_{name}') "
            f"OR datname ~ '^test_{name}_gw[0-9]+$'"
        )
        remaining = 0
        for db in (line for line in listed.splitlines() if own.fullmatch(line)):
            in_use = _psql(
                f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{db}'"  # noqa: S608
            )
            if in_use != "0":
                _log(f"keeping {db}, still in use")
                remaining += 1
                continue
            _psql(f'DROP DATABASE "{db}"')
            _log(f"dropped {db} ({path} is gone)")
        if not remaining:
            del registry[name]


def _create_database(name: str) -> None:
    """Create the database DATABASE_URL names, which the test runner never does.

    pytest-django connects only to `test_<name>`, but code a test runs outside
    it, such as a subprocess that boots Django, connects to `<name>` itself.
    """
    exists = _psql(f"SELECT 1 FROM pg_database WHERE datname = '{name}'")  # noqa: S608
    if not exists:
        _psql(f'CREATE DATABASE "{name}"')


def _register(registry_file: Path, name: str, worktree: Path) -> None:
    """Sweep, create `name`, then record it for `worktree`, holding a lock.

    Runs from different worktrees overlap, and a sweep takes seconds, so the
    lock keeps one run from writing back a registry that lacks another's entry.
    """
    registry_file.parent.mkdir(parents=True, exist_ok=True)
    with registry_file.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = (
            json.loads(registry_file.read_text()) if registry_file.exists() else {}
        )
        try:
            _sweep(registry)
        except (OSError, subprocess.CalledProcessError) as error:
            _log(f"could not sweep old test databases: {_reason(error)}")
        try:
            _create_database(name)
        except (OSError, subprocess.CalledProcessError) as error:
            _log(f"could not create database {name}: {_reason(error)}")
        registry[name] = str(worktree)
        with tempfile.NamedTemporaryFile(
            "w", dir=registry_file.parent, delete=False
        ) as tmp:
            tmp.write(json.dumps(registry, indent=2, sort_keys=True) + "\n")
        Path(tmp.name).replace(registry_file)


def _image(app: App) -> str:
    deployment = json.loads(
        _kubectl("-n", app.namespace, "get", "deployment", app.deployment, "-o", "json")
    )
    containers = deployment["spec"]["template"]["spec"]["containers"]
    for container in containers:
        if container["name"] == app.container:
            return container["image"]
    message = f"deployment/{app.deployment} has no container {app.container}"
    raise LookupError(message)


def _valkey_image() -> str:
    """Return the image local-infra's Valkey runs, which the node already has."""
    return _kubectl(
        *("-n", "local-infra", "get", "statefulset", "valkey"),
        *("-o", "jsonpath={.spec.template.spec.containers[0].image}"),
    )


def _copy_source(worktree: Path, app: App, pod: str) -> None:
    """Stream the worktree's tracked and untracked, non-ignored files into /work."""
    listed = _git("-C", str(worktree), "ls-files", "-z", "-co", "--exclude-standard")
    copy = subprocess.Popen(  # noqa: S603
        [*KUBECTL, "-n", app.namespace, "exec", "-i", pod, *IN_TESTS, *UNTAR],
        stdin=subprocess.PIPE,
    )
    pipe = cast(IO[bytes], copy.stdin)  # set by stdin=PIPE
    with tarfile.open(fileobj=pipe, mode="w|") as tar:
        for path in filter(None, (listed or "").split("\0")):
            # Files deleted from the working tree are still listed as tracked.
            if os.path.lexists(worktree / path):
                tar.add(worktree / path, arcname=path, recursive=False)
    pipe.close()
    if copy.wait():
        raise subprocess.CalledProcessError(copy.returncode, copy.args)


def _raise_exit(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def _run_in_pod(
    app: App,
    manifest: dict[str, Any],
    worktree: Path,
    state: Path,
    pytest_args: list[str],
) -> int:
    pod = manifest["metadata"]["name"]
    ns = ("-n", app.namespace)
    # The caller holds this worktree's lock, so a pod with this name is left
    # over from a run that was killed before it could delete it.
    _kubectl(*ns, "delete", "pod", pod, "--ignore-not-found", "--wait")
    _kubectl(
        *ns,
        *("delete", "pods", "-l", LABEL),
        "--field-selector=status.phase!=Running,status.phase!=Pending",
    )
    try:
        # Held from counting to creating, and pods still starting count, so
        # runs started together can't all get under the limit.
        with (state / "runs.lock").open("w") as runs_lock:
            fcntl.flock(runs_lock, fcntl.LOCK_EX)
            active = [
                line.removeprefix("pod/")
                for line in _kubectl(
                    *("get", "pods", "-A", "-l", LABEL),
                    "--field-selector=status.phase!=Succeeded,status.phase!=Failed",
                    *("-o", "name"),
                ).splitlines()
            ]
            if len(active) >= MAX_RUNS:
                _log(
                    f"{len(active)} test runs are already going "
                    f"({', '.join(active)}); the shared Postgres's defaults fit "
                    "two. Wait for one, or raise postgres_memory_limit and "
                    "postgres_max_connections (local-dev/README.md) and set "
                    "TEST_IN_POD_MAX_RUNS."
                )
                return 1
            _kubectl(*ns, "create", "-f", "-", stdin=json.dumps(manifest))
        _kubectl(*ns, "wait", "--for=condition=Ready", f"pod/{pod}", "--timeout=180s")
        _copy_source(worktree, app, pod)
        run = [*KUBECTL, *ns, "exec", pod, *IN_TESTS, "sh", "-c", POD_SCRIPT, "sh"]
        code = subprocess.run(  # noqa: S603
            [*run, *pytest_args], stdin=subprocess.DEVNULL, check=False
        ).returncode
        if code == SIGKILLED:
            limit = manifest["spec"]["containers"][0]["resources"]["limits"]
            _log(
                "pytest was killed, most likely for going over the pod's "
                f"{limit['memory']} memory limit; run fewer workers (-n)"
            )
    except (KeyboardInterrupt, SystemExit):
        _log(f"interrupted; deleting pod {pod}")
        raise
    else:
        return code
    finally:
        subprocess.run(  # noqa: S603
            [*KUBECTL, *ns, "delete", "pod", pod, "--wait=false", "--ignore-not-found"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            check=False,
        )


def _optional_env(app: App) -> dict[str, str]:
    env: dict[str, str] = {}
    for service, values in app.optional_env.items():
        if _kubectl(
            *("-n", "local-infra", "get", "service", service),
            *("--ignore-not-found", "-o", "name"),
        ):
            env.update(values)
    return env


class Args(NamedTuple):
    overrides: dict[str, str]
    pytest: list[str]


def _run_worktree(repo: str, app: App, worktree: Path, state: Path, args: Args) -> int:
    """Run the worktree's tests; the caller holds the worktree's lock."""
    try:
        image = _image(app)
    except (subprocess.CalledProcessError, LookupError) as error:
        _log(
            f"could not read deployment/{app.deployment} in namespace "
            f"{app.namespace}; is {repo} enabled in Tilt? {_reason(error)}"
        )
        return 1
    # Tilt tags the images it builds from a checkout `tilt-<hash>`. Without a
    # checkout the Deployment runs a published image, which has no test
    # dependencies.
    if ":tilt-" not in image:
        _log(
            f"deployment/{app.deployment} runs the published image {image}; "
            f"check out {repo} next to ol-infrastructure (or under "
            "MITOL_WORKSPACE_ROOT) so Tilt builds its local-dev image"
        )
        return 1
    name = database_name(worktree, repo)
    _register(state / "test-dbs.json", name, worktree)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _raise_exit)
    try:
        extra_env = {**_optional_env(app), **args.overrides}
        manifest = pod_manifest(app, image, _valkey_image(), name, worktree, extra_env)
        return _run_in_pod(app, manifest, worktree, state, args.pytest)
    except subprocess.CalledProcessError as error:
        _log(f"{' '.join(map(str, error.cmd[:6]))} failed: {_reason(error)}")
        return 1
    except KeyboardInterrupt:
        return 130


app = cyclopts.App(help=__doc__)


@app.default
def run(
    *pytest_args: str,
    env: Annotated[tuple[str, ...], cyclopts.Parameter(name="-e")] = (),
) -> int:
    """Run the current worktree's tests in a pod.

    Parameters
    ----------
    pytest_args
        pytest's arguments, after `--`.
    env
        KEY=VALUE to set in the pod, over the script's own; repeatable.
    """
    if bad := [pair for pair in env if "=" not in pair]:
        _log(f"-e takes KEY=VALUE, got {', '.join(bad)}")
        return 2
    args = Args(dict(pair.split("=", 1) for pair in env), list(pytest_args))
    toplevel = _git("rev-parse", "--show-toplevel")
    if not toplevel:
        _log("run this from inside an app worktree")
        return 2
    repo = _repo_name()
    app = APPS.get(repo)
    if not app:
        _log(f"no settings for {repo or 'this repository'}; known: {', '.join(APPS)}")
        return 2
    worktree = Path(toplevel).resolve()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    state = state / "ol-local-dev"
    state.mkdir(parents=True, exist_ok=True)
    # Two runs from one worktree would share a pod name and a test database.
    with (state / f"{database_name(worktree, repo)}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _log(f"another run from {worktree} is in progress")
            return 1
        return _run_worktree(repo, app, worktree, state, args)


def main(argv: list[str]) -> int:
    try:
        code = app(
            argv, exit_on_error=False, print_error=False, result_action="return_value"
        )
    except cyclopts.CycloptsError as error:
        _log(f"{error} pytest's options go after --; see --help.")
        return 2
    # `--help` returns None.
    return code or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
