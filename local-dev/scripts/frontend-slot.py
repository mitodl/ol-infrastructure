#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cyclopts>=4.4.0"]
# ///
"""Serve a mit-learn worktree's frontend at https://wtN.learn.<root domain>.

Run from inside a mit-learn worktree:

    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py list
    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py serve wtN
    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py stop wtN

Each slot (local-dev/apps/mit-learn/frontend-slots.yaml) is served by a pod
started from the image and environment of the cluster's `mitlearn-nextjs`
Deployment, so it talks to the shared mit-learn backend. `serve` copies the
worktree into the slot's pod, builds it with `next build`, restarts the
standalone server and prints the slot URL once it serves this build. The pod
stays up after `serve` returns, keeping its build cache for the next `serve`,
until `stop` deletes it.
"""

import fcntl
import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Literal, cast

import cyclopts

KUBECTL = ["kubectl", "--context", "local-dev"]
NAMESPACE = "mit-learn"
SLOTS = ("wt1", "wt2", "wt3", "wt4")
SLOT_LABEL = "ol-local-dev/frontend-slot"
WORKTREE = "ol-local-dev/worktree"
BUILD = "ol-local-dev/build"
SPEC = "ol-local-dev/spec"
APP = "/app"
SERVER = f"{APP}/frontends/main/.next/standalone/frontends/main/server.js"
READY_SECONDS = 120
REQUEST_SECONDS = 30.0
# A cold build peaks at about 5.5 GiB (cgroup memory.peak) and is OOM-killed
# under 5 GiB. The request stays small: a slot only needs the memory while it
# builds, and builds never overlap.
MEMORY_LIMIT = "8Gi"

# The pod's main process: runs the standalone server while a build is in
# place (SERVING exists), so `kubectl logs` shows the server's output.
SERVING = "/tmp/slot-serving"  # noqa: S108
SERVER_PID = "/tmp/slot-server.pid"  # noqa: S108
POD_MAIN = f"""\
trap 'kill "$(cat {SERVER_PID} 2>/dev/null)" 2>/dev/null; exit 0' TERM
while :; do
    if [ -f {SERVING} ]; then
        node {SERVER} &
        echo $! > {SERVER_PID}
        wait $!
    fi
    sleep 1
done
"""
# POD_MAIN checks SERVING once a second, so after removing it, a server it was
# about to start has its pid written within that second.
STOP_SERVER = f"""\
rm -f {SERVING}
sleep 1.2
pid=$(cat {SERVER_PID} 2>/dev/null) || exit 0
kill "$pid" 2>/dev/null || exit 0
waited=0
while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge 50 ]; then kill -9 "$pid" 2>/dev/null; fi
    sleep 0.2
    waited=$((waited + 1))
done
"""
# Empties the directory given as $1 apart from installed dependencies (every
# node_modules, yarn's cache and install state) and Turbopack's build cache.
# The image carries the source it was built from and the pod keeps the last
# worktree's, so a copy that only added files would serve files the worktree
# doesn't have.
CLEAR = """\
set -e
cd "$1"
find . \\( -name node_modules -o -path ./.yarn/cache \\
    -o -path ./frontends/main/.next/cache \\) -prune \\
    -o ! -type d ! -path ./.yarn/install-state.gz -exec rm -f {} +
find . \\( -name node_modules -o -path ./.yarn/cache \\
    -o -path ./frontends/main/.next/cache \\) -prune -o -type d -print \\
    | sort -r | while IFS= read -r dir; do rmdir "$dir" 2>/dev/null || :; done
"""
# Runs "$@" in its own process group and kills the group when stdin closes,
# which is what a `kubectl exec -i` stream does when its caller dies, even
# from SIGKILL. Without it, an interrupted build would keep running in the
# pod, outside the build lock.
#
# The group comes from setsid: `set -m` would do it, but busybox sh turns job
# control off without a tty. Without job control, sh also gives a background
# job /dev/null for stdin, so the watcher reads the caller's stdin through
# fd 3.
TIED = """\
exec 3<&0
setsid "$@" 3<&- &
command=$!
( cat <&3 > /dev/null; kill -s TERM -- "-$command" 2>/dev/null ) > /dev/null 2>&1 &
watcher=$!
set +e
wait "$command"
code=$?
kill "$watcher" 2>/dev/null
exit "$code"
"""
# Assembles the standalone server the way Dockerfile.web's runner stage does.
ASSEMBLE = """\
set -e
cd /app/frontends/main
target=.next/standalone/frontends/main
rm -rf "$target/.next/static" "$target/public"
cp -R .next/static "$target/.next/static"
cp -R public "$target/public"
"""

app = cyclopts.App(help=__doc__)


class SlotError(Exception):
    """A reason to stop, for the user; main prints it and exits 1."""


def _log(message: str) -> None:
    sys.stderr.write(f"frontend-slot: {message}\n")


def _git(worktree: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def build_id(worktree: Path) -> str:
    """Return an ID unique to the worktree and the state of its files.

    It becomes the Next.js build ID (generateBuildId reads GIT_REF), which the
    readiness check looks for in the served page.
    """
    digest = hashlib.sha1(usedforsecurity=False)
    digest.update(str(worktree.resolve()).encode())
    digest.update(_git(worktree, "rev-parse", "HEAD").encode())
    digest.update(_git(worktree, "diff", "HEAD", "--binary").encode())
    untracked = _git(worktree, "ls-files", "-o", "--exclude-standard")
    digest.update(untracked.encode())
    if untracked:
        digest.update(
            subprocess.run(  # noqa: S603
                ["git", "-C", str(worktree), "hash-object", "--stdin-paths"],  # noqa: S607
                input=untracked,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.encode()
        )
    return f"wt-{digest.hexdigest()[:16]}"


def source_files(worktree: Path) -> list[str]:
    """Return the worktree's tracked and untracked, non-ignored files."""
    listed = _git(worktree, "ls-files", "-z", "-co", "--exclude-standard")
    # Files deleted from the working tree are still listed as tracked.
    return [
        path for path in listed.split("\0") if path and os.path.lexists(worktree / path)
    ]


def pod_name(slot: str) -> str:
    return f"mitlearn-frontend-{slot}"


def pod_manifest(
    deployment: dict[str, Any], slot: str, root_domain: str, worktree: Path
) -> dict[str, Any]:
    """Return the slot's pod: the Deployment's image and environment, at the slot."""
    template = deployment["spec"]["template"]["spec"]
    source = template["containers"][0]
    if ":tilt-" not in source["image"]:
        # Without a mit-learn checkout, Tilt runs the published production
        # image, which has neither node_modules nor yarn's cache.
        message = (
            f"deployment/mitlearn-nextjs runs the published image {source['image']}; "
            "slots need the image Tilt builds from a mit-learn checkout"
        )
        raise SlotError(message)
    origin = f"https://{slot}.learn.{root_domain}"
    env = [
        {"name": "NEXT_PUBLIC_ORIGIN", "value": origin}
        if e["name"] == "NEXT_PUBLIC_ORIGIN"
        else e
        for e in source.get("env", [])
        # generateBuildId prefers it over GIT_REF.
        if e["name"] not in {"NEXT_PUBLIC_VERSION", "NODE_ENV", "TZ"}
    ]
    # The image's local-dev stage sets NODE_ENV=development; TZ is what
    # Dockerfile.web's runner stage sets.
    env += [{"name": "NODE_ENV", "value": "production"}, {"name": "TZ", "value": "UTC"}]
    spec = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 5,
        "volumes": template.get("volumes", []),
        "containers": [
            {
                "name": "nextjs",
                "image": source["image"],
                "command": ["sh", "-c", POD_MAIN],
                # The image's WORKDIR is under /app, which CLEAR empties.
                "workingDir": APP,
                "env": env,
                "ports": [{"containerPort": 3000, "name": "http"}],
                "volumeMounts": source.get("volumeMounts", []),
                "resources": {
                    "requests": {"cpu": "100m", "memory": "512Mi"},
                    "limits": {"memory": MEMORY_LIMIT},
                },
            }
        ],
    }
    fingerprint = hashlib.sha1(
        json.dumps(spec, sort_keys=True).encode(), usedforsecurity=False
    ).hexdigest()[:16]
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name(slot),
            "namespace": NAMESPACE,
            "labels": {SLOT_LABEL: slot},
            "annotations": {WORKTREE: str(worktree), SPEC: fingerprint},
        },
        "spec": spec,
    }


def pod_action(
    pod: dict[str, Any] | None, manifest: dict[str, Any]
) -> Literal["create", "reuse", "replace"]:
    """Decide what serve does with a slot's existing pod."""
    if pod is None:
        return "create"
    # A pod being deleted (by `stop`, say) keeps running through its grace
    # period, but no longer holds the slot.
    if "deletionTimestamp" in pod["metadata"]:
        return "replace"
    annotations = pod["metadata"].get("annotations", {})
    wanted = manifest["metadata"]["annotations"]
    if annotations.get(WORKTREE) != wanted[WORKTREE]:
        slot = manifest["metadata"]["labels"][SLOT_LABEL]
        message = (
            f"{slot} serves {annotations.get(WORKTREE)}; pick another slot "
            f"(`list` shows them) or free it with `stop {slot}`"
        )
        raise SlotError(message)
    if annotations.get(SPEC) != wanted[SPEC] or pod["status"].get("phase") != "Running":
        return "replace"
    return "reuse"


def wait_ready(url: str, build: str, context: ssl.SSLContext, seconds: float) -> None:
    """Wait until the URL serves the build."""
    deadline = time.monotonic() + seconds
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(  # noqa: S310
                url, context=context, timeout=REQUEST_SECONDS
            ) as response:
                body = response.read().decode(errors="replace")
            if build in body:
                return
            last = f"{url} does not serve build {build}"
        except urllib.error.URLError as error:
            last = f"{url}: {error.reason}"
            if isinstance(error.reason, socket.gaierror):
                host = url.split("/")[2]
                message = f"{host} does not resolve; run local-dev/scripts/setup.sh"
                raise SlotError(message) from error
        except TimeoutError:
            # urlopen wraps timeouts before the response, not while reading it.
            last = f"{url}: timed out reading the response"
        time.sleep(1)
    message = f"not ready after {seconds:g}s: {last}"
    raise SlotError(message)


def _state_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = state / "ol-local-dev/slots"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def _locked(name: str) -> Generator[None]:
    with (_state_dir() / name).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _kubectl(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(  # noqa: S603
        [*KUBECTL, "-n", NAMESPACE, *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        stdin=None if stdin is not None else subprocess.DEVNULL,
    ).stdout


def _slot_pods() -> list[dict[str, Any]]:
    return json.loads(_kubectl("get", "pods", "-l", SLOT_LABEL, "-o", "json"))["items"]


def _get_pod(slot: str) -> dict[str, Any] | None:
    found = _kubectl(
        "get", "pod", pod_name(slot), "--ignore-not-found", "-o", "json"
    ).strip()
    return json.loads(found) if found else None


def _exec(pod: str, script: str, *args: str) -> None:
    """Run a shell script in the pod, tied to this process (see TIED).

    Its output goes to stderr; stdout carries only the slot URL.
    """
    command = [*KUBECTL, "-n", NAMESPACE, "exec", "-i", pod, "--"]
    tied = subprocess.Popen(  # noqa: S603
        [*command, "sh", "-c", TIED, "sh", "sh", "-c", script, "sh", *args],
        stdin=subprocess.PIPE,
        stdout=sys.stderr,
    )
    try:
        code = tied.wait()
    finally:
        # Closing stdin stops the command in the pod if it is still running.
        cast(IO[bytes], tied.stdin).close()
        tied.wait()
    if code:
        message = f"`{script.splitlines()[-1].strip()}` failed in {pod} ({code})"
        raise SlotError(message)


def _copy(worktree: Path, pod: str) -> None:
    """Stream the worktree's files into the pod's /app."""
    copy = subprocess.Popen(  # noqa: S603
        [*KUBECTL, "-n", NAMESPACE, "exec", "-i", pod, "--", "tar", "-x", "-C", APP],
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


def _worktree() -> Path:
    toplevel = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if (
        not toplevel
        or re.split(r"[/:]", origin.removesuffix(".git"))[-1] != "mit-learn"
    ):
        message = "run this from inside a mit-learn worktree"
        raise SlotError(message, 2)
    return Path(toplevel).resolve()


def _local_ca() -> Path:
    """Return local-dev's root CA, which setup.sh keeps per user."""
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    ca = data_home / "ol-local-dev/ca/rootCA.pem"
    if not ca.exists():
        message = f"{ca} does not exist; run local-dev/scripts/setup.sh"
        raise SlotError(message)
    return ca


def _cluster_settings() -> tuple[dict[str, Any], str]:
    """Return the mitlearn-nextjs Deployment and the root domain.

    Fails when the slot hosts don't resolve, before anything is copied.
    """
    deployment = json.loads(
        _kubectl("get", "deployment", "mitlearn-nextjs", "-o", "json")
    )
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    origin = next(
        e["value"] for e in container["env"] if e["name"] == "NEXT_PUBLIC_ORIGIN"
    )
    root_domain = origin.split("://")[1].removeprefix("learn.")
    try:
        socket.getaddrinfo(f"wt1.learn.{root_domain}", 443)
    except socket.gaierror as error:
        message = (
            f"wt1.learn.{root_domain} does not resolve; run "
            "local-dev/scripts/setup.sh to add the slots to /etc/hosts"
        )
        raise SlotError(message) from error
    return deployment, root_domain


def _start_pod(manifest: dict[str, Any], action: str) -> None:
    name = manifest["metadata"]["name"]
    if action == "replace":
        _log(f"replacing {name}")
        _kubectl("delete", "pod", name, "--ignore-not-found", "--wait=true")
    if action in {"create", "replace"}:
        _kubectl("apply", "-f", "-", stdin=json.dumps(manifest))
    _kubectl("wait", "--for=condition=Ready", f"pod/{name}", "--timeout=120s")


@app.command
def serve(slot: Literal["wt1", "wt2", "wt3", "wt4"]) -> None:
    """Build this worktree in the slot's pod and serve it there."""
    worktree = _worktree()
    ca = _local_ca()
    deployment, root_domain = _cluster_settings()
    manifest = pod_manifest(deployment, slot, root_domain, worktree)
    pod = pod_name(slot)
    url = f"https://{slot}.learn.{root_domain}/"
    build = build_id(worktree)
    # A second serve of the slot waits here, then sees who holds it, instead of
    # emptying /app under this one's build or creating the pod alongside it.
    with _locked(f"{slot}.lock"):
        _start_pod(manifest, pod_action(_get_pod(slot), manifest))
        # Until this build serves, `list` says the slot isn't built.
        _kubectl("annotate", "pod", pod, f"{BUILD}-")
        _log(f"copying {worktree} into {pod}")
        _exec(pod, STOP_SERVER)
        _exec(pod, CLEAR, APP)
        _copy(worktree, pod)
        _exec(pod, f"cd {APP} && yarn install --immutable")
        with _locked("build.lock"):
            _log(f"building {worktree} as {build}")
            # One static-generation worker: Next otherwise starts one per core
            # less one (os.cpus() sees the node's cores, not the pod's), and
            # each adds about 270 MB. CIRCLE_NODE_TOTAL is the only setting for
            # it outside next.config.js.
            _exec(
                pod,
                f"cd {APP}/frontends/main && "
                f"env NEXT_BUILD_CI=1 CIRCLE_NODE_TOTAL=2 GIT_REF={build} yarn build",
            )
        _exec(pod, f"{ASSEMBLE}touch {SERVING}")
        context = ssl.create_default_context(cafile=str(ca))
        wait_ready(url, build, context, READY_SECONDS)
        _kubectl("annotate", "pod", pod, "--overwrite", f"{BUILD}={build}")
    _log(
        f"serving; `kubectl {' '.join(KUBECTL[1:])} -n {NAMESPACE} logs {pod}` shows it"
    )
    print(url, flush=True)  # noqa: T201


@app.command
def stop(slot: Literal["wt1", "wt2", "wt3", "wt4"]) -> None:
    """Delete the slot's pod, and with it its build cache."""
    _kubectl("delete", "pod", pod_name(slot), "--ignore-not-found", "--wait=false")


@app.command(name="list")
def list_slots() -> None:
    """Show which worktree each slot serves."""
    held = {pod["metadata"]["labels"][SLOT_LABEL]: pod for pod in _slot_pods()}
    for slot in SLOTS:
        pod = held.get(slot)
        if pod is None:
            print(f"{slot}  free")  # noqa: T201
            continue
        annotations = pod["metadata"].get("annotations", {})
        build = annotations.get(BUILD, "not built")
        phase = pod["status"].get("phase")
        print(f"{slot}  {annotations.get(WORKTREE)}  {build}  {phase}")  # noqa: T201


def main(argv: list[str]) -> int:
    try:
        app(argv, exit_on_error=False)
    except SlotError as failure:
        message, *code = failure.args
        _log(message)
        return code[0] if code else 1
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as error:
        command = " ".join(map(str, error.cmd[:8]))
        _log(f"{command} failed: {(error.stderr or '').strip()}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
