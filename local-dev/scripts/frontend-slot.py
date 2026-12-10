#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["cyclopts>=4.4.0"]
# ///
"""Serve a mit-learn worktree's frontend at https://wtN.learn.<root domain>.

Run from inside a mit-learn worktree:

    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py serve [--dev]
    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py list
    uv run <ol-infrastructure>/local-dev/scripts/frontend-slot.py stop [wtN | --all]

`serve` claims one of four slots (local-dev/apps/mit-learn/frontend-slots.yaml),
builds the worktree with `next build`, starts the standalone server on the
slot's host port in the background and waits until the slot URL serves this
build. The server gets the environment of the cluster's `mitlearn-nextjs`
Deployment, so it talks to the shared mit-learn backend. `--dev` runs
`next dev` instead of building.

A worktree that holds a slot gets the same one again. When all four are held,
the claim made longest ago is stopped and taken, if it is older than
GRACE_SECONDS; otherwise `serve` fails, naming the holders. Servers keep
running after this script exits, until stopped or evicted.

State lives in ${XDG_STATE_HOME:-~/.local/state}/ol-local-dev/slots/.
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
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

import cyclopts

KUBECTL = ["kubectl", "--context", "local-dev"]
SLOTS = {f"wt{n}": 3100 + n for n in range(1, 5)}
# Long enough that an agent part-way through taking screenshots keeps its slot.
GRACE_SECONDS = 30 * 60
READY_SECONDS = {"build": 120, "dev": 600}
STOP_SECONDS = 10
# The process names a live claim's pid has: this script while it builds, then
# the server it started (`next-server` is what the standalone server.js
# renames itself to).
SERVER_COMMANDS = ("frontend-slot", "server.js", "next dev", "next-server")

app = cyclopts.App(help=__doc__)


@dataclass
class Claim:
    worktree: str
    pid: int
    # The process's start time as ps reports it, so a reused pid is not ours.
    started: str
    claimed_at: float
    build_id: str
    mode: str


class SlotsBusyError(Exception):
    """Every slot is held by a claim younger than the grace period."""

    def __init__(self, claims: dict[str, Claim], now: float) -> None:
        holders = "\n".join(
            f"  {slot}  {claim.worktree}  claimed {_age(now - claim.claimed_at)} ago"
            for slot, claim in sorted(claims.items())
        )
        super().__init__(
            f"all slots were claimed in the last {_age(GRACE_SECONDS)}:\n{holders}\n"
            "Stop one with `stop wtN`, or wait."
        )


class SlotError(Exception):
    """A reason to stop, for the user; main prints it and exits 1."""


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"  # noqa: PLR2004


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


def process_start(pid: int) -> str:
    """Return when the process started, as ps reports it ("" if it is gone)."""
    return subprocess.run(  # noqa: S603
        ["ps", "-o", "lstart=", "-p", str(pid)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        # lstart follows the locale, and a later `list` or `stop` may run
        # under another one than the `serve` that recorded it.
        env={**os.environ, "LC_ALL": "C"},
    ).stdout.strip()


def is_live(claim: Claim) -> bool:
    """Whether the claim's worktree exists and its pid is still our process."""
    if not Path(claim.worktree).exists() or not claim.started:
        return False
    # Without -ww, Linux's ps can cut the command at 80 columns when its output
    # isn't a terminal, dropping the script name from a long command line.
    command = subprocess.run(  # noqa: S603
        ["ps", "-ww", "-o", "command=", "-p", str(claim.pid)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return any(
        name in command for name in SERVER_COMMANDS
    ) and claim.started == process_start(claim.pid)


def dev_command(worktree: Path, bind: str, port: int) -> list[str]:
    """Return the `next dev` command for a slot.

    next dev reads its port from PORT but has no environment variable for the
    address, so it is passed here; without it, it listens on every interface.
    """
    next_bin = str(worktree / "node_modules/.bin/next")
    return [next_bin, "dev", "--hostname", bind, "--port", str(port)]


def pick_slot(
    claims: dict[str, Claim],
    worktree: str,
    now: float,
    live: Callable[[Claim], bool],
) -> tuple[str, Claim | None]:
    """Return the slot to serve `worktree` in, and the live claim to stop first.

    A claim that is still building is never stopped: its build would carry on
    and start a server into a slot someone else holds.
    """
    for slot, claim in claims.items():
        if claim.worktree == worktree:
            if not live(claim):
                return slot, None
            if claim.mode == "building":
                message = f"a serve from {worktree} is still building in {slot}"
                raise SlotError(message)
            return slot, claim
    for slot in SLOTS:
        if slot not in claims or not live(claims[slot]):
            return slot, None
    evictable = [item for item in claims.items() if item[1].mode != "building"]
    if evictable:
        slot, oldest = min(evictable, key=lambda item: item[1].claimed_at)
        if now - oldest.claimed_at >= GRACE_SECONDS:
            return slot, oldest
    raise SlotsBusyError(claims, now)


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


def _load_claims() -> dict[str, Claim]:
    path = _state_dir() / "slots.json"
    if not path.exists():
        return {}
    return {slot: Claim(**c) for slot, c in json.loads(path.read_text()).items()}


def _save_claims(claims: dict[str, Claim]) -> None:
    path = _state_dir() / "slots.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({s: asdict(c) for s, c in claims.items()}, indent=2))
    tmp.replace(path)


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


def _stop(claim: Claim) -> None:
    """Stop a live claim's process group: its server and anything it started."""
    try:
        os.killpg(claim.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + STOP_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(claim.pid, 0)
        # macOS answers EPERM for a group whose only member is an unreaped
        # zombie, which is what a server this process started leaves.
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.2)
    os.killpg(claim.pid, signal.SIGKILL)


def _port_in_use(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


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


def _run_logged(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> None:
    with log.open("a") as out:
        if subprocess.run(  # noqa: S603
            command,
            cwd=cwd,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        ).returncode:
            message = f"`{' '.join(command)}` failed; see {log}"
            raise SlotError(message)


def _build(worktree: Path, build: str, log: Path) -> Path:
    """Run `next build` and assemble the standalone server as Dockerfile.web does."""
    main = worktree / "frontends/main"
    env = {k: v for k, v in os.environ.items() if k != "NEXT_PUBLIC_VERSION"}
    env |= {"NODE_ENV": "production", "NEXT_BUILD_CI": "1", "GIT_REF": build}
    _log(f"building {worktree} as {build} (log: {log})")
    with _locked("build.lock"):
        _run_logged(["yarn", "build"], main, env, log)
    standalone = main / ".next/standalone"
    target = standalone / "frontends/main"
    for source, dest in (
        (main / ".next/static", target / ".next/static"),
        (main / "public", target / "public"),
    ):
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(source, dest)
    return standalone


def _wait_ready(url: str, claim: Claim, ca: Path, log: Path) -> None:
    context = ssl.create_default_context(cafile=str(ca))
    deadline = time.monotonic() + READY_SECONDS[claim.mode]
    last = ""
    while time.monotonic() < deadline:
        if not is_live(claim):
            message = f"the server exited; see {log}"
            raise SlotError(message)
        try:
            with urllib.request.urlopen(url, context=context, timeout=30) as response:  # noqa: S310
                body = response.read().decode(errors="replace")
            if claim.mode == "dev" or claim.build_id in body:
                return
            last = f"{url} does not serve build {claim.build_id}"
        except urllib.error.URLError as error:
            last = f"{url}: {error.reason}"
            if isinstance(error.reason, socket.gaierror):
                host = url.split("/")[2]
                message = f"{host} does not resolve; run local-dev/scripts/setup.sh"
                raise SlotError(message) from error
        time.sleep(1)
    message = f"not ready after {READY_SECONDS[claim.mode]}s: {last}; see {log}"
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
def serve(*, dev: bool = False) -> None:
    """Build this worktree and serve it in a slot (--dev: run `next dev`)."""
    worktree = _worktree()
    if not (worktree / "node_modules/.bin/next").exists():
        message = (
            f"{worktree} has no node_modules; run `yarn install` there first "
            "(or clone the main checkout's with `cp -Rc` when yarn.lock matches)"
        )
        raise SlotError(message, 2)
    deployment, root_domain, ca = _cluster_settings()
    mode = "dev" if dev else "build"
    build = "development" if dev else build_id(worktree)

    with _locked("slots.lock"):
        claims = _load_claims()
        slot, evict = pick_slot(claims, str(worktree), time.time(), is_live)
        if evict:
            _log(f"stopping {evict.worktree} in {slot}")
            _stop(evict)
        if _port_in_use(SLOTS[slot]):
            message = f"port {SLOTS[slot]} ({slot}) is in use by another program"
            raise SlotError(message)
        claim = Claim(
            str(worktree),
            os.getpid(),
            process_start(os.getpid()),
            time.time(),
            build,
            "building",
        )
        claims[slot] = claim
        _save_claims(claims)

    log = _state_dir() / f"{slot}.log"
    log.write_text("")
    # node_modules cloned from another checkout, or left from an older commit,
    # would otherwise run this worktree against other versions.
    _run_logged(["yarn", "install", "--immutable"], worktree, dict(os.environ), log)
    bind = _bind_address()
    env = server_env(deployment, slot, root_domain, bind, ca)
    base = {
        k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ
    }
    if dev:
        command = dev_command(worktree, bind, SLOTS[slot])
        cwd = worktree / "frontends/main"
        env |= {"NODE_ENV": "development"}
    else:
        command, cwd = (
            ["node", "frontends/main/server.js"],
            _build(worktree, build, log),
        )
        env |= {"NODE_ENV": "production"}
    with log.open("a") as out:
        server = subprocess.Popen(  # noqa: S603
            command,
            cwd=cwd,
            env=base | env | {"TZ": "UTC"},
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            # Its own process group, so it outlives this script and `stop`
            # can end it and its children together.
            start_new_session=True,
        )
    claim.pid, claim.started, claim.mode = server.pid, process_start(server.pid), mode
    with _locked("slots.lock"):
        claims = _load_claims()
        claims[slot] = claim
        _save_claims(claims)

    url = f"https://{slot}.learn.{root_domain}/"
    _wait_ready(url, claim, ca, log)
    print(url)  # noqa: T201


@app.command(name="list")
def list_slots() -> None:
    """Show each slot's holder."""
    claims = _load_claims()
    now = time.time()
    for slot, port in SLOTS.items():
        claim = claims.get(slot)
        if claim and is_live(claim):
            age = _age(now - claim.claimed_at)
            print(f"{slot}  :{port}  {claim.mode:5}  {age:>6}  {claim.worktree}")  # noqa: T201
        else:
            print(f"{slot}  :{port}  free")  # noqa: T201


@app.command
def stop(
    slot: Annotated[str | None, cyclopts.Parameter(help="wt1..wt4")] = None,
    *,
    all_slots: Annotated[bool, cyclopts.Parameter(name="--all")] = False,
) -> None:
    """Stop this worktree's server, a slot's, or every slot's (--all)."""
    with _locked("slots.lock"):
        claims = _load_claims()
        if all_slots:
            chosen = list(claims)
        elif slot:
            chosen = [slot] if slot in claims else []
        else:
            worktree = str(_worktree())
            chosen = [s for s, c in claims.items() if c.worktree == worktree]
        for name in chosen:
            claim = claims[name]
            if not is_live(claim):
                del claims[name]
            elif claim.mode == "building":
                _log(f"{name} ({claim.worktree}) is building; stop it once it serves")
            else:
                _stop(claim)
                del claims[name]
                _log(f"stopped {name} ({claim.worktree})")
        _save_claims(claims)


def main(argv: list[str]) -> int:
    try:
        app(argv, exit_on_error=False)
    except SlotError as failure:
        message, *code = failure.args
        _log(message)
        return code[0] if code else 1
    except SlotsBusyError as busy:
        _log(str(busy))
        return 1
    except subprocess.CalledProcessError as error:
        command = " ".join(map(str, error.cmd[:6]))
        _log(f"{command} failed: {(error.stderr or '').strip()}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
