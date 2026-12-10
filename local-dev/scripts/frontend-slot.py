#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cyclopts>=4.4.0"]
# ///
"""Serve a mit-learn worktree's frontend at https://wtN.learn.<root domain>.

Run from inside a mit-learn worktree:

    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py list
    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py serve wtN [--dev]

`list` shows which of the four slots (local-dev/apps/mit-learn/frontend-slots.yaml)
are free. `serve` builds the worktree with `next build`, starts the standalone
server on the slot's host port and prints the slot URL once it serves this
build. The server gets the environment of the cluster's `mitlearn-nextjs`
Deployment, so it talks to the shared mit-learn backend. `--dev` runs
`next dev` instead of building. The server runs until `serve` is stopped.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import cyclopts

KUBECTL = ["kubectl", "--context", "local-dev"]
SLOTS = {f"wt{n}": 3100 + n for n in range(1, 5)}
READY_SECONDS = {"build": 120, "dev": 600}
STOP_SECONDS = 10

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


def dev_command(worktree: Path, bind: str, port: int) -> list[str]:
    """Return the `next dev` command for a slot.

    next dev reads its port from PORT but has no environment variable for the
    address, so it is passed here; without it, it listens on every interface.
    """
    next_bin = str(worktree / "node_modules/.bin/next")
    return [next_bin, "dev", "--hostname", bind, "--port", str(port)]


def server_env(
    deployment: dict[str, Any], slot: str, root_domain: str, bind: str, ca: Path
) -> dict[str, str]:
    """Return the Deployment's environment, pointed at the slot."""
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container.get("env", []) if "value" in e}
    # generateBuildId prefers it over GIT_REF.
    env.pop("NEXT_PUBLIC_VERSION", None)
    return env | {
        "NEXT_PUBLIC_ORIGIN": f"https://{slot}.learn.{root_domain}",
        "PORT": str(SLOTS[slot]),
        "HOSTNAME": bind,
        "NODE_EXTRA_CA_CERTS": str(ca),
    }


def _state_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = state / "ol-local-dev/slots"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def _locked(name: str) -> Iterator[None]:
    with (_state_dir() / name).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _kubectl_json(*args: str) -> dict[str, Any]:
    out = subprocess.run(  # noqa: S603
        [*KUBECTL, *args, "-o", "json"],
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    ).stdout
    return json.loads(out)


def _bind_address() -> str:
    """Return the address a slot server listens on, which APISIX must reach.

    On macOS, OrbStack and Docker Desktop forward host.k3d.internal to the
    Mac's loopback, so the server stays off the network. On Linux it is the
    Docker host-gateway address the core stack gives host.k3d.internal.
    """
    if sys.platform == "darwin":
        return "127.0.0.1"
    configmap = _kubectl_json("-n", "kube-system", "get", "configmap", "coredns-custom")
    found = re.search(r"IN A ([0-9.]+)", configmap["data"].get("hostk3d.server", ""))
    if not found:
        message = "kube-system/coredns-custom has no host.k3d.internal address"
        raise SlotError(message)
    return found.group(1)


def _in_use(bind: str, port: int) -> bool:
    """Whether something listens on the port at the address a slot server uses."""
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((bind, port)) == 0


def _check_free(slot: str, bind: str) -> None:
    if _in_use(bind, SLOTS[slot]):
        message = f"{slot} (port {SLOTS[slot]}) is in use; `list` shows the free slots"
        raise SlotError(message)


def _exit_on_signals() -> None:
    """Make SIGTERM and SIGHUP exit like Ctrl-C does, running cleanup."""

    def leave(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, leave)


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
    git_dirs = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    if git_dirs[0] == git_dirs[1]:
        # Tilt builds and serves the main checkout, and a yarn install there
        # can restart what it serves.
        message = f"{toplevel} is the main checkout; run this from a worktree"
        raise SlotError(message, 2)
    return Path(toplevel).resolve()


def _run(command: list[str], cwd: Path, env: dict[str, str]) -> None:
    if subprocess.run(  # noqa: S603
        command,
        cwd=cwd,
        env=env,
        # stdout carries only the slot URL.
        stdout=sys.stderr,
        stdin=subprocess.DEVNULL,
        check=False,
    ).returncode:
        message = f"`{' '.join(command)}` failed"
        raise SlotError(message)


def _build(worktree: Path, build: str) -> Path:
    """Run `next build` and assemble the standalone server as Dockerfile.web does."""
    main = worktree / "frontends/main"
    env = {k: v for k, v in os.environ.items() if k != "NEXT_PUBLIC_VERSION"}
    env |= {"NODE_ENV": "production", "NEXT_BUILD_CI": "1", "GIT_REF": build}
    _log(f"building {worktree} as {build}")
    with _locked("build.lock"):
        _run(["yarn", "build"], main, env)
    standalone = main / ".next/standalone"
    target = standalone / "frontends/main"
    for source, dest in (
        (main / ".next/static", target / ".next/static"),
        (main / "public", target / "public"),
    ):
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(source, dest)
    return standalone


def _wait_ready(
    url: str,
    build: str | None,
    context: ssl.SSLContext,
    server: subprocess.Popen[bytes],
) -> None:
    """Wait until the URL serves the build (any page, for `next dev`)."""
    seconds = READY_SECONDS["dev" if build is None else "build"]
    deadline = time.monotonic() + seconds
    last = ""
    while time.monotonic() < deadline:
        if (code := server.poll()) is not None:
            message = f"the server exited with {code}"
            raise SlotError(message)
        try:
            with urllib.request.urlopen(url, context=context, timeout=30) as response:  # noqa: S310
                body = response.read().decode(errors="replace")
            if build is None or build in body:
                return
            last = f"{url} does not serve build {build}"
        except urllib.error.URLError as error:
            last = f"{url}: {error.reason}"
            if isinstance(error.reason, socket.gaierror):
                host = url.split("/")[2]
                message = f"{host} does not resolve; run local-dev/scripts/setup.sh"
                raise SlotError(message) from error
        time.sleep(1)
    message = f"not ready after {seconds}s: {last}"
    raise SlotError(message)


def _serve(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    ready: Callable[[subprocess.Popen[bytes]], None],
) -> None:
    """Run the server until it exits or this script is stopped."""
    # In this script's process group, so Ctrl-C reaches it too. next dev kills
    # its own child when it gets SIGTERM.
    server = subprocess.Popen(  # noqa: S603
        command, cwd=cwd, env=env, stdout=sys.stderr, stdin=subprocess.DEVNULL
    )
    try:
        ready(server)
        _log("serving until stopped (Ctrl-C)")
        code = server.wait()
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(STOP_SECONDS)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
    message = f"the server exited with {code}"
    raise SlotError(message)


def _cluster_settings() -> tuple[dict[str, Any], str, Path]:
    """Return the mitlearn-nextjs Deployment, the root domain and the local CA.

    Fails when the slot hosts don't resolve, before anything is built.
    """
    deployment = _kubectl_json(
        "-n", "mit-learn", "get", "deployment", "mitlearn-nextjs"
    )
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    origin = next(
        e["value"] for e in container["env"] if e["name"] == "NEXT_PUBLIC_ORIGIN"
    )
    root_domain = origin.split("://")[1].removeprefix("learn.")
    ca = (
        Path(
            subprocess.run(
                ["mkcert", "-CAROOT"],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
        / "rootCA.pem"
    )
    try:
        socket.getaddrinfo(f"wt1.learn.{root_domain}", 443)
    except socket.gaierror as error:
        message = (
            f"wt1.learn.{root_domain} does not resolve; run "
            "local-dev/scripts/setup.sh to add the slots to /etc/hosts"
        )
        raise SlotError(message) from error
    return deployment, root_domain, ca


@app.command
def serve(slot: Literal["wt1", "wt2", "wt3", "wt4"], *, dev: bool = False) -> None:
    """Build this worktree and serve it in a slot until stopped (--dev: `next dev`)."""
    _exit_on_signals()
    worktree = _worktree()
    if not (worktree / "node_modules/.bin/next").exists():
        message = (
            f"{worktree} has no node_modules; run `yarn install` there first "
            "(or clone the main checkout's with `cp -Rc` when yarn.lock matches)"
        )
        raise SlotError(message, 2)
    deployment, root_domain, ca = _cluster_settings()
    bind = _bind_address()
    _check_free(slot, bind)

    # node_modules cloned from another checkout, or left from an older commit,
    # would otherwise run this worktree against other versions.
    _run(["yarn", "install", "--immutable"], worktree, dict(os.environ))
    env = server_env(deployment, slot, root_domain, bind, ca)
    base = {
        k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ
    }
    build: str | None
    if dev:
        build = None
        command = dev_command(worktree, bind, SLOTS[slot])
        cwd = worktree / "frontends/main"
        env |= {"NODE_ENV": "development"}
    else:
        build = build_id(worktree)
        command, cwd = ["node", "frontends/main/server.js"], _build(worktree, build)
        env |= {"NODE_ENV": "production"}
    url = f"https://{slot}.learn.{root_domain}/"

    def ready(server: subprocess.Popen[bytes]) -> None:
        _wait_ready(url, build, ssl.create_default_context(cafile=str(ca)), server)
        print(url, flush=True)  # noqa: T201

    # Another serve may have started in the slot while this one built.
    _check_free(slot, bind)
    _serve(command, cwd, base | env | {"TZ": "UTC"}, ready)


@app.command(name="list")
def list_slots() -> None:
    """Show which slots are free."""
    bind = _bind_address()
    for slot, port in SLOTS.items():
        print(f"{slot}  :{port}  {'in use' if _in_use(bind, port) else 'free'}")  # noqa: T201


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
        command = " ".join(map(str, error.cmd[:6]))
        _log(f"{command} failed: {(error.stderr or '').strip()}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
