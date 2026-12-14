"""Rebuild every cluster graph at a new storage root, in-cluster, in one pod.

omnigraph storage is strict-single-version: a binary serves exactly one
internal-schema, and the gate is enforced in both directions including
read-only opens. `omnigraph upgrade` converts a standalone store in place but
refuses a cluster-managed root, which is what every deployed graph is. So a
release that bumps the format cannot be rolled out — every graph has to be
exported by the OLD binary and reloaded by the NEW one, at a DIFFERENT root,
with the old root left byte-for-byte intact as the rollback.

``docs/omnigraph-storage-format-upgrade-runbook.md`` is the procedure this
automates, and it stays the reference for everything around it — pausing the
Concourse pipeline, scaling the Deployment down, the cutover, retiring the old
root. This script is steps 2, 3, 4 and 6 of that runbook: baseline, export,
rebuild, verify. Before any of them it waits for every direct writer of the
graphs to be suspended and idle and for both servers (omnigraph-server and
witan-server) to be gone (``wait_for_writers``), because nothing else in the
Job can stop one writing through the export.

THE 0.18 SHAPE. omnigraph 0.18 serves and writes a cluster graph only from a
v5 ledger, which only a fresh bootstrap creates, and refuses every access to
the v2 ledger our older roots carry. So the OLD binary (0.17.1) does every read
of the old root, and the NEW one never opens it. The rebuild is:

1. ``bootstrap``: one direct ``cluster apply`` on the empty new root. It
   writes the v5 ledger, creates each graph at ``graphs/<id>.<ULID>.omni`` and
   releases its admission lock when it settles.
2. ``loopback_server``: a 0.18 ``omnigraph-server`` on 127.0.0.1 inside this
   pod, booted from the rebuild config, with a bearer token minted for this
   run. Every load goes through it (``POST /graphs/{id}/load/ndjson``), and so
   does the index build (a served ``optimize`` operation). A server takes
   admission once and claims ``main`` itself, so no direct write keeps a lock
   and no step needs ``branch_claim``, which our policy bundles do not grant:
   a direct ``optimize --claim`` as the migration actor is denied by them.
3. ``verify``, once the server has stopped and released its lock.

THE NEW ROOT IS LEFT UNLOCKED. The bootstrap apply and a clean server stop both
release admission, and the Job checks ``cluster status`` for a held lock after
each: a lock left behind would refuse the server's first boot on the new root.

WHY IN ONE POD. The runbook runs two ``kubectl run`` pods and moves every
export through the operator's workstation with ``kubectl exec ... > file``,
because a hand-started pod carries only one image. That transfer is the slowest
part of the migration and the only step that can fail *silently*: a truncated
``kubectl exec`` redirect yields a short JSONL file, and ``load`` then reports
success over the top of it. Here an initContainer on the OLD image copies its
binary into a shared volume, so one pod holds both binaries and every byte
moves S3 -> pod -> S3 without a laptop in the path.

WHAT IT DELIBERATELY DOES NOT DO. It never repoints the live cluster. That is
``omnigraph:storage_prefix``, a Pulumi config value, and this pod has no
business holding Pulumi credentials; patching the ConfigMap instead would make
it the second writer of a path Pulumi owns, which is the failure mode
``sync_actor_tokens.py`` exists to avoid on the token map. The script verifies
and stops, leaving a machine-readable verdict for whatever drives the cutover.

A graph's export is deleted once its loads succeed, to keep peak disk at one
copy of every export; a fingerprint of every row stays behind for the row
check. Nothing here writes to the old root.
"""

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

# `s3://<bucket>/fmt<N>`, where N is the NEW internal-schema number. Anchored
# and digit-only on purpose: `<` and `>` are legal in S3 object keys, so an
# unsubstituted `fmt<N>` copied out of the runbook would otherwise become a
# real prefix, and the rebuild would land somewhere nobody is looking with
# `load` reporting success on top of it.
NEW_ROOT_RE = re.compile(r"^s3://[a-z0-9.-]+/fmt[0-9]+$")

# Where `cluster apply` on the new root writes its ledger, read back to check
# it is the version 0.18 serves. 0.18 refuses a v1 to v4 ledger on every
# access, so a bootstrap that wrote anything older would fail the server's
# first boot rather than this Job.
LEDGER_KEY = "__cluster/state.json"
MIN_LEDGER_VERSION = 5

VERDICT_PATH = Path("/tmp/migration-verdict.json")  # noqa: S108

# The verdict's two durable copies. Loki splits a multi-line record into one
# entry per line, and kept only the header of the Production fmt9 verdict
# (2026-09-16), so the log copy is one compact line behind a marker that can
# be grepped for. The S3 copy is what `bin/omnigraph-cutover-pr` reads; the
# pod, its emptyDir and eventually its logs are all gone by the time anyone
# cuts over from an older run.
VERDICT_LOG_MARKER = "MIGRATION_VERDICT_JSON"
VERDICT_KEY_TEMPLATE = "migrations/{prefix}/verdict.json"

# omnigraph >= 0.9 refuses a keyed write staging more than this many rows in
# one table, engine-side, on local stores as well as served ones. `--mode
# overwrite` is exempt, but this loads with `merge` (see `rebuild`).
KEYED_ROW_CAP = 8192
# Rows per batch, under the cap with headroom — the cap belongs to a binary
# this script does not control, and the cost of headroom is one extra commit.
LOAD_ROW_BATCH = 8000
# omnigraph 0.13 also refuses a keyed write whose parsed rows for one table
# exceed this many bytes ("resource limit exceeded for keyed parsed entity
# bytes ... limit 33554432", measured on 0.13.0 with 32 rows of 1 MiB).
KEYED_BYTE_CAP = 32 * 1024 * 1024
# JSONL bytes per batch. The cap counts parsed values, not JSONL text: the
# measurement above came to exactly the string bytes loaded, and how other
# types are counted is not measured. So this is half the cap, and counts every
# table's rows together.
LOAD_BYTE_BATCH = KEYED_BYTE_CAP // 2

# The loopback server the loads and the index build go through. Bound to
# 127.0.0.1 on a free port, so nothing outside this pod can reach it, and
# authenticated with a token minted for this run and written only to the
# pod's own disk.
LOOPBACK_HOST = "127.0.0.1"
# A cold boot opens every graph from S3 before it reports ready. CI's 29 empty
# graphs opened in well under a minute locally; this is headroom, not a
# measurement of S3.
LOOPBACK_START_SECONDS = 600
# How long the loopback server gets to drain and release admission on SIGTERM
# before the Job gives up on it. Its own default grace is 25s.
LOOPBACK_STOP_SECONDS = 120
LOOPBACK_LOG = Path("/tmp/loopback-server.log")  # noqa: S108
# The HTTP contract 0.18 speaks (`omnigraph version --json` reports
# `http_contract: 0.14`). Sent on every request, so a server that speaks
# another refuses before doing anything.
HTTP_API_CONTRACT = "0.14"
# One load request can carry a whole 16 MiB batch, and the server answers only
# once it has committed it.
LOAD_TIMEOUT_SECONDS = 900
# A served optimize answers 202 once accepted; the Job polls its record until
# it reaches a terminal state.
OPTIMIZE_POLL_SECONDS = 2
OPTIMIZE_DEADLINE_SECONDS = 3600
OPTIMIZE_TERMINAL_STATES = frozenset(
    {"succeeded", "failed", "cancelled", "interrupted", "unsettled"}
)
# Index states that are not a fault. `unsupported` is a schema fact: council's
# `@index` on edge properties such as `Supersedes.confidence` reports it.
INDEX_OK_STATES = frozenset({"current", "unsupported"})

# The BM25 stem pairs on council, from the Lance 11 cutover's check: each
# pair must return the same top-5 slugs, and each query must return rows.
# Slugs are compared, never hit counts. `slug asc` breaks score ties so equal
# scores cannot reorder between the two queries of a pair.
BM25_GRAPH = "council"
BM25_PAIRS = (("cluster", "clusters"), ("write", "writes"), ("migration", "migrations"))
BM25_QUERY = (
    "query stem_pair($q: String) { match { $m: Memory search($m.content, $q) } "
    "return { $m.slug } order { bm25($m.content, $q) desc, $m.slug asc } limit 5 }"
)

# Which actor loads a graph, by the schema file cluster.yaml declares it with
# (see load_actor). The index build runs as OMNIGRAPH_MIGRATION_ACTOR
# (svc-witan-admin), whom every bundle grants `maintain`.
LOAD_ACTORS = {
    "schema.pg": "svc-witan-admin",
    "code-schema.pg": "svc-witan-ci",
    "bridge-schema.pg": "svc-witan-ci",
}

# Examples of each kind of row difference kept in the verdict. The counts are
# complete; the examples are for whoever reads a failed verdict.
ROW_DIFF_EXAMPLES = 5

# The in-cluster API, read with the pod's own ServiceAccount token. Only for
# the writer pre-flight, and only read verbs: the Roles this runs under grant
# get/list on cronjobs and jobs, get on deployments and list on pods, and
# nothing else (storage_migration.py).
K8sObject = dict[str, Any]
K8S_API = "https://kubernetes.default.svc"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")

# How long the pre-flight waits for the graph writers to go quiet before it
# gives up. The longest of them is the CI indexer, whose own deadline is three
# hours, but a run that long means a cold index, and holding an outage open for
# it is the wrong trade: fail, and let the operator re-create the Job. Thirty
# minutes also covers the gap between arming the omnigraph stack and the witan
# deploy that suspends its two CronJobs.
WRITER_WAIT_SECONDS = 30 * 60
WRITER_POLL_SECONDS = 15

LOG = logging.getLogger("migrate-storage-format")

# One graph's verification record: an `ok` flag, the before/after per-table
# counts, and the two difference lists. Heterogeneous by nature, so the
# values are `object` rather than a lie about them all being one type.
GraphReport = dict[str, object]


def env(name: str, default: str | None = None) -> str:
    """Read a required environment variable, or exit naming it."""
    value = os.environ.get(name, default)
    if not value:
        sys.exit(f"{name} is required")
    return value


def run(
    argv: list[str], *, stdout_path: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run an omnigraph command, streaming a large stdout straight to disk.

    ``stdout_path`` matters for ``export``: a repo-scale graph's JSONL is not
    something to hold in memory and write out again, and the point of this
    script is that the bytes never take a detour. That branch runs in binary
    mode (no ``text=True``) because the bytes go to a file untouched, so the
    two branches are decoded separately and only the normalised result is
    returned.
    """
    printable = " ".join(argv)
    LOG.info("    $ %s", printable)
    if stdout_path is not None:
        with stdout_path.open("wb") as fh:
            streamed = subprocess.run(  # noqa: S603
                argv, stdout=fh, stderr=subprocess.PIPE, check=False
            )
        returncode = streamed.returncode
        stderr, stdout = streamed.stderr.decode(errors="replace"), ""
    else:
        captured = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, check=False
        )
        returncode = captured.returncode
        stderr, stdout = captured.stderr, captured.stdout
    if check and returncode != 0:
        # BOTH streams. omnigraph does not put every diagnostic on stderr —
        # `cluster validate` failed with its reason on stdout, and a message
        # that printed only stderr reported an exit code and nothing else,
        # from inside a pod whose filesystem is gone once it exits.
        sys.exit(
            f"!!! command failed ({returncode}): {printable}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
        )
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def parse_writer_cronjobs(spec: str) -> list[tuple[str, str]]:
    """Parse ``OMNIGRAPH_WRITER_CRONJOBS``: whitespace-separated ``<ns>/<name>``."""
    writers = []
    for item in spec.split():
        namespace, sep, name = item.partition("/")
        if not sep or not namespace or not name or "/" in name:
            sys.exit(f"!!! writer {item!r} is not <namespace>/<cronjob>")
        writers.append((namespace, name))
    return writers


def parse_server_deployments(spec: str) -> list[tuple[str, str]]:
    """Parse ``OMNIGRAPH_SERVER_DEPLOYMENTS``: whitespace-separated ``<ns>/<name>``.

    Both servers, omnigraph-server and witan-server. witan-server left running
    against a stopped omnigraph retries each write for minutes and then fails
    it, so it has to be at zero for the client journals to hold task writes,
    and the Job does not export until it is.
    """
    servers = []
    for item in spec.split():
        namespace, sep, name = item.partition("/")
        if not sep or not namespace or not name or "/" in name:
            sys.exit(f"!!! server {item!r} is not <namespace>/<deployment>")
        servers.append((namespace, name))
    if not servers:
        sys.exit("!!! OMNIGRAPH_SERVER_DEPLOYMENTS names no server")
    return servers


def server_blockers(
    namespace: str, name: str, get: Callable[[str], K8sObject | None]
) -> list[str]:
    """Say why the server Deployment ``namespace/name`` could still write, if it can.

    Arming the migration sets ``replicas: 0``, but the pod it had keeps
    committing for up to its termination grace, and Pulumi does not reconcile
    ``replicas`` after writing it, so something else can scale it back up. So
    both are read: the declared count, and the pods behind the Deployment's
    own selector. A pod counts as live unless its phase is ``Failed`` or
    ``Succeeded``, which is when its containers have exited; a Terminating pod
    is still ``Running``, and ``Unknown`` (a lost node) is not proof of exit.

    An absent Deployment IS a blocker, unlike an absent writer CronJob: the
    server exists in every environment, so not finding it means this was
    pointed at the wrong name and has checked nothing.
    """
    path = f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"
    deployment = get(path)
    if deployment is None:
        return [f"deployment {namespace}/{name} not found"]
    blockers = []
    replicas = deployment["spec"].get("replicas", 1)
    if replicas:
        blockers.append(f"deployment {namespace}/{name} declares {replicas} replica(s)")
    labels = deployment["spec"]["selector"]["matchLabels"]
    selector = urllib.parse.quote(
        ",".join(f"{key}={value}" for key, value in sorted(labels.items()))
    )
    pods = get(f"/api/v1/namespaces/{namespace}/pods?labelSelector={selector}") or {}
    blockers.extend(
        f"pod {namespace}/{pod['metadata']['name']} is {pod['status'].get('phase')}"
        for pod in pods.get("items", [])
        if pod["status"].get("phase") not in {"Failed", "Succeeded"}
    )
    return blockers


def writer_blockers(
    namespace: str, name: str, cronjob: K8sObject | None, jobs: list[K8sObject]
) -> list[str]:
    """Say why the writer CronJob ``namespace/name`` could still write, if it can.

    Two conditions, and both are needed. ``spec.suspend`` stops the NEXT
    schedule, not a Job already running, so a writer created a minute before
    the freeze keeps writing through the export. And a CronJob with no running
    Job can still start one at its next tick unless it is suspended.

    A Job blocks until it carries a terminal ``Complete`` or ``Failed``
    condition. ``.status.active`` alone is not enough: a Job the CronJob
    created just before suspension has ``status: {}`` until the Job controller
    reconciles it, and would start writing after the pre-flight cleared. Both
    terminal conditions count as finished because waiting for ``Complete``
    alone blocks on long-dead FAILED Jobs (CI carries indexer failures over a
    month old).

    An absent CronJob is not a blocker: the CI indexer is not declared at all in
    an environment with no managed repos.
    """
    if cronjob is None:
        return []
    blockers = []
    if not cronjob.get("spec", {}).get("suspend", False):
        blockers.append(f"cronjob {namespace}/{name} is not suspended")
    for job in jobs:
        owners = job["metadata"].get("ownerReferences", [])
        if not any(o["kind"] == "CronJob" and o["name"] == name for o in owners):
            continue
        status = job.get("status", {})
        if job_finished(status):
            continue
        job_name = f"{namespace}/{job['metadata']['name']}"
        active = status.get("active", 0)
        if active:
            blockers.append(f"job {job_name} has {active} active pod(s)")
        else:
            blockers.append(f"job {job_name} has not finished")
    return blockers


def job_finished(status: K8sObject) -> bool:
    """Whether a Job's status carries a terminal ``Complete``/``Failed`` condition."""
    return any(
        c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
        for c in status.get("conditions", [])
    )


def k8s_get(path: str) -> K8sObject | None:
    """GET ``path`` from the in-cluster API; ``None`` on a 404."""
    token = (SA_DIR / "token").read_text().strip()
    context = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))
    request = urllib.request.Request(  # noqa: S310
        f"{K8S_API}{path}", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(request, context=context, timeout=30) as resp:  # noqa: S310
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # noqa: PLR2004
            return None
        raise


def current_writer_blockers(
    writers: list[tuple[str, str]],
    servers: list[tuple[str, str]],
    get: Callable[[str], K8sObject | None],
) -> list[str]:
    """Collect every writer's blockers, listing each namespace's Jobs once."""
    jobs_by_namespace: dict[str, list[K8sObject]] = {}
    blockers = [b for server in servers for b in server_blockers(*server, get)]
    for namespace, name in writers:
        if namespace not in jobs_by_namespace:
            listed = get(f"/apis/batch/v1/namespaces/{namespace}/jobs")
            jobs_by_namespace[namespace] = (listed or {}).get("items", [])
        cronjob = get(f"/apis/batch/v1/namespaces/{namespace}/cronjobs/{name}")
        blockers.extend(
            writer_blockers(namespace, name, cronjob, jobs_by_namespace[namespace])
        )
    return blockers


def wait_for_writers(  # noqa: PLR0913
    writers: list[tuple[str, str]],
    servers: list[tuple[str, str]],
    *,
    get: Callable[[str], K8sObject | None] = k8s_get,
    wait_seconds: float = WRITER_WAIT_SECONDS,
    poll_seconds: float = WRITER_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Block until no graph writer can write, or exit naming the ones that can.

    Runs before the baseline, so waiting costs nothing but outage time and
    giving up leaves both roots exactly as they were.
    """
    deadline = clock() + wait_seconds
    while True:
        # An API error is one more reason to wait, not a reason to fail: the
        # Job has no retries, and a blip mid-poll would otherwise end the
        # migration before it started. It still ends it at the deadline.
        try:
            blockers = current_writer_blockers(writers, servers, get)
        except (OSError, urllib.error.URLError) as exc:
            blockers = [f"kubernetes API read failed: {exc}"]
        if not blockers:
            LOG.info(
                "writer pre-flight clear: %s",
                ", ".join(f"{ns}/{name}" for ns, name in [*servers, *writers]),
            )
            return
        if clock() >= deadline:
            sys.exit(
                "!!! graph writers still able to write after "
                f"{wait_seconds:.0f}s, not exporting:\n  "
                + "\n  ".join(blockers)
                + "\nA CronJob that is not suspended usually means the witan "
                "stack has not been deployed since the migration was armed. An "
                "active Job can be waited out or deleted. A server that is "
                "still declared or still has a pod means the omnigraph stack's "
                "scale-down has not finished or was undone. Once the writers are "
                "quiet, re-create this Job with `pulumi up --replace` on its URN "
                "(docs/omnigraph-storage-format-upgrade-runbook.md)."
            )
        LOG.info("waiting on graph writers: %s", "; ".join(blockers))
        sleep(poll_seconds)


def old_graph_target(old_root: str, graph: str) -> list[str]:
    """Address ``graph`` on the old (v2-ledger) root, for the OLD binary.

    A v2 root keeps each graph at ``graphs/<id>.omni``. 0.17.1 refuses
    ``--store`` and takes the graph's own URI as ``--target``.
    """
    return ["--target", f"{old_root}/graphs/{graph}.omni"]


def new_graph_target(new_root: str, graph: str) -> list[str]:
    """Address ``graph`` on the new (v5-ledger) root, for the NEW binary.

    A v5 root keeps each graph at ``graphs/<id>.<ULID>.omni``, a name only the
    ledger knows, so the graph is selected through the root.
    """
    return ["--target", new_root, "--graph", graph]


def read_snapshot(binary: str, target: list[str]) -> tuple[dict[str, int], int]:
    """Return per-table row counts and the storage format of one graph.

    From ``snapshot --json``, which 0.17.1 and 0.18.0 print in one shape:
    ``internal_schema_version`` and a ``datasets`` list of ``type_name`` and
    ``entity_count``. Counts are compared PER TABLE between old and new: a
    total-row check would pass a rebuild that put every row in the wrong
    table, and a whole-store check would pass one that silently dropped an
    empty one.

    AN EMPTY TABLE LIST IS AN ERROR, not an empty store. A cluster graph always
    declares tables, so ``{}`` means the output changed shape, and an
    unrecognised shape would produce ``{}`` on BOTH sides, making verification
    compare nothing to nothing and report success over a rebuild it never
    checked.
    """
    out = run([binary, "snapshot", *target, "--json"]).stdout
    snapshot = json.loads(out)
    tables = {d["type_name"]: int(d["entity_count"]) for d in snapshot["datasets"]}
    if not tables:
        sys.exit(
            f"!!! `snapshot` listed no tables for {' '.join(target)}.\n"
            "Verification compares these counts, so an empty list would make it "
            f"compare {{}} to {{}} and pass without checking anything. The output "
            f"was:\n{out}"
        )
    return tables, int(snapshot["internal_schema_version"])


def cutover_instructions(new_prefix: str, schema_version: int) -> str:
    """Render the exact config commands that finish a verified cutover.

    Four commands, not one, and all four matter:

    - ``storage_prefix`` and ``internal_schema_version`` are a required pair
      — ol-infrastructure's ``storage.py::validate_internal_schema_version``
      fails ``pulumi preview`` if either is missing or they disagree.
    - Clearing ``migrate_from_image``/``migrate_to_prefix`` in the SAME
      config change, rather than a later cleanup step, is what
      ``__main__.py``'s own ``if MIGRATE_TO_PREFIX == STORAGE_PREFIX`` guard
      requires: setting ``storage_prefix`` to the value this migration just
      rebuilt into, while that value is still armed as ``migrate_to_prefix``,
      is exactly the "cluster already serving the root this migration would
      rebuild into" case that guard refuses. Its own error message says to
      clear both — this is that advice, followed.
    """
    return (
        f"pulumi config set omnigraph:storage_prefix {new_prefix} "
        "--stack <CI|QA|Production>\n"
        f"pulumi config set omnigraph:internal_schema_version {schema_version} "
        "--stack <CI|QA|Production>\n"
        "pulumi config rm omnigraph:migrate_from_image --stack <CI|QA|Production>\n"
        "pulumi config rm omnigraph:migrate_to_prefix --stack <CI|QA|Production>"
    )


def bucket_of(root: str) -> str:
    """Return the bucket name from an ``s3://<bucket>/...`` root."""
    return root.removeprefix("s3://").split("/", 1)[0]


def verdict_object(new_root: str) -> tuple[str, str]:
    """Return the bucket and key the verdict for a rebuild into ``new_root`` goes to.

    Keyed by the target prefix, so a re-run of the same migration overwrites
    the earlier verdict (the bucket's versioning keeps it) and a later
    migration to a different format never does.
    """
    return bucket_of(new_root), VERDICT_KEY_TEMPLATE.format(
        prefix=new_root.rsplit("/", 1)[-1]
    )


def claim_verdict_key(old_root: str, new_root: str, region: str) -> tuple[str, str]:
    """Overwrite this rebuild's verdict key with an in-progress marker.

    The pod's ``invalidate-verdict`` initContainer has already done this with
    the AWS CLI, before any other step can fail (``storage_migration.py``).
    Doing it again here proves this container's own stdlib write path works
    before the export starts rather than after the rebuild, and stamps the
    marker with when the migration itself began.
    """
    bucket, key = verdict_object(new_root)
    marker = {
        "ok": False,
        "status": "in_progress",
        "old_root": old_root,
        "new_root": new_root,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    put_object(bucket, key, json.dumps(marker, indent=2).encode(), region)
    LOG.info("in-progress verdict written to s3://%s/%s", bucket, key)
    return bucket, key


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sigv4_authorization(  # noqa: PLR0913
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    payload_hash: str,
    region: str,
    service: str,
    access_key: str,
    secret_key: str,
) -> str:
    """Return the SigV4 ``Authorization`` header for a request with no query string.

    Every header passed is signed, and ``headers`` must already carry
    ``host`` and ``x-amz-date``. Written against the stdlib because the server
    image this runs in has neither boto3 nor the AWS CLI (see the
    ``snapshot-cluster-state`` initContainer in ``storage_migration.py``).
    """
    amz_date = headers["x-amz-date"]
    scope = f"{amz_date[:8]}/{region}/{service}/aws4_request"
    canonical_headers = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    signed = ";".join(sorted(canonical_headers))
    canonical_request = "\n".join(
        [
            method,
            urllib.parse.quote(path, safe="/-_.~"),
            "",
            *(f"{k}:{canonical_headers[k]}" for k in sorted(canonical_headers)),
            "",
            signed,
            payload_hash,
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            _sha256_hex(canonical_request.encode()),
        ]
    )
    key = f"AWS4{secret_key}".encode()
    for part in scope.split("/"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )


def web_identity_credentials(region: str) -> tuple[str, str, str]:
    """Exchange the pod's IRSA token for temporary credentials.

    The EKS pod-identity webhook injects ``AWS_ROLE_ARN`` and
    ``AWS_WEB_IDENTITY_TOKEN_FILE`` into every container of a pod whose
    ServiceAccount carries the role annotation. ``AssumeRoleWithWebIdentity``
    is authenticated by the token itself, so the request is unsigned.
    """
    form = urllib.parse.urlencode(
        {
            "Action": "AssumeRoleWithWebIdentity",
            "Version": "2011-06-15",
            "RoleArn": env("AWS_ROLE_ARN"),
            "RoleSessionName": "omnigraph-storage-migration",
            "WebIdentityToken": Path(env("AWS_WEB_IDENTITY_TOKEN_FILE"))
            .read_text()
            .strip(),
        }
    ).encode()
    request = urllib.request.Request(
        f"https://sts.{region}.amazonaws.com/", data=form, method="POST"
    )
    with urllib.request.urlopen(request, timeout=30) as resp:  # noqa: S310
        tree = ET.parse(resp)  # noqa: S314  (AWS STS over TLS)
    ns = {"sts": "https://sts.amazonaws.com/doc/2011-06-15/"}
    creds = tree.find(".//sts:Credentials", ns)
    if creds is None:
        sys.exit("!!! AssumeRoleWithWebIdentity returned no Credentials")
    return (
        creds.findtext("sts:AccessKeyId", "", ns),
        creds.findtext("sts:SecretAccessKey", "", ns),
        creds.findtext("sts:SessionToken", "", ns),
    )


def put_object(bucket: str, key: str, body: bytes, region: str) -> None:
    """PUT ``body`` to ``s3://bucket/key`` under the pod's IRSA identity."""
    access_key, secret_key, session_token = web_identity_credentials(region)
    host = f"{bucket}.s3.{region}.amazonaws.com"
    path = f"/{key}"
    payload_hash = _sha256_hex(body)
    headers = {
        "host": host,
        "content-type": "application/json",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        "x-amz-security-token": session_token,
    }
    headers["Authorization"] = sigv4_authorization(
        method="PUT",
        path=path,
        headers=headers,
        payload_hash=payload_hash,
        region=region,
        service="s3",
        access_key=access_key,
        secret_key=secret_key,
    )
    request = urllib.request.Request(
        f"https://{host}{urllib.parse.quote(path, safe='/-_.~')}",
        data=body,
        headers=headers,
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=30):  # noqa: S310
        pass


def get_object(bucket: str, key: str, region: str) -> bytes | None:
    """GET ``s3://bucket/key`` under the pod's IRSA identity; ``None`` on a 404."""
    access_key, secret_key, session_token = web_identity_credentials(region)
    host = f"{bucket}.s3.{region}.amazonaws.com"
    path = f"/{key}"
    payload_hash = _sha256_hex(b"")
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        "x-amz-security-token": session_token,
    }
    headers["Authorization"] = sigv4_authorization(
        method="GET",
        path=path,
        headers=headers,
        payload_hash=payload_hash,
        region=region,
        service="s3",
        access_key=access_key,
        secret_key=secret_key,
    )
    request = urllib.request.Request(
        f"https://{host}{urllib.parse.quote(path, safe='/-_.~')}",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:  # noqa: S310
            return resp.read()
    except urllib.error.HTTPError as exc:
        # A 404 only because the server's role holds s3:ListBucket
        # (data_tier.py); without it S3 answers a missing key with 403.
        if exc.code == 404:  # noqa: PLR2004
            return None
        raise


def read_root_object(root: str, key: str, region: str) -> bytes | None:
    """Read ``key`` under a storage root, ``s3://`` or ``file://``; ``None`` if absent.

    ``file://`` is what the local rehearsal runs against; the Job's roots are
    always ``s3://`` (``NEW_ROOT_RE``).
    """
    if root.startswith("file://"):
        path = Path(root.removeprefix("file://")) / key
        return path.read_bytes() if path.is_file() else None
    bucket, _, prefix = root.removeprefix("s3://").partition("/")
    return get_object(bucket, f"{prefix}/{key}" if prefix else key, region)


def check_format_moved(
    old_formats: dict[str, int], new_formats: dict[str, int]
) -> list[str]:
    """Return the reasons the storage format did not move as a migration needs.

    Two failures, both of which end with a cutover onto something unusable:
    graphs left on differing formats (the new binary can open only some of
    them), and a format that did not change at all — which means either the
    two images share a storage format and the outage bought nothing, or the
    wrong image was named as ``migrate_from_image``.
    """
    problems: list[str] = []
    if len(set(new_formats.values())) != 1:
        problems.append(f"the rebuilt graphs are not all on one format: {new_formats}")
    elif set(new_formats.values()) == set(old_formats.values()):
        problems.append(
            f"the format did not move — old and new are both "
            f"{next(iter(new_formats.values()))}. Either the two images share "
            "a storage format, in which case no migration was needed, or the "
            "wrong image was named as migrate_from_image."
        )
    return problems


def chunk_export(export: Path) -> list[Path]:
    """Split one graph's export into loads omnigraph will accept.

    A keyed write is capped PER TABLE, by the engine, on local and remote
    stores alike: ``KEYED_ROW_CAP`` rows since 0.9 and ``KEYED_BYTE_CAP`` parsed
    bytes since 0.13. One `load` of a populated graph therefore fails outright
    — the same caps that forced bounded chunking into agent-kit's
    ``witan_core.chunking`` (https://github.com/mitodl/agent-kit/pull/217).

    EVERY NODE BEFORE ANY EDGE, and that ordering outranks both bounds. An
    edge resolves against nodes already persisted or present in the same batch;
    an endpoint in neither fails the whole load with ``dst '...' not found``.
    Exports are not sorted, and a graph's edges routinely point at nodes
    appearing later in the file, so slicing the file as-is would break loads
    that work today — unpredictably, depending on the export's order.

    Returns the original path unchanged when nothing needs splitting, so the
    common case stays a single load with no temporary files.

    STREAMED: holding the rows while deciding how to group them puts a whole
    graph's export in memory inside a 4 GiB container, which is the failure
    this chunking exists to prevent rather than one it should introduce. The
    first pass counts rows per table and keeps no bodies; the two that follow
    re-read the file and write each row straight into the batch it belongs to.
    Peak memory is one line and the per-table counters, whatever the export
    weighs.
    """
    per_table: Counter[str] = Counter()
    with export.open() as fh:
        for line in fh:
            if not line.strip():
                continue
            record = json.loads(line)
            per_table[record.get("type") or record.get("edge") or ""] += 1

    size = export.stat().st_size
    if not per_table or (
        max(per_table.values()) <= LOAD_ROW_BATCH and size <= LOAD_BYTE_BATCH
    ):
        return [export]

    LOG.info(
        "     splitting: largest table has %d rows (cap %d per keyed write), "
        "export is %d bytes (cap %d parsed bytes per table)",
        max(per_table.values()),
        KEYED_ROW_CAP,
        size,
        KEYED_BYTE_CAP,
    )
    batches: list[Path] = []
    # Nodes first, then edges — two separate passes so the ordering above
    # holds without either group being buffered to achieve it.
    for nodes_wanted in (True, False):
        _write_batches(_rows_of_kind(export, nodes=nodes_wanted), export, batches)
    return batches


def _rows_of_kind(export: Path, *, nodes: bool) -> Iterator[str]:
    """Yield the export's node rows (``nodes=True``) or its edge rows.

    A node row is the one that carries a top-level ``type``; an edge row names
    its type under ``edge``. Re-reading the file per group costs one extra
    parse per line and saves holding either group.
    """
    with export.open() as fh:
        for line in fh:
            if not line.strip():
                continue
            if ("type" in json.loads(line)) is nodes:
                yield line


def _write_batches(rows: Iterable[str], export: Path, batches: list[Path]) -> None:
    """Append ``rows`` to numbered batch files, each inside both load bounds.

    A batch closes at ``LOAD_ROW_BATCH`` rows or before the row that would
    take it past ``LOAD_BYTE_BATCH``. A single row over the byte bound still
    gets a batch of its own: it cannot be split, and whether it loads is the
    engine's to say.

    ``batches`` is appended to rather than returned so the numbering continues
    across both groups: the loader runs them in list order, and a restarted
    count would have edge batches overwriting node ones.
    """
    handle = None
    written = size = 0
    try:
        for line in rows:
            line_size = len(line.encode())
            if (
                handle is None
                or written == LOAD_ROW_BATCH
                or size + line_size > LOAD_BYTE_BATCH
            ):
                if handle is not None:
                    handle.close()
                part = export.with_name(f"{export.stem}.{len(batches):03d}.jsonl")
                handle = part.open("w")
                batches.append(part)
                written = size = 0
            handle.write(line)
            written += 1
            size += line_size
    finally:
        if handle is not None:
            handle.close()


def graph_schemas_from_cluster_config(cluster_yaml: Path) -> dict[str, str]:
    """Return the graph ids the live cluster declares, each with its schema file.

    Read from the mounted cluster.yaml rather than re-derived from
    ``managed_repos``, for the reason the runbook gives: the ``code-<repo>``
    ids are *derived* by ``code_graph_id()``, and rebuilding that list by hand
    is how a repo gets dropped from the migration and left behind at the old
    root.

    Parsed with a small indentation-aware scan rather than PyYAML. The server
    image carries ``python3-yaml`` today, but this is the one input whose
    mis-parse silently shortens the migration, and the ``graphs:`` block is a
    flat map of ``<id>:`` keys, each with a ``schema:`` line — cheap to read
    exactly, and worth not resting on an image detail. A top-level key ends the
    block, which is what keeps the ``policies:`` entries below it from being
    read as graphs. A graph with no ``schema:`` line maps to ``""``, which
    ``load_actor`` refuses.
    """
    schemas: dict[str, str] = {}
    graph = None
    in_graphs = False
    for raw in cluster_yaml.read_text().splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            in_graphs = line.startswith("graphs:")
            continue
        if not in_graphs:
            continue
        if re.fullmatch(r"  [A-Za-z0-9][A-Za-z0-9._-]*:", line):
            graph = line.strip().rstrip(":")
            schemas[graph] = ""
        elif graph is not None and (match := re.fullmatch(r"    schema: (\S+)", line)):
            schemas[graph] = match.group(1)
    return schemas


def load_actor(schema: str) -> str:
    """Return the actor that loads a graph declared with ``schema``.

    The one each policy bundle grants ``change`` on ``main``: ``witan-admin``
    on council (memory.policy.yaml) and ``witan-ci`` on the code graphs and
    the bridge (code-graph.policy.yaml, bridge.policy.yaml). No group holds it
    on all three, so the loopback server admits both actors. An unknown
    schema exits: loading it as the wrong actor fails with a 403 an outage
    later.
    """
    if schema not in LOAD_ACTORS:
        sys.exit(
            f"!!! no load actor for schema {schema!r}; LOAD_ACTORS knows "
            f"{sorted(LOAD_ACTORS)}"
        )
    return LOAD_ACTORS[schema]


def build_rebuild_config(
    source_cluster_yaml: Path, rebuild_dir: Path, schema_dir: Path, new_root: str
) -> Path:
    """Stage a cluster config declaring the same graphs at ``new_root``.

    The schemas come from the image (baked in beside the server) and the graph
    declarations from the live ConfigMap, so the rebuilt cluster declares
    exactly what the running one does — same ids, same schemas, new root.

    ``new_root`` is re-validated here rather than trusted from the caller. The
    check below compares the written line against ``f"storage: {new_root}"``,
    which for an empty root is ``"storage: "`` — the very line the check exists
    to reject, so a blank value would pass its own guard. That is the runbook's
    documented worst case (``cluster validate`` also accepts a blank
    ``storage:``), and a guard that is self-consistently wrong for its one
    target input is more dangerous than no guard, because it reads as
    protection.
    """
    if not NEW_ROOT_RE.match(new_root):
        sys.exit(
            f"!!! refusing to stage a rebuild config for root {new_root!r} — "
            "expected s3://<bucket>/fmt<N>"
        )
    rebuild_dir.mkdir(parents=True, exist_ok=True)
    # EVERY file the cluster config can reference, not just the schemas. The
    # `policies:` block names `./memory.policy.yaml` and friends, which live in
    # this same baked directory — staging only `*.pg` left those references
    # unresolvable and `cluster validate` refused the rebuilt config. Found on
    # the first real run against CI, after a clean 16-graph export.
    #
    # Copy-everything rather than a second glob: the cluster config is
    # generated elsewhere (ol-infrastructure's `build_cluster_policies`) and can
    # grow a new kind of referenced artifact without this script being touched.
    # `cluster.yaml` is the one exclusion — it is rewritten below, and the
    # mounted original must not shadow the repointed copy.
    for artifact in sorted(schema_dir.iterdir()):
        if artifact.is_file() and artifact.name != "cluster.yaml":
            shutil.copy2(artifact, rebuild_dir / artifact.name)

    lines = source_cluster_yaml.read_text().splitlines()
    repointed = [
        f"storage: {new_root}" if line.startswith("storage:") else line
        for line in lines
    ]
    target = rebuild_dir / "cluster.yaml"
    target.write_text("\n".join(repointed) + "\n")

    if f"storage: {new_root}" not in target.read_text().splitlines():
        sys.exit(f"!!! storage: was not repointed to {new_root} — refusing to continue")
    declared = sum(1 for line in lines if line.strip().startswith("schema:"))
    rebuilt = sum(
        1
        for line in target.read_text().splitlines()
        if line.strip().startswith("schema:")
    )
    if declared != rebuilt:
        sys.exit(
            f"!!! rebuilt config declares {rebuilt} schemas, source declared "
            f"{declared} — the repoint changed more than the storage line"
        )
    return target


def row_key(record: dict[str, Any]) -> str:
    """Name one exported row: its kind, its type and its id.

    A node row carries its type under ``type``, an edge row under ``edge``.
    Both carry ``id``; a keyed edge's id is derived from its endpoints.
    """
    if "type" in record:
        return f"node:{record['type']}:{record['id']}"
    return f"edge:{record['edge']}:{record['id']}"


def row_digest(line: str) -> tuple[str, str]:
    """Return one export line's key and a digest of the whole row.

    The digest is over the row re-serialized with sorted keys, so the order a
    binary writes properties in does not matter but every value does,
    including a property the row omits because it is null.
    """
    record = json.loads(line)
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
    return row_key(record), hashlib.sha256(canonical.encode()).hexdigest()[:32]


def fingerprint_rows(lines: Iterable[str]) -> dict[str, str]:
    """Map every row in an export to its digest. A repeated key is an error."""
    fingerprints: dict[str, str] = {}
    for line in lines:
        if not line.strip():
            continue
        key, digest = row_digest(line)
        if key in fingerprints:
            sys.exit(f"!!! the export carries {key} twice")
        fingerprints[key] = digest
    return fingerprints


def compare_rows(expected: dict[str, str], lines: Iterable[str]) -> dict[str, Any]:
    """Compare a new root's export against the old export's fingerprints.

    Every row, not a sample: the fingerprints cost 32 bytes a row, and the
    new export streams through without touching disk. Reports how many rows
    are missing, extra or changed, with a few keys of each.
    """
    missing = set(expected)
    extra: list[str] = []
    changed: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        key, digest = row_digest(line)
        if key not in expected:
            extra.append(key)
            continue
        missing.discard(key)
        if expected[key] != digest:
            changed.append(key)
    return {
        "ok": not (missing or extra or changed),
        "compared": len(expected),
        "missing": len(missing),
        "extra": len(extra),
        "changed": len(changed),
        "missing_examples": sorted(missing)[:ROW_DIFF_EXAMPLES],
        "extra_examples": sorted(extra)[:ROW_DIFF_EXAMPLES],
        "changed_examples": sorted(changed)[:ROW_DIFF_EXAMPLES],
    }


def stream_lines(argv: list[str]) -> Iterator[str]:
    """Yield a command's stdout line by line, then exit if it failed.

    For a whole graph's export, which is too large to hold and has no reason
    to touch disk on its way to ``compare_rows``. stderr is drained on a
    thread while stdout is read: a child that fills the stderr pipe before
    closing stdout would otherwise block on that write, and so would we.
    """
    LOG.info("    $ %s", " ".join(argv))
    with subprocess.Popen(  # noqa: S603
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as child:
        assert child.stdout is not None  # noqa: S101
        assert child.stderr is not None  # noqa: S101
        child_stderr = child.stderr
        stderr_parts: list[str] = []
        drain = threading.Thread(
            target=lambda: stderr_parts.append(child_stderr.read()), daemon=True
        )
        drain.start()
        yield from child.stdout
        drain.join()
        child.wait()
    stderr = "".join(stderr_parts)
    if child.returncode != 0:
        sys.exit(
            f"!!! command failed ({child.returncode}): {' '.join(argv)}\n"
            f"--- stderr ---\n{stderr}"
        )


def baseline_and_export(
    old_binary: str, old_root: str, graphs: list[str], export_dir: Path
) -> tuple[dict[str, dict[str, int]], dict[str, int], dict[str, dict[str, float]]]:
    """Record per-table counts, the format and every row's digest, with the OLD binary.

    Every read is against the old root, which nothing writes to for the whole
    procedure. A failure here is a clean stop: the new root does not exist yet
    and the live cluster is untouched.

    An export that is short of the baseline count stops here too, before
    anything is written: ``export`` exiting 0 over a truncated stream would
    otherwise be loaded and then caught only by the count check, an outage
    later.

    :returns: the per-table baseline, each graph's format, and per-graph
        timings in seconds.
    """
    LOG.info("=== 1/4 baseline + export (old binary)")
    export_dir.mkdir(parents=True, exist_ok=True)
    baseline: dict[str, dict[str, int]] = {}
    formats: dict[str, int] = {}
    timings: dict[str, dict[str, float]] = {}
    for graph in graphs:
        LOG.info("  -- %s", graph)
        target = old_graph_target(old_root, graph)
        started = time.monotonic()
        baseline[graph], formats[graph] = read_snapshot(old_binary, target)
        export = export_dir / f"{graph}.jsonl"
        run([old_binary, "export", *target], stdout_path=export)
        with export.open() as fh:
            fingerprints = fingerprint_rows(fh)
        expected_rows = sum(baseline[graph].values())
        if len(fingerprints) != expected_rows:
            sys.exit(
                f"!!! {graph}: the export holds {len(fingerprints)} rows, the "
                f"snapshot counts {expected_rows}. Not rebuilding from it."
            )
        (export_dir / f"{graph}.rows.json").write_text(json.dumps(fingerprints))
        timings[graph] = {"export_seconds": round(time.monotonic() - started, 1)}
        LOG.info(
            "     %d rows across %d tables at format %d, %d bytes, %.1fs",
            expected_rows,
            len(baseline[graph]),
            formats[graph],
            export.stat().st_size,
            timings[graph]["export_seconds"],
        )
    return baseline, formats, timings


def held_lock(binary: str, root: str) -> str | None:
    """Return the id of the admission lock held on ``root``, or ``None``."""
    out = run([binary, "cluster", "status", "--target", root, "--json"]).stdout
    return json.loads(out)["lock_id"]


def require_unlocked(binary: str, root: str, after: str) -> None:
    """Exit if ``root`` holds an admission lock ``after`` a step that releases it.

    Every step here that takes admission releases it when it settles (the
    bootstrap apply, the loopback server's clean stop), so a lock still held
    was not released by its owner, and the server's first boot on the root
    would be refused by it. The Job does not force-unlock it: which process
    holds it, and whether its I/O has settled, is for an operator to establish.
    """
    lock_id = held_lock(binary, root)
    if lock_id is not None:
        sys.exit(
            f"!!! {root} is still locked after {after} (lock id {lock_id}). "
            "Not continuing on a root whose admission another owner holds."
        )


def mint_ulid() -> str:
    """Return a new canonical ULID, the id a served operation is submitted under."""
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # pragma: allowlist secret
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(
        secrets.token_bytes(10), "big"
    )
    return "".join(alphabet[(value >> (5 * i)) & 31] for i in reversed(range(26)))


def write_run_tokens(path: Path, actors: Iterable[str]) -> dict[str, str]:
    """Write a bearer-token map for the loopback server's callers; return it.

    Minted for this run and never leaving the pod. The live token map is not
    mounted here: the loopback server needs only the Job's own callers, and
    the server's first boot on the new root renders the real membership
    anyway.
    """
    tokens = {actor: secrets.token_urlsafe(32) for actor in sorted(set(actors))}
    path.touch(mode=0o600)
    path.write_text(json.dumps(tokens))
    return tokens


def bootstrap(  # noqa: PLR0913
    new_binary: str,
    new_root: str,
    rebuild_dir: Path,
    cluster_yaml: Path,
    schema_dir: Path,
    actor: str,
    tokens_file: Path,
    render_groups: str,
    region: str,
) -> int:
    """Create the v5 ledger and every graph at ``new_root``; return the ledger version.

    REFUSES A ROOT THAT ALREADY HOLDS A LEDGER. A re-run over a half-built
    root would merge the export into whatever the last run left, and the
    counts could still come out right. Clear the prefix first (the runbook
    covers it).

    The policy bundles are rendered from the run's token map, so the applied
    policy grants the Job's actors (``witan-admin``, ``witan-ci``) and drops
    every group without a member, as the entrypoint does from the live map.
    The server's first boot on the new root renders the real membership and
    applies it. ``--as`` names the storage owner the apply is attributed to.
    """
    LOG.info("=== 2/4 bootstrap (new binary)")
    if read_root_object(new_root, LEDGER_KEY, region) is not None:
        sys.exit(
            f"!!! {new_root}/{LEDGER_KEY} already exists. This Job bootstraps an "
            "empty root; clear the prefix before re-running it."
        )
    config = build_rebuild_config(cluster_yaml, rebuild_dir, schema_dir, new_root)
    LOG.info("  staged %s -> storage: %s", config, new_root)
    bundles = sorted(str(p) for p in rebuild_dir.glob("*.policy.yaml"))
    if bundles:
        run([sys.executable, render_groups, "--tokens", str(tokens_file), *bundles])
    run([new_binary, "cluster", "validate", "--config", str(rebuild_dir)])
    run(
        [
            new_binary,
            "cluster",
            "apply",
            "--target",
            new_root,
            "--config",
            str(rebuild_dir),
            "--as",
            actor,
            "--json",
        ]
    )
    require_unlocked(new_binary, new_root, "the bootstrap apply")
    ledger = read_root_object(new_root, LEDGER_KEY, region)
    if ledger is None:
        sys.exit(f"!!! the bootstrap apply left no {new_root}/{LEDGER_KEY}")
    version = int(json.loads(ledger)["version"])
    if version < MIN_LEDGER_VERSION:
        sys.exit(
            f"!!! the bootstrap wrote a v{version} ledger; 0.18 serves only "
            f"v{MIN_LEDGER_VERSION} and later"
        )
    LOG.info("  ledger v%d at %s", version, new_root)
    return version


class LoopbackServer:
    """A 0.18 ``omnigraph-server`` on 127.0.0.1, and the calls the Job makes to it."""

    def __init__(self, base_url: str, tokens: dict[str, str]) -> None:
        """Address the server at ``base_url`` with each actor's bearer token."""
        self.base_url = base_url
        self.tokens = tokens

    def call(  # noqa: PLR0913
        self,
        actor: str,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        content_type: str = "application/json",
        timeout: float = 60,
    ) -> tuple[int, dict[str, Any]]:
        """Send one request as ``actor``; return the status and the JSON body.

        An error status comes back like any other. A connection that ends
        before any response exits: the server answers a refused load (a policy
        denial, a size limit) before it has read the body, and the client sees
        that as a broken pipe rather than the refusal, which is in the log.
        """
        request = urllib.request.Request(  # noqa: S310
            f"{self.base_url}{path}",
            data=body,
            method=method,
            headers={
                "authorization": f"Bearer {self.tokens[actor]}",
                "content-type": content_type,
                "Omnigraph-Http-Api": HTTP_API_CONTRACT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")
        except urllib.error.URLError as exc:
            sys.exit(
                f"!!! {method} {path} as {actor} got no response ({exc.reason}). "
                f"The loopback server's log ends:\n{log_tail()}"
            )

    def ready(self, graph_count: int) -> bool:
        """Whether the server serves every graph. Any failure to ask is a no."""
        try:
            with urllib.request.urlopen(  # noqa: S310
                f"{self.base_url}/readyz", timeout=5
            ) as resp:
                state = json.load(resp)
        except (OSError, ValueError):
            return False
        return (
            bool(state.get("ready")) and state.get("ready_graph_count") == graph_count
        )

    def load(self, actor: str, graph: str, batch: Path) -> int:
        """Merge-load one batch into ``graph``'s main; return the entities loaded.

        ``merge`` into a freshly-created empty graph is a full load.
        """
        status, body = self.call(
            actor,
            "POST",
            f"/graphs/{urllib.parse.quote(graph, safe='')}/load/ndjson?mode=merge",
            batch.read_bytes(),
            content_type="application/x-ndjson",
            timeout=LOAD_TIMEOUT_SECONDS,
        )
        if status != 200 or body.get("rejected_count"):  # noqa: PLR2004
            sys.exit(f"!!! load of {batch} into {graph} failed ({status}): {body}")
        return int(body["total_entities"])

    def optimize(self, actor: str, graph: str) -> list[dict[str, Any]]:
        """Run a served ``optimize`` on ``graph`` to completion.

        This is the index build: a load builds no index, and a served optimize
        builds every missing declared index as well as compacting. Served
        rather than direct because the server already holds admission and
        has claimed ``main``: a direct ``optimize --claim`` would need the
        server stopped, a ``branch_claim`` grant the bundles do not carry, and
        an exact-ID unlock afterwards.

        :returns: each table the run deferred or failed, empty when it did all
            of its work.
        """
        operation_id = mint_ulid()
        base = f"/graphs/{urllib.parse.quote(graph, safe='')}/operations"
        status, body = self.call(
            actor,
            "POST",
            f"{base}/optimize",
            json.dumps({"operation_id": operation_id}).encode(),
        )
        if status not in {200, 202}:
            sys.exit(f"!!! optimize of {graph} was refused ({status}): {body}")
        deadline = time.monotonic() + OPTIMIZE_DEADLINE_SECONDS
        operation = body["operation"]
        while operation["state"] not in OPTIMIZE_TERMINAL_STATES:
            if time.monotonic() >= deadline:
                sys.exit(f"!!! optimize {operation_id} of {graph} did not finish")
            time.sleep(OPTIMIZE_POLL_SECONDS)
            status, body = self.call(actor, "GET", f"{base}/{operation_id}")
            if status != 200:  # noqa: PLR2004
                sys.exit(f"!!! lookup of optimize {operation_id} failed: {body}")
            operation = body["operation"]
        if operation["state"] != "succeeded":
            sys.exit(f"!!! optimize of {graph} ended {operation['state']}: {operation}")
        return [
            dataset
            for dataset in operation["outcome"]["datasets"]
            if dataset["outcome"] not in {"optimized", "unchanged"}
            or dataset.get("reason")
        ]


@contextlib.contextmanager
def loopback_server(
    server_binary: str,
    rebuild_dir: Path,
    tokens_file: Path,
    tokens: dict[str, str],
    graphs: int,
) -> Generator[LoopbackServer]:
    """Serve the new root on loopback for the loads, and stop it cleanly on exit.

    Booted from the rebuild config directory, which resolves the new root
    through its ``storage:`` line. ``OMNIGRAPH_OPERATION_ROUTES`` turns on the
    served ``optimize``. A clean ``SIGTERM`` releases the server's admission,
    which ``require_unlocked`` then checks.
    """
    with socket.socket() as probe:
        probe.bind((LOOPBACK_HOST, 0))
        port = probe.getsockname()[1]
    server = LoopbackServer(f"http://{LOOPBACK_HOST}:{port}", tokens)
    LOG.info("  serving %s on %s", rebuild_dir, server.base_url)
    with LOOPBACK_LOG.open("ab") as log:
        child = subprocess.Popen(  # noqa: S603
            [
                server_binary,
                "--cluster",
                str(rebuild_dir),
                "--bind",
                f"{LOOPBACK_HOST}:{port}",
            ],
            env={
                **os.environ,
                "OMNIGRAPH_SERVER_BEARER_TOKENS_FILE": str(tokens_file),
                "OMNIGRAPH_OPERATION_ROUTES": "true",
            },
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + LOOPBACK_START_SECONDS
        while not server.ready(graphs):
            if child.poll() is not None:
                sys.exit(
                    f"!!! the loopback omnigraph-server exited ({child.returncode}) "
                    f"before serving; its log is {LOOPBACK_LOG}:\n{log_tail()}"
                )
            if time.monotonic() >= deadline:
                sys.exit(
                    "!!! the loopback omnigraph-server did not serve all "
                    f"{graphs} graph(s) within {LOOPBACK_START_SECONDS}s:\n{log_tail()}"
                )
            time.sleep(1)
        yield server
    finally:
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=LOOPBACK_STOP_SECONDS)
            stuck = False
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            stuck = True
        if stuck:
            message = (
                f"!!! the loopback omnigraph-server did not stop within "
                f"{LOOPBACK_STOP_SECONDS}s of SIGTERM and was killed; its "
                f"admission lock is still held:\n{log_tail()}"
            )
            # A failure already ending the body (a refused load, say) is the
            # one the pod log has to show, so it keeps propagating.
            if sys.exc_info()[1] is not None:
                LOG.error("%s", message)
            else:
                sys.exit(message)
    LOG.info("  loopback server stopped (exit %s)", child.returncode)


def log_tail(lines: int = 40) -> str:
    """Return the last ``lines`` lines of the loopback server's log."""
    if not LOOPBACK_LOG.is_file():
        return "(no log)"
    return "\n".join(LOOPBACK_LOG.read_text(errors="replace").splitlines()[-lines:])


def load_and_index(
    server: LoopbackServer,
    graphs: dict[str, str],
    index_actor: str,
    export_dir: Path,
    timings: dict[str, dict[str, float]],
) -> dict[str, list[dict[str, Any]]]:
    """Load every export through the loopback server, then build its indexes.

    ``graphs`` maps each graph to its schema file, which picks the actor that
    loads it (``load_actor``). ``index_actor`` runs every optimize.

    THE EXPORTS ARE LOADED AS WRITTEN. 0.18 loads a 0.17.1 export unchanged
    (rehearsed with CI's root), so there is no rewrite step between the two
    binaries.

    :returns: per graph, the tables the served optimize deferred or failed.
    """
    LOG.info("=== 3/4 load + index (new server)")
    pending: dict[str, list[dict[str, Any]]] = {}
    for graph, schema in graphs.items():
        LOG.info("  -- %s", graph)
        export = export_dir / f"{graph}.jsonl"
        batches = chunk_export(export)
        actor = load_actor(schema)
        started = time.monotonic()
        loaded = sum(server.load(actor, graph, batch) for batch in batches)
        timings[graph]["load_seconds"] = round(time.monotonic() - started, 1)
        started = time.monotonic()
        pending[graph] = server.optimize(index_actor, graph)
        timings[graph]["index_seconds"] = round(time.monotonic() - started, 1)
        LOG.info(
            "     %d rows in %d batch(es) in %.1fs, optimize %.1fs",
            loaded,
            len(batches),
            timings[graph]["load_seconds"],
            timings[graph]["index_seconds"],
        )
        if pending[graph]:
            LOG.warning("     optimize left work undone: %s", pending[graph])
        # RECLAIM THIS GRAPH'S COPIES, AND ONLY AFTER ITS LOADS SUCCEEDED. The
        # raw export and any batch files are two copies of one graph's rows;
        # carrying both for every graph to the end of the loop roughly doubles
        # peak disk against a volume sized for one copy of each export. A
        # failed load exits before this, leaving every file for the operator.
        for spent in {export, *batches}:
            spent.unlink(missing_ok=True)
    return pending


def index_problems(new_binary: str, new_root: str, graph: str) -> list[str]:
    """Return each declared index of ``graph``'s main that is not current.

    ``unsupported`` is not a fault (``INDEX_OK_STATES``). Anything else
    (``missing``, ``lagging``, ``incompatible``, ``unbuildable``) is, because
    writers are stopped and the optimize just ran.
    """
    out = run(
        [new_binary, "index", "status", *new_graph_target(new_root, graph), "--json"]
    ).stdout
    return [
        f"{index['type_key']}.{index['property']} ({index['kind']}): {index['state']}"
        for index in json.loads(out)["indexes"]
        if index["state"] not in INDEX_OK_STATES
    ]


def bm25_stem_pairs(new_binary: str, new_root: str) -> dict[str, Any]:
    """Check that council's full-text search stems, on the new root.

    The analyzer changed in 0.18 (Lance 15), and a full-text index built by
    another analyzer refuses search. Each pair must return the same top-5
    slugs and each query must return rows; a refused search is recorded, not
    raised, so the verdict still says which pair failed.
    """
    results: dict[str, Any] = {}
    problems: list[str] = []
    for pair in BM25_PAIRS:
        slugs: dict[str, list[str] | None] = {}
        for term in pair:
            done = run(
                [
                    new_binary,
                    "query",
                    *new_graph_target(new_root, BM25_GRAPH),
                    "-e",
                    BM25_QUERY,
                    "--params",
                    json.dumps({"q": term}),
                    "--json",
                ],
                check=False,
            )
            if done.returncode != 0:
                slugs[term] = None
                output = (done.stderr + done.stdout).strip()
                problems.append(f"search for {term!r} failed: {output[-500:]}")
                continue
            slugs[term] = [row["m.slug"] for row in json.loads(done.stdout)["rows"]]
            if not slugs[term]:
                problems.append(f"search for {term!r} returned no rows")
        if slugs[pair[0]] != slugs[pair[1]]:
            problems.append(f"{pair[0]!r} and {pair[1]!r} rank differently")
        results["/".join(pair)] = slugs
    return {"ok": not problems, "problems": problems, "pairs": results}


def verify(  # noqa: PLR0913
    new_binary: str,
    new_root: str,
    graphs: list[str],
    baseline: dict[str, dict[str, int]],
    export_dir: Path,
    optimize_pending: dict[str, list[dict[str, Any]]],
    timings: dict[str, dict[str, float]],
) -> tuple[dict[str, GraphReport], dict[str, int], list[str]]:
    """Check every graph on the new root against what the old root held.

    Per graph: per-table row counts, every row's content, the storage format,
    and a clean index status. A table the rebuild schema declares but the old
    graph never had is expected EMPTY rather than absent: the export cannot
    contain rows for it, and a schema that grew a type since the graph was
    created would otherwise fail a rebuild whose every row matched.

    :returns: the per-graph report, each graph's format, and the graphs that
        failed any check.
    """
    LOG.info("=== 4/4 verify")
    report: dict[str, GraphReport] = {}
    formats: dict[str, int] = {}
    failed: list[str] = []
    for graph in graphs:
        started = time.monotonic()
        target = new_graph_target(new_root, graph)
        after, formats[graph] = read_snapshot(new_binary, target)
        before = baseline[graph]
        new_tables = sorted(set(after) - set(before))
        expected = before | dict.fromkeys(new_tables, 0)
        counts_ok = after == expected
        fingerprints = json.loads((export_dir / f"{graph}.rows.json").read_text())
        rows = compare_rows(fingerprints, stream_lines([new_binary, "export", *target]))
        indexes = index_problems(new_binary, new_root, graph)
        ok = counts_ok and rows["ok"] and not indexes and not optimize_pending[graph]
        timings[graph]["verify_seconds"] = round(time.monotonic() - started, 1)
        report[graph] = {
            "ok": ok,
            "before": before,
            "expected": expected,
            "after": after,
            "new_tables": new_tables,
            "missing_tables": sorted(set(expected) - set(after)),
            "changed_tables": sorted(
                t for t in set(expected) & set(after) if expected[t] != after[t]
            ),
            "rows": rows,
            "index_problems": indexes,
            "optimize_pending": optimize_pending[graph],
        }
        if not ok:
            failed.append(graph)
        LOG.info(
            "  %s %s: %d rows, %d row diffs, %d index problems",
            "OK  " if ok else "FAIL",
            graph,
            sum(after.values()),
            rows["missing"] + rows["extra"] + rows["changed"],
            len(indexes),
        )
    return report, formats, failed


def main() -> int:  # noqa: PLR0915
    """Run one full rebuild-and-verify pass, returning a process exit status."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    old_binary = env("OMNIGRAPH_OLD_BINARY")
    new_binary = env("OMNIGRAPH_NEW_BINARY", "omnigraph")
    server_binary = env("OMNIGRAPH_NEW_SERVER_BINARY", "omnigraph-server")
    render_groups = env("OMNIGRAPH_RENDER_GROUPS")
    old_root = env("OMNIGRAPH_OLD_ROOT").rstrip("/")
    new_root = env("OMNIGRAPH_NEW_ROOT").rstrip("/")
    actor = env("OMNIGRAPH_MIGRATION_ACTOR")
    cluster_yaml = Path(env("OMNIGRAPH_CLUSTER_CONFIG"))
    schema_dir = Path(env("OMNIGRAPH_SCHEMA_DIR"))
    export_dir = Path(env("OMNIGRAPH_EXPORT_DIR", "/tmp/export"))  # noqa: S108
    rebuild_dir = Path(env("OMNIGRAPH_REBUILD_DIR", "/tmp/rebuild"))  # noqa: S108
    region = env("AWS_REGION")

    if not NEW_ROOT_RE.match(new_root):
        sys.exit(
            f"!!! OMNIGRAPH_NEW_ROOT {new_root!r} is malformed — expected "
            "s3://<bucket>/fmt<N> with real digits"
        )
    # SAME BUCKET, DIFFERENT ROOT — not "new is inside old". The source is
    # whatever the cluster serves now, which after one cutover is already
    # `s3://bucket/fmt5`; requiring containment would then demand
    # `s3://bucket/fmt5/fmt6`, a nested root nobody serves. What actually has
    # to hold is that both live in the managed bucket, since the IRSA grant,
    # the backups and the object versioning are all keyed to it.
    if bucket_of(old_root) != bucket_of(new_root):
        sys.exit(
            f"!!! OMNIGRAPH_NEW_ROOT {new_root!r} is in a different bucket "
            f"from OMNIGRAPH_OLD_ROOT {old_root!r}. Rebuilding outside the "
            "managed bucket loses the IRSA grant and the backups."
        )
    if new_root == old_root:
        sys.exit(
            f"!!! OMNIGRAPH_OLD_ROOT and OMNIGRAPH_NEW_ROOT are both "
            f"{new_root!r} — the migration would export from the root it is "
            "writing to."
        )

    bucket, key = claim_verdict_key(old_root, new_root, region)

    wait_for_writers(
        parse_writer_cronjobs(env("OMNIGRAPH_WRITER_CRONJOBS")),
        parse_server_deployments(env("OMNIGRAPH_SERVER_DEPLOYMENTS")),
    )

    binaries: dict[str, str] = {}
    for label, binary in (
        ("old", old_binary),
        ("new", new_binary),
        ("new_server", server_binary),
    ):
        binaries[label] = (
            run([binary, "--version" if label == "new_server" else "version"])
            .stdout.strip()
            .replace("\n", " | ")
        )
        LOG.info("%s: %s", label, binaries[label])

    schemas = graph_schemas_from_cluster_config(cluster_yaml)
    if not schemas:
        sys.exit(f"!!! no graphs declared in {cluster_yaml} — nothing to migrate")
    graphs = list(schemas)
    load_actors = {load_actor(schema) for schema in schemas.values()}
    LOG.info("%d graph(s) to rebuild: %s", len(graphs), ", ".join(graphs))

    phases: dict[str, float] = {}
    started = time.monotonic()
    baseline, old_formats, timings = baseline_and_export(
        old_binary, old_root, graphs, export_dir
    )
    phases["export_seconds"] = round(time.monotonic() - started, 1)

    started = time.monotonic()
    tokens_file = rebuild_dir.parent / "migration-tokens.json"
    rebuild_dir.mkdir(parents=True, exist_ok=True)
    tokens = write_run_tokens(tokens_file, {actor, *load_actors})
    ledger_version = bootstrap(
        new_binary,
        new_root,
        rebuild_dir,
        cluster_yaml,
        schema_dir,
        actor,
        tokens_file,
        render_groups,
        region,
    )
    phases["bootstrap_seconds"] = round(time.monotonic() - started, 1)

    started = time.monotonic()
    with loopback_server(
        server_binary, rebuild_dir, tokens_file, tokens, len(graphs)
    ) as server:
        phases["server_start_seconds"] = round(time.monotonic() - started, 1)
        optimize_pending = load_and_index(server, schemas, actor, export_dir, timings)
    require_unlocked(new_binary, new_root, "the loopback server stopped")
    phases["load_and_index_seconds"] = round(time.monotonic() - started, 1)

    started = time.monotonic()
    report, new_formats, failed = verify(
        new_binary, new_root, graphs, baseline, export_dir, optimize_pending, timings
    )
    bm25: dict[str, Any] = (
        bm25_stem_pairs(new_binary, new_root)
        if BM25_GRAPH in graphs
        else {"ok": True, "problems": [], "pairs": {}}
    )
    phases["verify_seconds"] = round(time.monotonic() - started, 1)

    # THE FORMAT MUST HAVE ACTUALLY MOVED, on EVERY graph. Without this the Job
    # reports success when the two images share a format (so the outage
    # bought nothing), and when one graph is left behind on the old format (so
    # the cutover serves a cluster the new binary cannot open).
    format_problems = check_format_moved(old_formats, new_formats)

    verdict = {
        "ok": not failed and not format_problems and bool(bm25["ok"]),
        "status": "finished",
        "old_root": old_root,
        "new_root": new_root,
        "graphs": report,
        "old_internal_schema": old_formats,
        "new_internal_schema": new_formats,
        "format_problems": format_problems,
        "ledger_version": ledger_version,
        "bm25": bm25,
        "timings": {"phases": phases, "graphs": timings},
        "binaries": binaries,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    rendered = json.dumps(verdict, indent=2, sort_keys=True)
    VERDICT_PATH.write_text(rendered)
    # ALSO to stdout. The pod's filesystem is an emptyDir that goes away with
    # the container, and `kubectl exec`/`cp` cannot reach a completed pod — so
    # the file alone is unreadable by the time anyone wants it. The indented
    # copy is for a human reading `kubectl logs`; the marker line is the one
    # Loki keeps whole.
    LOG.info("migration verdict:\n%s", rendered)
    LOG.info(
        "%s %s",
        VERDICT_LOG_MARKER,
        json.dumps(verdict, sort_keys=True, separators=(",", ":")),
    )

    # Written whatever the outcome, with `ok` exactly as computed: a failed
    # run's verdict is the evidence for why, and the cutover script refuses
    # anything that is not ok. A write failure fails the Job even after a clean
    # verification, because the cutover script has nothing to read otherwise;
    # the marker line above still carries the verdict.
    try:
        put_object(bucket, key, rendered.encode(), region)
    except (OSError, urllib.error.URLError):
        LOG.exception(
            "could not write the verdict to s3://%s/%s. The rebuild itself "
            "is %s; the verdict is on the %s line above.",
            bucket,
            key,
            "verified" if verdict["ok"] else "NOT verified",
            VERDICT_LOG_MARKER,
        )
        return 1
    LOG.info("verdict written to s3://%s/%s", bucket, key)

    if not verdict["ok"]:
        for problem in format_problems:
            LOG.error("STORAGE FORMAT CHECK FAILED: %s", problem)
        for problem in bm25["problems"]:
            LOG.error("BM25 STEM CHECK FAILED: %s", problem)
        LOG.error(
            "VERIFICATION FAILED%s. The old root is untouched and the cluster "
            "still points at it — this is a clean stop. Do NOT repoint. The "
            "row fingerprints are on this pod at %s.",
            f" for: {', '.join(failed)}" if failed else "",
            export_dir,
        )
        return 1

    # Guaranteed uniform by check_format_moved above, so any one graph's value
    # speaks for all of them.
    verified_schema_version = next(iter(new_formats.values()))
    LOG.info(
        "All %d graph(s) rebuilt and verified at %s. NOT DONE YET — the "
        "cluster still serves the OLD root. To cut over:\n%s\nThen deploy "
        "the new image, verify, and soak before retiring the old root.",
        len(graphs),
        new_root,
        cutover_instructions(new_root.rsplit("/", 1)[-1], verified_schema_version),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
