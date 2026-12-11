"""The omnigraph data tier: a stateless ``omnigraph-server`` Deployment.

ADR-0009 (ol-infrastructure) decision point 2 / option 3: the data tier is a
plain Kubernetes ``Deployment`` (no PVC/StatefulSet — state lives entirely in
S3) reached by consumers (today, the ``witan`` MCPServer in the ``witan``
namespace) over the cluster network only, never exposed outside the cluster.
This mirrors the Redis-behind-vMCP precedent ``toolhive_swe`` uses for its own
stateful backend, except S3-backed so the pod itself needs no persistent
volume.

``omnigraph-server`` (an external Rust binary,
https://github.com/ModernRelay/omnigraph — not vendored in either repo) boots
from a ``--cluster <config-dir>`` pointing at a ``cluster.yaml`` (see
``docs/agent-memory.md`` "Remote Team Server" in agent-kit for the reference
CLI invocation this follows). That file is generated here as a ConfigMap
rather than hand-authored, so the S3 bucket name/region and graph list stay
in lockstep with the Pulumi-managed bucket.

A pre-deploy ``omnigraph cluster apply`` Job runs ahead of the Deployment on
every deploy, creating newly-declared graphs and applying schema updates to
existing ones from the schemas baked into the image. Nothing else reconciles a
live graph with a changed schema — a graph keeps whatever schema it was created
with — so without this step an image whose code reads a newly-added field fails
against the deployed graph. The server only serves the converged revision after
a restart, hence Job-then-Deployment ordering.

The Job and the Deployment's pod template carry the same
``ol.mit.edu/config-hash`` (cluster.yaml + image digest), which is what
keeps converge and restart in lockstep: any change the Job acts on also
restarts the server into it, including a cluster.yaml-only edit that leaves the
image untouched. That makes a config change a brief data-tier outage — this is
a single-replica ``Recreate`` Deployment — which is the deliberate trade for
never serving a config the store has already moved past.

The ``omnigraph-server`` image is built once and promoted unchanged through
CI -> QA -> Production by the ``omnigraph``/``pulumi-omnigraph`` Concourse
pipeline, which also owns the ``omnigraph-server`` ECR repository itself
(idempotent create-if-missing on every build) rather than this stack
creating it — a single repo can't be owned by three independent per-env
Pulumi stacks. This stack instead pins the Deployment's image by digest,
read from ``OMNIGRAPH_DOCKER_SHA`` (set by the build job via the
pulumi-provisioner's ``env_vars_from_files``).
"""

import hashlib
import json
from collections.abc import Mapping
from typing import NamedTuple

import pulumi
import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
import yaml
from pulumi import Output, ResourceOptions

from ol_infrastructure.applications.omnigraph.cluster_config import (
    BRIDGE_SCHEMA_FILE,
    CODE_SCHEMA_FILE,
    build_cluster_graphs,
    build_cluster_policies,
    require_withheld_graphs_removable,
)
from ol_infrastructure.applications.omnigraph.image_schema import (
    ImageSchemaUnavailableError,
    check_http_api_contract,
    read_image_internal_schema_range,
)
from ol_infrastructure.applications.omnigraph.lock_handoff import (
    MIGRATION_ARMED_ANNOTATION,
    create_lock_handoff,
    create_plan_gate,
    uses_persisted_lock,
    validate_graph_removal_allowlist,
)
from ol_infrastructure.applications.omnigraph.maintenance import (
    DEFAULT_CLEANUP_ISO_WEEKDAYS,
    DEFAULT_MAINTENANCE_SCHEDULE,
    OmnigraphMaintenance,
    create_maintenance,
    create_maintenance_window,
)
from ol_infrastructure.applications.omnigraph.storage import (
    next_written_internal_schema,
    storage_uri_for,
    validate_image_internal_schema,
)
from ol_infrastructure.components.applications.eks import OLEKSAuthBinding
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.components.services.vault import OLVaultK8SSecret
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION
from ol_infrastructure.lib.ol_types import AWSBase
from ol_infrastructure.lib.pulumi_helper import StackInfo, format_docker_image_ref

OMNIGRAPH_SERVER_SERVICE_NAME = "omnigraph-server"
# The ECR repository the Concourse build pushes to, shared across all three
# environments. Spelled the same as the service name but not derived from it:
# one is a Kubernetes object name, the other a registry path. Both the image
# reference and the storage-format check read it from here, because a mismatch
# between the two fails SILENTLY: ECR answers ImageNotFound, which the check
# treats as a pre-label image and skips, turning the gate off with nothing
# failing.
OMNIGRAPH_SERVER_ECR_REPOSITORY = "omnigraph-server"
OMNIGRAPH_SERVER_PORT = 8080
OMNIGRAPH_SERVICE_ACCOUNT_NAME = "omnigraph-server"

# Mount path for the generated cluster.yaml ConfigMap (--cluster <config-dir>
# expects schema.pg alongside it — see CLUSTER_CONFIG_DIR below) and for the
# actor-tokens Secret (OMNIGRAPH_SERVER_BEARER_TOKENS_FILE), matching the
# WITAN_ACTOR_TOKENS_FILE mount witan itself uses in mcp_servers.py so both
# processes read the *same* generated artifact per agent-kit ADR-0004 D3.
CLUSTER_CONFIG_DIR = "/etc/omnigraph/cluster"
ACTOR_TOKENS_MOUNT_PATH = "/etc/omnigraph/actor-tokens"  # pragma: allowlist secret
ACTOR_TOKENS_FILENAME = "tokens.json"  # pragma: allowlist secret

# Actor recorded in the commit ledger for the converge job's direct-engine
# writes. cluster.yaml declares no `policy:` block today, so omnigraph does not
# *require* an actor — this is passed for an attributable audit trail, and so
# that if a policy bundle is added later the job fails loudly (denied) rather
# than silently writing as nobody. Matches the break-glass identity in
# agent-kit ADR-0005 path (b).
CLUSTER_APPLY_ACTOR = "svc-witan-admin"
# The witan CI indexer's and view reaper's actor. The plan gate and the boot
# also delete code-graph branch views as this actor, because the code-graph
# and bridge policies grant `branch_delete` to witan-ci and not witan-admin.
WITAN_CI_ACTOR_ID = "svc-witan-ci"

# ── Server resource envelope ─────────────────────────────────────────────────
#
# Named rather than inlined because the per-actor admission caps below are
# derived from the memory limit, and a limit raised without revisiting the caps
# would silently leave them mis-sized.
#
# DEFAULTS, overridable per stack with `omnigraph:server_memory_request` and
# `omnigraph:server_memory_limit`, because the environments do not use memory
# alike. omnigraph 0.14 gives every graph its own Lance session with Lance
# 13.0.0's default caches (6 GiB index + 1 GiB metadata, DEFAULT_INDEX_CACHE_SIZE
# and DEFAULT_METADATA_CACHE_SIZE) and has no setting to shrink them, so no
# server setting holds the process under this limit. What a pod holds follows
# the write pattern. QA peaked at 338 MiB in the 14 days to 2026-11-05. Production
# was OOMKilled on each of the four days from 2026-11-02 to 11-05. Each day one
# actor committed one code_store_mutate every ~3.5s to a single long-lived
# branch, and the working set (anonymous RSS, not page cache) stepped from
# ~100-280 MiB to 1.5-1.9 GiB within 1-3 hours, then sat there until other
# writers pushed it over 2 GiB.
DEFAULT_SERVER_MEMORY_REQUEST = "512Mi"
DEFAULT_SERVER_MEMORY_LIMIT = "2Gi"

# How long the server drains in-flight requests after SIGTERM, and the pod's
# grace around that. See termination_grace_period_seconds on the Deployment.
SERVER_SHUTDOWN_GRACE_SECONDS = 120
SERVER_TERMINATION_GRACE_SECONDS = SERVER_SHUTDOWN_GRACE_SECONDS + 5
# How much longer than that grace a booting pod waits for another server pod to
# exit (OMNIGRAPH_PEER_WAIT_SECONDS): the time the kubelet takes to remove the
# pod object. A ReplicaSet starts the replacement for a deleted or evicted pod
# while that pod is still terminating, so the wait has to cover the whole grace
# (agent-kit `docker/omnigraph_server_entrypoint.py` peer_wait_seconds). The
# wait runs before the converge, inside the startupProbe's budget.
PEER_EXIT_MARGIN_SECONDS = 15
SERVER_PEER_WAIT_SECONDS = SERVER_TERMINATION_GRACE_SECONDS + PEER_EXIT_MARGIN_SECONDS

# The startupProbe's timing. See startup_probe on the Deployment for how the
# default budget (135s) was sized.
STARTUP_PROBE_INITIAL_DELAY_SECONDS = 20
STARTUP_PROBE_PERIOD_SECONDS = 5
DEFAULT_STARTUP_PROBE_FAILURE_THRESHOLD = 24
DEFAULT_BOOT_BUDGET_SECONDS = (
    STARTUP_PROBE_INITIAL_DELAY_SECONDS
    + (DEFAULT_STARTUP_PROBE_FAILURE_THRESHOLD - 1) * STARTUP_PROBE_PERIOD_SECONDS
)
# Room a raised boot budget's rollout gets beyond the old pod's termination
# grace and the new pod's boot, for scheduling and the image pull.
BOOT_ROLLOUT_SLACK_SECONDS = 300


def startup_probe_failure_threshold(
    boot_budget_seconds: int | None, peer_wait_seconds: int
) -> int:
    """Return the startupProbe failure threshold that gives a boot this long.

    The Nth failure lands at initial_delay + (N-1) x period, so this is the
    smallest N whose kill comes at or after the peer wait plus the boot.

    :param boot_budget_seconds: ``omnigraph:boot_budget_seconds``, or ``None``
        for the default budget.
    :param peer_wait_seconds: how long the entrypoint may wait for another
        server pod to exit before it boots; 0 where it does not wait.
    :raises ValueError: when the budget is shorter than the default, which
        would kill a healthy boot.
    :returns: the probe's ``failure_threshold``.
    :rtype: int
    """
    if boot_budget_seconds is None:
        boot_budget_seconds = DEFAULT_BOOT_BUDGET_SECONDS
    elif boot_budget_seconds < DEFAULT_BOOT_BUDGET_SECONDS:
        msg = (
            f"omnigraph:boot_budget_seconds={boot_budget_seconds} is shorter "
            f"than the default {DEFAULT_BOOT_BUDGET_SECONDS}s. It exists to "
            "lengthen a boot, e.g. one whose cluster apply deletes a graph."
        )
        raise ValueError(msg)
    after_first_probe = (
        peer_wait_seconds + boot_budget_seconds - STARTUP_PROBE_INITIAL_DELAY_SECONDS
    )
    # Integer ceiling division: exact for any budget, unlike float division.
    return (
        after_first_probe + STARTUP_PROBE_PERIOD_SECONDS - 1
    ) // STARTUP_PROBE_PERIOD_SECONDS + 1


# ── Per-actor admission caps ─────────────────────────────────────────────────
#
# omnigraph-server admits writes per actor and 429s (with Retry-After) over the
# limit; Cedar authz runs first, so this is a resource guard, not an authz one.
# Both env vars are confirmed present in the 0.8.1 server binary.
#
# WHY THE DEFAULTS ARE WRONG FOR THIS DEPLOYMENT, specifically the byte cap.
# The upstream default is 4 GiB of in-flight bytes per actor — twice the
# default memory limit, and equal to Production's. A cap at or above the limit
# can never bind: the pod OOMKills before admission control ever declines a
# write, which turns a designed backpressure signal (429 + client retry,
# already implemented in agent-kit's OmnigraphClient) into a hard restart of a
# single-replica Recreate Deployment. The cap is only useful below the memory
# limit, so it has to be set here.
#
# SIZING. The cap is PER ACTOR, so total in-flight bytes are (concurrent
# actors x cap) up to the server's global byte cap (OMNIGRAPH_GLOBAL_BYTES_MAX,
# 256 MiB by default in the 0.14 server's workload.rs). Sized against
# realistic peak concurrency rather than the worst case: a handful of agent
# sessions plus svc-witan-ci, call it 4 concurrent writers; reserving ~768 MiB
# of the 2 GiB for the server's own working set and Lance buffers leaves
# ~1.25 GiB to share, so ~320 MiB each, rounded down to 256 MiB. The pod's
# memory limit remains the real backstop for a concurrency spike beyond that —
# this bounds the single-runaway-actor case, which is the one that actually
# shows up (a CI reindex streaming a large NDJSON load).
#
# The ~768 MiB reserve turned out low for Production, where the server's own
# working set reached 1.9 GiB, so that stack runs a larger limit (see the
# comment on DEFAULT_SERVER_MEMORY_LIMIT). That doesn't move this 256 MiB.
#
# ★ THE COUNT IS NOW SIZED AGAINST THE DEADLINE, NOT AGAINST MEMORY. ★
# It was 8, derived from this pod's memory limit and described as "far above any
# legitimate single-user pattern" — true of memory, false of time, and time is
# what kills these calls. MEASURED 2026-08-12 against the CI data tier directly
# (port-forward to svc/omnigraph-server, N threads released from a barrier, no
# vMCP and no APISIX in the path), single-row inserts into a 1,045-row graph:
#
#     n=1  wall  3.45s      n=4  wall 15.54s      n=8  wall 51.08s, p50 33.29s
#     n=2  wall  6.49s      n=6  wall 31.20s
#
# Writes are strictly serialised per graph and get *worse* per write as writers
# are added (throughput falls 0.31 → 0.16 req/s), because one single-row insert
# is a full Lance commit against S3 plus a FilteredRead of the whole table. The
# tool call carrying a write is cut at 30s by three hardcoded ToolHive constants
# (tk-toolhive-s-vmcp-operational-timeouts-crd-field-i-c44c7a), so:
#
#   at 4, every admitted write still lands inside the deadline
#   at 6, the slowest is already past it
#   at 8 — exactly the old cap — the MEDIAN is past it, and the server admitted
#          all eight and 429'd none. It queued them for 51 seconds instead.
#
# A cap that admits work it cannot serve is doing the opposite of its job: what
# the caller gets is not a slow write but a 502 whose outcome nobody can
# determine (tk-a-502-from-the-deployed-witan-does-not-mean-the--f76dcb).
#
# CAVEAT, deliberately accepted: the serialisation is per GRAPH while this cap
# is per ACTOR, so an actor writing to several graphs at once is bound more
# tightly than the store requires (4 across two graphs would have completed in
# parallel). That direction is safe — a 429 with Retry-After is unambiguous and
# the client retries it — and the case that matters, many writers on the shared
# `council` graph, is bound correctly.
#
# ★ AND A PER-ACTOR CAP CANNOT BOUND A MULTI-USER SERVICE AT ALL. Ten users at
# one write each is ten in flight, past the knee, with every per-actor cap
# satisfied. The global bound lives client-side in agent-kit's OmnigraphClient
# (`_REMOTE_WRITE_MAX_INFLIGHT`, per graph, in the single-replica witan MCP pod
# every user's write passes through). This cap is the backstop beneath it, for
# the paths that do not go through that process — the CLI subprocess transport,
# the migration Job, any other client.
#
# Revisit from observed 429 rates and in-flight-byte peaks once the shared
# service has metrics (tk-observability-for-shared-witan-service-ad3dba). The
# client CAN now read the Retry-After header over the HTTP transport (it is the
# omnigraph *CLI* that discards response headers), and refuses immediately
# rather than sleeping when the hint is longer than its own deadline allows —
# so a Retry-After well above ~4s reaches users as an error, not as a wait.
#
# ★ DEFAULTS, not settings. Both are overridable per environment via
# `omnigraph:per_actor_inflight_max` / `per_actor_bytes_max` stack config (see
# __main__.py). Named DEFAULT_ so nothing reads the module constant and believes
# it knows what a running cluster is configured with — the env var on the
# Deployment is the source of truth, and `kubectl set env` is a legitimate way
# to move it in an incident ahead of committing the config.
DEFAULT_PER_ACTOR_INFLIGHT_MAX = 4
DEFAULT_PER_ACTOR_BYTES_MAX = 256 * 1024 * 1024

# ── Startup behaviour on an unopenable graph ─────────────────────────────────
#
# DECISION: leave OMNIGRAPH_REQUIRE_ALL_GRAPHS unset (i.e. keep the default
# quarantine behaviour). Setting it was proposed when this cluster served one
# graph, where quarantine's failure mode is a silent brownout — pod Ready,
# /healthz 200, /graphs empty, every real request 404ing — and all-or-nothing
# startup would have made that loud.
#
# That premise no longer holds. build_cluster_graphs now declares `council`,
# `code-bridge`, and one `code-<repo>` graph per managed repo, which is exactly
# the multi-graph condition the original note named as the reversal trigger.
# All-or-nothing would mean one unopenable per-repo code graph — the least
# critical and most numerous kind, rebuildable by a reindex — takes down the
# memory/task/workflow graph the entire team's agents depend on. Quarantine
# gets the blast radius right: a broken code graph costs that repo's code
# lookups and nothing else.
#
# The brownout risk quarantine leaves behind is real but narrower than it was:
# it now only matters for `council` specifically, and the fix is a probe or
# alert that distinguishes "serving" from "serving the graph that matters",
# which /healthz structurally cannot (and /graphs cannot substitute for — it is
# auth-gated behind a graph_list grant on Server::"root", so it is not usable
# as a kubelet probe). That belongs with the service's monitoring, not with a
# startup flag that trades a narrow failure for a broad one — see
# tk-observability-for-shared-witan-service-ad3dba.
#
# omnigraph 0.11's unauthenticated /readyz does not change this. It reports
# `quarantined_graph_count` but not which graph, and it answers 200 with any
# number quarantined; only draining turns it 503 (server_ready in
# crates/omnigraph-server/src/handlers.rs at v0.11.0). The readiness probe
# below is on it because upstream names it the readiness endpoint, not
# because it detects quarantine.
#
# Nor does 0.13's. It is 503 while any graph is still loading, and after
# startup it is 200 as long as one graph is ready. Measured on 0.13.0 with one
# of four graphs' storage missing: 200, `"status":"degraded"`,
# `ready_graph_count` 3, `blocked_graph_count` 1 (the 0.11 field
# `quarantined_graph_count` is gone). So one blocked code graph still leaves
# the pod Ready, which is the blast radius chosen above. Two things did
# change: a blocked graph is not retried until the next restart, and the
# startup line's `graph_count` now counts declared graphs, blocked ones
# included, so it no longer drops. The per-graph signal is the WARN line
# `graph blocked during startup graph_id=<id>`.
#
# REVISIT IF: the cluster ever collapses back to serving `council` alone, or
# the server grows a per-graph health signal a readiness probe can reach
# unauthenticated.

# Fixed ConfigMap name, referenced both by the ConfigMap's own metadata and by
# the Deployment's volume. The Deployment uses this constant rather than
# `cluster_configmap.metadata.name` deliberately: the ConfigMap is replaced on
# every `data` change, which makes that Output unknown at preview time and
# reports the Deployment as replaced too — a replacement that would never
# actually be needed, since the name is pinned and therefore identical across
# the replacement. `depends_on` still orders the two.
CLUSTER_CONFIGMAP_NAME = "omnigraph-cluster-config"


def omnigraph_server_addr(namespace: str) -> str:
    """Return the in-cluster HTTP address witan's MCPServer talks to."""
    return (
        f"http://{OMNIGRAPH_SERVER_SERVICE_NAME}.{namespace}"
        f".svc.cluster.local:{OMNIGRAPH_SERVER_PORT}"
    )


def _read_image_internal_schema(
    image_ref: str, region: str
) -> tuple[int | None, int | None, int | None]:
    """Read the storage-format labels off the deploying image, or warn and skip.

    :param image_ref: The omnigraph-server image this deploy runs.
    :param region: AWS region the ECR repository lives in.
    :returns: ``(oldest served, written, cluster floor)`` as
        ``read_image_internal_schema_range`` returns it, or all ``None`` when
        the labels could not be read.
    :rtype: tuple[int | None, int | None, int | None]
    """
    try:
        return read_image_internal_schema_range(
            OMNIGRAPH_SERVER_ECR_REPOSITORY, image_ref, region
        )
    except ImageSchemaUnavailableError as exc:
        pulumi.log.warn(f"skipping the image storage-format check: {exc}")
        return None, None, None


class OmnigraphDataTier(NamedTuple):
    """Handles to the provisioned data-tier resources for depends_on wiring."""

    bucket: OLBucket
    image_repository: str
    service: kubernetes.core.v1.Service
    deployment: kubernetes.apps.v1.Deployment
    # ``None`` while a storage-format migration is armed: the Job runs the NEW
    # image and can only fail against the OLD root, and the Deployment
    # depends_on it, so creating it during a migration guarantees a failed
    # update. It comes back at cutover, when the new root is what is served.
    cluster_apply_job: kubernetes.batch.v1.Job | None
    # The read-only `cluster plan` gate that takes the apply Job's place on a
    # format whose writers keep the lock. ``None`` on an older format, and
    # while a migration is armed, for the reason above.
    plan_gate_job: kubernetes.batch.v1.Job | None
    maintenance: OmnigraphMaintenance
    # The resolved cluster storage root (bucket + any storage_prefix), so the
    # program can export what is actually being served rather than the config
    # knob that shaped it.
    storage_uri: Output[str]
    # The fully-resolved image ref this deploy runs, digest and all. Exposed
    # rather than recomputed by callers so anything that must run the SAME
    # binary as the server — the storage-format migration Job loads with it —
    # cannot drift onto a different one.
    server_image: str | Output[str]
    # The highest storage format an image deployed onto this root writes, for
    # the stack to export, by root. See next_written_internal_schema.
    written_internal_schema: dict[str, int]


def create_data_tier(  # noqa: PLR0913
    stack_info: StackInfo,
    namespace: str,
    k8s_global_labels: dict[str, str],
    aws_config: AWSBase,
    auth_binding: OLEKSAuthBinding,
    actor_tokens_secret_name: str,
    actor_tokens_secret: OLVaultK8SSecret,
    managed_repos: list[str],
    optimize_schedule: str,
    cleanup_schedule: str,
    cleanup_older_than: str,
    storage_prefix: str = "",
    internal_schema_version: int | None = None,
    migrate_to_prefix: str = "",
    per_actor_inflight_max: int = DEFAULT_PER_ACTOR_INFLIGHT_MAX,
    per_actor_bytes_max: int = DEFAULT_PER_ACTOR_BYTES_MAX,
    graph_removal_allowlist: list[str] | None = None,
    withheld_graphs: list[str] | None = None,
    boot_budget_seconds: int | None = None,
    maintenance_schedule: str = DEFAULT_MAINTENANCE_SCHEDULE,
    cleanup_iso_weekdays: tuple[int, ...] = DEFAULT_CLEANUP_ISO_WEEKDAYS,
    cleanup_keep: int | None = None,
    *,
    suspend_maintenance: bool = False,
    migration_armed: bool = False,
    deployed_written_internal_schema: Mapping[str, float] | None,
    storage_restored_to_format: int | None,
    deployed_witan_http_api_contracts: list[str] | None,
    server_memory_request: str = DEFAULT_SERVER_MEMORY_REQUEST,
    server_memory_limit: str = DEFAULT_SERVER_MEMORY_LIMIT,
) -> OmnigraphDataTier:
    """Provision the S3 bucket, IRSA policy, ECR repo, ConfigMap, and Deployment.

    ``storage_prefix`` moves the cluster's storage root to a prefix inside the
    managed bucket (``s3://<bucket>/<prefix>``) instead of the bucket root. It
    exists for the storage-format migration in
    ``docs/omnigraph-storage-format-upgrade-runbook.md``, where the graphs are
    rebuilt under a new root and the cluster is then repointed at it, leaving
    the old root intact as the rollback. Empty (the default) means the bucket
    root, which is the steady state.

    ``internal_schema_version`` and ``migrate_to_prefix`` are not used to build
    anything — they are what the deploying image's declared storage format is
    checked against, below. They are passed here rather than checked in
    ``__main__`` because this is where the image reference is resolved.

    ``per_actor_inflight_max`` / ``per_actor_bytes_max`` default to the measured
    constants above and exist as parameters so a stack can retune admission
    control from config. The defaults were derived from one measurement of one
    environment; QA and Production have different graph sizes and therefore a
    different knee, and the write cost itself is expected to move (upstream
    task tk-upstream-omnigraph-a-single-row-insert-costs-a-f-eeeae3). Retuning
    should be a `pulumi config set` away, not a code change.

    ``server_memory_request`` / ``server_memory_limit`` size the server
    container. They default to the envelope CI and QA run in; see
    DEFAULT_SERVER_MEMORY_LIMIT for why Production needs more.

    ``graph_removal_allowlist`` names the graphs the server entrypoint may
    delete when ``cluster.yaml`` stops declaring them. Only read once the
    served format is one whose binaries delete on apply (0.13, format 14).

    ``withheld_graphs`` leaves graphs out of ``cluster.yaml``, its policy
    bundles and the maintenance window's graph list, to rebuild a graph
    whose schema change cannot be migrated in place. See
    ``build_cluster_graphs``.

    ``boot_budget_seconds`` lengthens the startupProbe's budget, and the
    Deployment's progress deadline and Pulumi's wait with it, for a deploy
    whose boot apply runs long (e.g. the delete of a withheld graph). ``None``
    keeps the default 135s and leaves the Deployment spec unchanged.

    ``maintenance_schedule`` and ``cleanup_iso_weekdays`` set the nightly stop
    window that replaces the optimize and cleanup sweeps on that format, and
    ``optimize_schedule`` / ``cleanup_schedule`` are then unused. See
    ``maintenance.create_maintenance_window``. ``cleanup_keep`` is read only
    by that window.

    ``deployed_witan_http_api_contracts`` is the witan stack's
    ``witan_http_api_contracts`` output. The server image's HTTP contract is
    checked against it; see
    ``image_schema.check_http_api_contract``.
    """
    # The bucket is named for its tenant (witan's graphs), not the omnigraph
    # service — omnigraph is generic and a future second instance would get its
    # own tenant-named bucket rather than colliding on an omnigraph-named one.
    bucket_name = f"ol-data-witan-{stack_info.env_suffix}"
    omnigraph_bucket = OLBucket(
        f"omnigraph-bucket-{stack_info.env_suffix}",
        S3BucketConfig(
            bucket_name=bucket_name,
            versioning_enabled=True,
            # omnigraph's `cleanup` and `optimize` delete Lance objects on
            # every run, and storage-format cutovers retire whole roots, so
            # without this every removed object stays billed as a noncurrent
            # version. 30 days keeps version-id undelete available as a
            # restore path for a bad cleanup run; the runbooks' explicit
            # `aws s3 sync` backups remain the primary rollback.
            noncurrent_version_expiration_days=30,
            tags=aws_config.tags,
        ),
    )

    # The bucket ARN is only known as an Output, so the IAM policy is built
    # after the fact and attached to the IRSA role directly — the same
    # pattern clickhouse/__main__.py uses for its own OLBucket-backed IRSA
    # grant (iam_policy_document=None on the OLEKSAuthBinding config).
    omnigraph_s3_policy_json: Output[str] = Output.all(
        bucket_arn=omnigraph_bucket.bucket_v2.arn
    ).apply(
        lambda args: json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "s3:GetObject",
                            "s3:PutObject",
                            "s3:DeleteObject",
                            "s3:ListBucket",
                            "s3:GetBucketLocation",
                            "s3:AbortMultipartUpload",
                            "s3:ListMultipartUploadParts",
                        ],
                        "Resource": [
                            args["bucket_arn"],
                            f"{args['bucket_arn']}/*",
                        ],
                    }
                ],
            }
        )
    )
    omnigraph_s3_iam_policy = aws.iam.Policy(
        f"omnigraph-s3-iam-policy-{stack_info.env_suffix}",
        path=f"/ol-data/omnigraph-s3-iam-policy-{stack_info.env_suffix}/",
        policy=omnigraph_s3_policy_json,
    )
    aws.iam.RolePolicyAttachment(
        f"omnigraph-s3-iam-policy-attachment-{stack_info.env_suffix}",
        policy_arn=omnigraph_s3_iam_policy.arn,
        role=auth_binding.irsa_role.name,
    )

    # The ``omnigraph-server`` ECR repository is created (idempotently) by the
    # Concourse build job on every push, not managed here — see this module's
    # docstring. One repo is shared across CI/QA/Production (same AWS
    # account); the image is pinned by digest (OMNIGRAPH_DOCKER_SHA, set by
    # the build job) so a new push actually changes this stage's Deployment
    # pod spec.
    omnigraph_aws_account = aws.get_caller_identity()
    image_repository = (
        f"{omnigraph_aws_account.account_id}.dkr.ecr.{aws_config.region}"
        f".amazonaws.com/{OMNIGRAPH_SERVER_ECR_REPOSITORY}"
    )
    omnigraph_server_image = format_docker_image_ref(image_repository, "OMNIGRAPH")

    # ★ DOES THIS IMAGE READ THE FORMAT THIS CLUSTER SERVES? Until agent-kit
    # stamped the format onto the image, nothing here could answer that, and
    # the answer arrived as a cluster-apply Job failing three times mid-deploy
    # (CI 2026-09-16, builds 187/188/189). Reading the label makes it a preview
    # failure instead. A label that cannot be read is NOT a failure — an image
    # predating the label, or a run without ECR access, warns and skips, since
    # refusing those would make a rollback impossible.
    (
        image_min_internal_schema,
        image_internal_schema,
        image_min_cluster_internal_schema,
    ) = _read_image_internal_schema(omnigraph_server_image, aws_config.region)
    validate_image_internal_schema(
        image_internal_schema,
        internal_schema_version,
        migrate_to_prefix,
        migration_armed=migration_armed,
        image_min_internal_schema=image_min_internal_schema,
        image_min_cluster_internal_schema=image_min_cluster_internal_schema,
    )
    # ★ CAN THE WITAN THAT IS RUNNING TALK TO THIS SERVER? A contract bump
    # deployed ahead of witan fails every witan graph call until witan catches
    # up (Production 2026-11-04). The witan stack exports its contracts only
    # once its Deployment has rolled, so this reads what is serving, not what
    # is queued. Unreadable labels skip, as above.
    if skipped := check_http_api_contract(
        omnigraph_server_image, deployed_witan_http_api_contracts, aws_config.region
    ):
        pulumi.log.warn(f"skipping the HTTP-contract check: {skipped}")
    written_internal_schema = next_written_internal_schema(
        deployed_written_internal_schema,
        storage_prefix,
        image_internal_schema,
        migration_armed=migration_armed,
        restored_to=storage_restored_to_format,
    )
    # Exported here, before any resource that runs the image is registered,
    # and not at the end of __main__. A failed update still writes the
    # outputs registered so far, but a program exception between the
    # Deployment and a later export would roll the new image with the old
    # mark, letting an older image back onto a root the new one has written.
    # Read back by the next deploy as deployed_written_internal_schema.
    pulumi.export("written_internal_schema", written_internal_schema)

    # cluster.yaml — the Layer-1 (memory/task/workflow) `council` graph,
    # organization-wide, plus the `code-bridge` graph and one `code-<repo>`
    # graph per managed repo (see build_cluster_graphs).
    # None of the three schema files are sourced here — this Pulumi program has
    # no access to agent-kit's working tree at apply time. All are baked into
    # the omnigraph-server image at build time under ``{CLUSTER_CONFIG_DIR}``
    # by agent-kit's docker/omnigraph-server.Dockerfile. The ConfigMap volume
    # below is mounted with ``sub_path`` so it overlays only the single
    # ``cluster.yaml`` file and leaves those baked-in schemas visible alongside
    # it, rather than replacing the whole directory.
    cluster_graphs = build_cluster_graphs(managed_repos, withheld_graphs)
    # Graphs whose non-main branches are derived views (witan-code's per-writer
    # branch indexes, which the next index rebuilds), so the boot may delete
    # them when omnigraph refuses a schema change on a graph with branches.
    # Derived from the declared graphs rather than configured, so a withheld
    # graph never reaches the entrypoint, which refuses an id cluster.yaml does
    # not declare. Never the council graph: its branches hold data.
    branch_drop_graphs = sorted(
        graph
        for graph, spec in cluster_graphs.items()
        if spec["schema"] in (CODE_SCHEMA_FILE, BRIDGE_SCHEMA_FILE)
    )
    removable_graphs = validate_graph_removal_allowlist(
        [] if graph_removal_allowlist is None else graph_removal_allowlist,
        list(cluster_graphs),
    )
    require_withheld_graphs_removable(
        [] if withheld_graphs is None else withheld_graphs, removable_graphs
    )
    # Whether the served format is 0.12+'s, where every writer keeps the
    # root's exclusive lock after it exits. Keyed on the served format rather
    # than on a separate switch: `internal_schema_version` moves to 14 in the
    # cutover change, with the image that needs all of this.
    persisted_lock = uses_persisted_lock(internal_schema_version)
    # Storage root. Normally the bucket root; `omnigraph:storage_prefix` moves
    # it to a prefix *inside* that same bucket, which is what a storage-format
    # migration needs (docs/omnigraph-storage-format-upgrade-runbook.md).
    #
    # Deliberately a prefix rather than a full URI: the bucket, its IAM policy
    # and the IRSA grant above stay keyed to the derived name no matter what
    # this is set to. A free-form URI could point the cluster at a bucket
    # nothing has granted access to, and the failure would land mid-migration.
    # `cluster validate` would not catch it either — it accepts any storage
    # string, including an empty one.
    storage_uri: Output[str] = omnigraph_bucket.bucket_v2.bucket.apply(
        lambda name: storage_uri_for(name, storage_prefix)
    )
    cluster_name = f"mitodl-witan-{stack_info.env_suffix.lower()}"
    # Appended after `graphs`, preserving the existing key order exactly: the
    # ConfigMap's content feeds the config hash that restarts the server, so
    # reordering keys would bounce the data tier on a deploy that changed
    # nothing.
    cluster_policies = build_cluster_policies(cluster_graphs)
    cluster_yaml_content: Output[str] = storage_uri.apply(
        lambda uri: yaml.dump(
            {
                "version": 1,
                "metadata": {"name": cluster_name},
                "state": {"backend": "cluster"},
                "storage": uri,
                "graphs": cluster_graphs,
                "policies": cluster_policies,
            },
            sort_keys=False,
        )
    )
    cluster_configmap = kubernetes.core.v1.ConfigMap(
        f"omnigraph-omnigraph-cluster-config-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=CLUSTER_CONFIGMAP_NAME,
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        data={"cluster.yaml": cluster_yaml_content},
        # pulumi-kubernetes treats a ConfigMap `data` change as force-new, and
        # normally relies on auto-naming so the replacement can be created
        # before the old one is deleted. `metadata.name` is pinned here (the
        # Deployment's volume references it by name), which disables
        # auto-naming — so the default create-before-delete collides with the
        # live object and the update fails with "configmaps
        # omnigraph-cluster-config already exists". Delete first instead.
        #
        # Safe despite the Deployment mounting this: the mount uses `sub_path`,
        # and sub-path volume mounts never receive ConfigMap updates, so the
        # running pod holds its own copy of cluster.yaml either way. A changed
        # graph list reaches the server on the pod restart that the config-hash
        # annotation on the Deployment's pod template forces — same hash the
        # converge Job carries, so apply and restart always move together.
        opts=ResourceOptions(delete_before_replace=True),
    )

    # ── Pre-deploy schema convergence ────────────────────────────────────────
    #
    # `omnigraph cluster apply` creates any newly-declared graph and applies
    # schema updates to the existing ones, from the schemas baked into this very
    # image. It is the *only* thing that reconciles a live graph with a changed
    # schema: a graph is created with whatever schema it was born with, and
    # nothing re-reads the file afterwards. Without this, adding a field in
    # agent-kit (e.g. `WorkflowSession.superseded_by`) ships an image whose code
    # selects a column the store has never heard of, and every read of that type
    # fails against the deployed graph.
    #
    # Ordered before the Deployment (its depends_on, below) because omnigraph
    # only picks up the applied revision on an `omnigraph-server --cluster`
    # restart — converge first, then let the rollout restart into it. This is
    # the "cluster apply step" the ConfigMap comment above already refers to.
    #
    # Runs as a Job rather than an initContainer so it executes once per deploy
    # rather than once per pod restart (crashloop, eviction, node drain), and so
    # a convergence failure surfaces as a failed Job that blocks the rollout
    # instead of a pod stuck in Init.
    # Full digest, matching the `ol.mit.edu/config-hash` convention in
    # components/services/k8s.py — an annotation value has no length pressure,
    # so there is nothing to buy by truncating.
    cluster_apply_hash: Output[str] = Output.all(
        cluster_yaml=cluster_yaml_content, image=omnigraph_server_image
    ).apply(
        lambda args: hashlib.sha256(
            f"{args['cluster_yaml']}\n{args['image']}".encode()
        ).hexdigest()
    )
    # ★ NOT CREATED WHILE A MIGRATION IS ARMED. `cluster apply` runs the NEW
    # image against whatever root is currently SERVED, which during a
    # migration is still the old one — so it refuses the format and the Job
    # exhausts its backoff, failing the whole update. Observed on CI
    # 2026-09-16 (builds 187/188/189). Skipping it also keeps the resource
    # out of a `--target`ed migration apply, which otherwise cannot run at
    # all in a stack that has never created it: Pulumi refuses to let the
    # maintenance CronJobs acquire a new depends_on edge to a resource
    # outside the target list (hit on Production, whose state had no
    # cluster-apply resource). At cutover the knobs clear, this is created,
    # and it converges the schemas against the new root.
    #
    # ★ NOR ON A FORMAT WHOSE WRITERS KEEP THE LOCK (0.12 and later). There the
    # running server holds the root's exclusive lock, so a direct apply beside
    # it is refused with `state_lock_held` and this Job could only fail the
    # deploy. The entrypoint applies instead, on every boot, under the lock it
    # has just taken over (lock_handoff.py). `plan_gate_job` below takes this
    # slot there.
    #
    # No OMNIGRAPH_BRANCH_DROP_ALLOWLIST here: only the entrypoint and the plan
    # gate read it, and this Job runs `omnigraph` directly. Nor can it meet a
    # 0.15 binary's branch refusal: 0.15 opens formats 14 and up, so
    # validate_image_internal_schema refuses it against the pre-14 root this
    # Job is limited to.
    cluster_apply_job = (
        None
        if migration_armed or persisted_lock
        else kubernetes.batch.v1.Job(
            f"omnigraph-cluster-apply-{stack_info.env_suffix}",
            # Deliberately unnamed (Pulumi auto-naming): a Job's pod template is
            # immutable, so every change here is a replacement, and auto-naming lets
            # the new Job be created before the old one is removed.
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                namespace=namespace,
                labels=k8s_global_labels,
            ),
            spec=kubernetes.batch.v1.JobSpecArgs(
                # Converging is idempotent, so a couple of retries costs nothing and
                # rides out a transient S3 or IRSA-credential hiccup.
                backoff_limit=2,
                # Keep a completed Job around for a day so its logs are readable
                # after a deploy, then let the TTL controller reap it.
                ttl_seconds_after_finished=86400,
                template=kubernetes.core.v1.PodTemplateSpecArgs(
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        labels={
                            **k8s_global_labels,
                            "app.kubernetes.io/name": "omnigraph-cluster-apply",
                        },
                        # Forces a new Job whenever the declared graph list OR the
                        # image (and therefore the baked schemas) changes. Without
                        # it, adding a repo to cluster.yaml would leave this Job's
                        # spec byte-identical and the graph would never be created.
                        annotations={"ol.mit.edu/config-hash": cluster_apply_hash},
                    ),
                    spec=kubernetes.core.v1.PodSpecArgs(
                        restart_policy="Never",
                        # Same IRSA identity as the server: this writes the graphs'
                        # Lance stores directly in S3, not through the server.
                        service_account_name=OMNIGRAPH_SERVICE_ACCOUNT_NAME,
                        containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name="cluster-apply",
                                image=omnigraph_server_image,
                                # Override the image's server entrypoint script —
                                # this runs the `omnigraph` CLI baked alongside it.
                                command=["omnigraph"],
                                args=[
                                    "cluster",
                                    "apply",
                                    "--config",
                                    CLUSTER_CONFIG_DIR,
                                    "--as",
                                    CLUSTER_APPLY_ACTOR,
                                ],
                                env=[
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="AWS_REGION", value=aws_config.region
                                    ),
                                ],
                                resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                    requests={"cpu": "100m", "memory": "256Mi"},
                                    limits={"cpu": "1", "memory": "1Gi"},
                                ),
                                volume_mounts=[
                                    # sub_path for the same reason the Deployment
                                    # uses it: overlay only cluster.yaml and leave
                                    # the image's baked-in schema files visible
                                    # alongside it. `cluster apply` reads both.
                                    kubernetes.core.v1.VolumeMountArgs(
                                        name="cluster-config",
                                        mount_path=f"{CLUSTER_CONFIG_DIR}/cluster.yaml",
                                        sub_path="cluster.yaml",
                                        read_only=True,
                                    ),
                                ],
                            )
                        ],
                        volumes=[
                            kubernetes.core.v1.VolumeArgs(
                                name="cluster-config",
                                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                                    name=CLUSTER_CONFIGMAP_NAME,
                                ),
                            ),
                        ],
                    ),
                ),
            ),
            opts=ResourceOptions(
                depends_on=[
                    cluster_configmap,
                    *auth_binding.irsa_service_accounts,
                ]
            ),
        )
    )

    # Not while a migration is armed, for the apply Job's reason: the new
    # image cannot read the old root, so the plan could only fail the update.
    plan_gate_job = (
        create_plan_gate(
            stack_info=stack_info,
            namespace=namespace,
            k8s_global_labels=k8s_global_labels,
            image=omnigraph_server_image,
            aws_region=aws_config.region,
            service_account_name=OMNIGRAPH_SERVICE_ACCOUNT_NAME,
            cluster_configmap_name=CLUSTER_CONFIGMAP_NAME,
            cluster_config_dir=CLUSTER_CONFIG_DIR,
            actor_tokens_secret_name=actor_tokens_secret_name,
            actor_tokens_file=f"{ACTOR_TOKENS_MOUNT_PATH}/{ACTOR_TOKENS_FILENAME}",
            apply_actor=CLUSTER_APPLY_ACTOR,
            graph_removal_allowlist=removable_graphs,
            branch_drop_allowlist=branch_drop_graphs,
            view_drop_actor=WITAN_CI_ACTOR_ID,
            server_url=omnigraph_server_addr(namespace),
            config_hash=cluster_apply_hash,
            depends_on=[
                cluster_configmap,
                actor_tokens_secret,
                *auth_binding.irsa_service_accounts,
            ],
        )
        if persisted_lock and not migration_armed
        else None
    )
    pre_deploy_jobs = [
        job for job in (cluster_apply_job, plan_gate_job) if job is not None
    ]

    omnigraph_pod_labels = {
        **k8s_global_labels,
        "app.kubernetes.io/name": OMNIGRAPH_SERVER_SERVICE_NAME,
    }
    omnigraph_pod_selector = {"app.kubernetes.io/name": OMNIGRAPH_SERVER_SERVICE_NAME}
    lock_handoff = (
        create_lock_handoff(
            stack_info=stack_info,
            namespace=namespace,
            k8s_global_labels=k8s_global_labels,
            service_account_name=OMNIGRAPH_SERVICE_ACCOUNT_NAME,
            pod_selector=omnigraph_pod_selector,
            apply_actor=CLUSTER_APPLY_ACTOR,
            graph_removal_allowlist=removable_graphs,
            branch_drop_allowlist=branch_drop_graphs,
            view_drop_actor=WITAN_CI_ACTOR_ID,
            termination_grace_seconds=SERVER_TERMINATION_GRACE_SECONDS,
            peer_wait_seconds=SERVER_PEER_WAIT_SECONDS,
        )
        if persisted_lock
        else None
    )
    # Only the lock-handoff entrypoint waits for other server pods to exit, and
    # it does so before it converges, so the probe has to outlast the wait too.
    # A boot that hangs is then killed that much later.
    peer_wait_seconds = SERVER_PEER_WAIT_SECONDS if persisted_lock else 0
    startup_failure_threshold = startup_probe_failure_threshold(
        boot_budget_seconds, peer_wait_seconds
    )
    # The old pod's termination grace (Recreate) plus the new pod's probe
    # budget. Without a raised boot budget that is at most 125 + 140 + 135 =
    # 400s, inside Kubernetes' default 600s progress deadline and Pulumi's
    # default 10 minute wait, so the spec stays unchanged.
    boot_rollout_seconds = (
        SERVER_TERMINATION_GRACE_SECONDS
        + peer_wait_seconds
        + boot_budget_seconds
        + BOOT_ROLLOUT_SLACK_SECONDS
        if boot_budget_seconds is not None
        else None
    )
    omnigraph_deployment = kubernetes.apps.v1.Deployment(
        f"omnigraph-omnigraph-server-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=OMNIGRAPH_SERVER_SERVICE_NAME,
            namespace=namespace,
            labels=omnigraph_pod_labels,
            # The armed marker is set in the update that takes `replicas` to
            # 0 below, so a maintenance window that had already scaled the
            # server down does not scale it back up. See
            # MIGRATION_ARMED_ANNOTATION.
            #
            # patchForce, where a maintenance window exists: the window writes
            # `spec.replicas` through the scale subresource, which makes its
            # client a second field manager of that field. Server-side apply
            # then refuses a Pulumi update that changes the count, and the
            # update that does is the one arming a migration. Forcing means a
            # `pulumi up` during a window scales the server back to 1; the new
            # pod finds the unlock Lease held and exits until the window ends,
            # and the window does not restore a count that is no longer 0.
            #
            # `None`, not `{}`, when there is neither: an empty map is still a
            # new input and would show as an update on every format-9 stack.
            annotations={
                **({MIGRATION_ARMED_ANNOTATION: "true"} if migration_armed else {}),
                **({"pulumi.com/patchForce": "true"} if persisted_lock else {}),
                # Pulumi waits 10 minutes for a Deployment by default, which a
                # raised boot budget can outlast.
                **(
                    {"pulumi.com/timeoutSeconds": str(boot_rollout_seconds)}
                    if boot_rollout_seconds is not None
                    else {}
                ),
            }
            or None,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            # Single writer, deliberately. omnigraph's own deployment contract
            # documents multi-replica serving off shared storage as "unvalidated"
            # and lists it under Don't; concurrent writers rely on a single
            # server's in-process CAS, not cross-process coordination. Do NOT add
            # an HPA or bump replicas without validating multi-writer safety.
            # From 0.12 this is enforced rather than only unsupported: a
            # second server is refused at startup by the first one's lock.
            #
            # ZERO WHILE A MIGRATION IS ARMED, which is what makes an armed
            # window survive a plain `pulumi up`. Arming means the rebuild has
            # not finished, so the served root is still the old format while
            # this image can only read the new one — a running pod is a
            # crashloop at best and a second writer against a root being
            # rebuilt at worst. Declaring 1 unconditionally (with no
            # ignore_changes) is why both the CI and QA cutovers needed
            # `pulumi up --target` and a manual `kubectl scale`: an untargeted
            # apply scaled the tier back up mid-migration. Clearing
            # migrate_from_image at cutover scales it back to 1.
            replicas=0 if migration_armed else 1,
            # Unset by default (Kubernetes' 600s). A raised boot budget would
            # otherwise mark the rollout ProgressDeadlineExceeded mid-boot.
            progress_deadline_seconds=boot_rollout_seconds,
            # Recreate, NOT the default RollingUpdate: storage is
            # strict-single-version ("a binary reads exactly one storage-format
            # version"; a mixed fleet writing one graph is unsupported), so a
            # rollout must never run the old and new image against the same S3
            # store at once. Recreate tears down the old pod before starting the
            # new one, eliminating that overlap window. (A rollout that actually
            # bumps the storage format still needs the offline export/rebuild
            # runbook — Recreate only covers same-format restarts.)
            strategy=kubernetes.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=omnigraph_pod_selector
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=omnigraph_pod_labels,
                    # The same hash the converge Job carries, so the server is
                    # restarted by any change the Job acted on — not just the
                    # ones that happen to change the image.
                    #
                    # omnigraph serves the revision it read at boot, and the
                    # cluster.yaml mount is a sub_path (which never receives
                    # ConfigMap updates), so without this a deploy that only
                    # edits cluster.yaml — adding a managed repo, say — would
                    # converge the new graph into S3 and then keep serving a
                    # config that has never heard of it. Deploy-time
                    # consistency is worth the restart: this Deployment is
                    # single-replica `Recreate`, so a config change is a brief
                    # data-tier outage by construction.
                    annotations={"ol.mit.edu/config-hash": cluster_apply_hash},
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    service_account_name=OMNIGRAPH_SERVICE_ACCOUNT_NAME,
                    # An explicit value, not the Kubernetes 30s default this
                    # Deployment left implicit until now.
                    # tk-halve-the-omnigraph-server-restart-outage-it-bur-13b26a
                    # was filed 2026-08-03 against a measured ~52-61s restart
                    # outage, ~30s of which was believed to be pure SIGTERM
                    # dead time — no graceful-shutdown log line, the
                    # signature of a container SIGKILLed at the grace-period
                    # deadline having done nothing in between. Re-measured
                    # live against CI on 2026-08-24 before touching this: the
                    # image now logs `shutdown signal received` on SIGTERM
                    # and the pod is fully deleted within the same second —
                    # `kubectl get events`, `Killing` and the replacement
                    # pod's `Scheduled` both timestamped 17:38:32. Total
                    # outage that run was ~26s, essentially all boot (the
                    # startupProbe's own tuned budget below), not shutdown.
                    # Whatever upstream change did this — plausibly riding
                    # the `edge` tag, per this stack's existing pin — the 30s
                    # of dead time this task describes no longer reproduces
                    # in the typical case.
                    #
                    # The server drains for SERVER_SHUTDOWN_GRACE_SECONDS,
                    # witan's 120s request budget
                    # (WITAN_REMOTE_CALL_BUDGET_SECONDS). Every write the
                    # per-actor cap admits is one its caller waits up to that
                    # long for, and writes to one graph commit one at a time,
                    # so a restart during a burst has to let the queue finish.
                    # Cutting it off sooner turns writes the server already
                    # admitted into the indeterminate outcome
                    # tk-a-502-from-the-deployed-witan-does-not-mean-the--f76dcb
                    # describes. Waiting longer gains nothing, because the
                    # caller has given up by then. This was 30 while ToolHive
                    # cut tool calls at 30s and the cap was 4 (4 concurrent
                    # writes took 15.54s on 2026-08-12). QA measured 1.3-2.3s
                    # between commits at 16 writers on 2026-10-21, so a queue
                    # at Production's cap of 16 can outlast 30s.
                    #
                    # omnigraph holds in-flight requests after SIGTERM for
                    # OMNIGRAPH_SHUTDOWN_GRACE_SECONDS and exits 2 at that
                    # deadline; upstream says the orchestrator's grace must be
                    # longer. The pod gets 5s more so the process exits on its
                    # own deadline rather than being SIGKILLed at it. An idle
                    # server still exits within milliseconds (measured locally
                    # on 0.11.0), so this costs nothing on a routine restart.
                    # A restart during a burst holds the Recreate outage open
                    # until the queue drains. The maintenance window's wait
                    # for the server to stop is derived from this value.
                    #
                    # No preStop sleep: one replica under `Recreate` has no
                    # other endpoint to drain traffic to, so a sleep would
                    # only lengthen the outage and spend from this same
                    # budget.
                    termination_grace_period_seconds=SERVER_TERMINATION_GRACE_SECONDS,
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="omnigraph-server",
                            image=omnigraph_server_image,
                            args=[
                                "--cluster",
                                CLUSTER_CONFIG_DIR,
                                "--bind",
                                f"0.0.0.0:{OMNIGRAPH_SERVER_PORT}",
                            ],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="AWS_REGION", value=aws_config.region
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OMNIGRAPH_SERVER_BEARER_TOKENS_FILE",
                                    value=(
                                        f"{ACTOR_TOKENS_MOUNT_PATH}/"
                                        f"{ACTOR_TOKENS_FILENAME}"
                                    ),
                                ),
                                # Per-actor admission caps, set deliberately
                                # rather than inherited — the upstream byte
                                # default (4 GiB) is at or above this pod's
                                # memory limit and therefore unreachable. See
                                # the constants for the sizing, and the stack's
                                # `omnigraph:per_actor_*` config to retune an
                                # environment without a code change.
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OMNIGRAPH_PER_ACTOR_INFLIGHT_MAX",
                                    value=str(per_actor_inflight_max),
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OMNIGRAPH_PER_ACTOR_BYTES_MAX",
                                    value=str(per_actor_bytes_max),
                                ),
                                # See termination_grace_period_seconds above.
                                # An env var, not `--shutdown-grace-seconds`:
                                # the released 0.10.0 server exits 2 on that
                                # flag ("unexpected argument"), but boots and
                                # serves /healthz with this variable set, so
                                # this can land before the 0.11 image.
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OMNIGRAPH_SHUTDOWN_GRACE_SECONDS",
                                    value=str(SERVER_SHUTDOWN_GRACE_SECONDS),
                                ),
                                # What the 0.13 entrypoint reads to take over
                                # the previous pod's lock. See lock_handoff.py.
                                *(lock_handoff.env if lock_handoff else []),
                            ],
                            ports=[
                                kubernetes.core.v1.ContainerPortArgs(
                                    container_port=OMNIGRAPH_SERVER_PORT
                                )
                            ],
                            # omnigraph documents `/healthz` (flat, never
                            # auth-gated) as the health-check endpoint; use it
                            # over a bare TCP check so the probe reflects the
                            # server actually being up, not just the port being
                            # bound.
                            #
                            # A startupProbe gates the other two: while it is
                            # running the kubelet suppresses liveness and
                            # readiness entirely, and once it passes it never
                            # runs again. That is the right shape here because
                            # boot is slow, variable, and GROWS.
                            #
                            # The entrypoint converges the cluster catalog
                            # *before* the server binds :8080, re-observing
                            # every declared graph over S3. Measured 2026-08-05
                            # with 17 graphs: container start to `serving
                            # omnigraph bind=` was 17.2s (CI), 19.8s (QA),
                            # 17.2s (Production); container start to pod Ready
                            # was 26s. Note the gap — the "serving" log line is
                            # NOT when /healthz answers, so timing to that line
                            # understates the target by several seconds.
                            #
                            # ~95% of that is the converge, which costs roughly
                            # 1.2s per declared graph. Every repo added to
                            # `managed_repos` makes boot slower, so any fixed
                            # initialDelaySeconds is a guess with a shelf life:
                            # too small and it fires against a closed port (the
                            # connection-refused Unhealthy events seen on
                            # healthy boots), too large and a genuinely wedged
                            # server goes unnoticed for that long.
                            #
                            # The startupProbe replaces the guess with a
                            # budget. The first probe fires at
                            # initialDelaySeconds and every periodSeconds
                            # after, so the Nth failure lands at
                            # initial_delay + (N-1) x period — the container is
                            # killed on the 24th, at 20 + 23x5 = 135s. (Not
                            # 24x5=120, which ignores the initial delay, and
                            # not 20+24x5=140, which counts an interval that
                            # never elapses.)
                            #
                            # 135s is ~5.2x the measured 25-26s. Boot is
                            # roughly 6s of fixed cost plus ~1.18s per declared
                            # graph, so the budget absorbs about 110 graphs
                            # before it needs revisiting — and a boot that
                            # blows it is killed, which is correct: that is a
                            # stuck start, not a slow one.
                            #
                            # With the lock handoff (format 14 on), the
                            # threshold also covers SERVER_PEER_WAIT_SECONDS
                            # in front of that boot (52 failures, 275s), so a
                            # hung boot is killed 140s later than this.
                            #
                            # Liveness and readiness then carry NO initial
                            # delay, deliberately: they cannot run until
                            # startup has already succeeded, so a delay would
                            # only postpone detecting a server that broke
                            # *after* boot. This also drops the wedged-server
                            # kill from ~100s to ~60s.
                            startup_probe=kubernetes.core.v1.ProbeArgs(
                                http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                    path="/healthz",
                                    port=OMNIGRAPH_SERVER_PORT,
                                ),
                                # Sized to the top of the observed bind
                                # range. Binds measured 2026-08-05 were 17.2s
                                # (CI), 19.8s (QA), 17.2s (Production), then
                                # 19.3s and 20.5s on later CI boots.
                                #
                                # At 10s the first three probes could only
                                # ever fail — three per boot, harmless but
                                # indistinguishable in `kubectl get events`
                                # from a sick server, which is the noise this
                                # change exists to remove.
                                #
                                # 20s sits just above four of those five
                                # binds, so the usual outcome is zero
                                # failures; a boot at the slow end of the
                                # range (the 20.5s one) fires exactly one
                                # before the 25s probe succeeds. Either way
                                # Ready is unchanged, because 25s was already
                                # the probe that passed. Going later would
                                # trade that away, delaying Ready on every
                                # fast boot to buy the one failure back.
                                initial_delay_seconds=(
                                    STARTUP_PROBE_INITIAL_DELAY_SECONDS
                                ),
                                period_seconds=STARTUP_PROBE_PERIOD_SECONDS,
                                failure_threshold=startup_failure_threshold,
                            ),
                            # Readiness is on /readyz and liveness on /healthz,
                            # the split upstream's deployment guide
                            # (docs/user/deployment.md) prescribes for 0.11.
                            # The 503 /readyz returns while draining is a
                            # narrow, best-effort signal here: at SIGTERM the
                            # server sets `draining` and then releases axum's
                            # graceful shutdown in the same task, so only a
                            # probe accepted in that gap sees it. Once the
                            # listener closes, new probe connections are
                            # refused on either path. The drain itself is the
                            # closed listener plus the shutdown grace above.
                            readiness_probe=kubernetes.core.v1.ProbeArgs(
                                http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                    path="/readyz",
                                    port=OMNIGRAPH_SERVER_PORT,
                                ),
                                # Explicit 0, not omitted. A merge that only
                                # sets the fields it names leaves a previously
                                # set initialDelaySeconds in place — verified
                                # against the live API with a server-side
                                # dry-run, where dropping the key kept the old
                                # 20s. Stating it removes the question.
                                initial_delay_seconds=0,
                                period_seconds=5,
                            ),
                            liveness_probe=kubernetes.core.v1.ProbeArgs(
                                http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                    path="/healthz",
                                    port=OMNIGRAPH_SERVER_PORT,
                                ),
                                # Explicit 0, same reason as readiness. With
                                # the default failureThreshold=3, a server that
                                # wedges after boot is killed in ~60s.
                                initial_delay_seconds=0,
                                period_seconds=20,
                            ),
                            # The memory limit is what the byte cap is sized
                            # against (DEFAULT_PER_ACTOR_BYTES_MAX, and any
                            # per-stack override of it) — change one and
                            # revisit the other.
                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                requests={
                                    "cpu": "250m",
                                    "memory": server_memory_request,
                                },
                                limits={"cpu": "1", "memory": server_memory_limit},
                            ),
                            volume_mounts=[
                                # sub_path overlays only cluster.yaml, leaving
                                # the image's baked-in schema.pg (same dir)
                                # visible — see the comment above the
                                # ConfigMap definition.
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="cluster-config",
                                    mount_path=f"{CLUSTER_CONFIG_DIR}/cluster.yaml",
                                    sub_path="cluster.yaml",
                                    read_only=True,
                                ),
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="actor-tokens",
                                    mount_path=ACTOR_TOKENS_MOUNT_PATH,
                                    read_only=True,
                                ),
                            ],
                        )
                    ],
                    volumes=[
                        kubernetes.core.v1.VolumeArgs(
                            name="cluster-config",
                            config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                                name=CLUSTER_CONFIGMAP_NAME,
                            ),
                        ),
                        kubernetes.core.v1.VolumeArgs(
                            name="actor-tokens",
                            secret=kubernetes.core.v1.SecretVolumeSourceArgs(
                                secret_name=actor_tokens_secret_name,
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=ResourceOptions(
            depends_on=[
                cluster_configmap,
                actor_tokens_secret,
                # Converge the graphs' schemas before the server restarts into
                # them — omnigraph only serves the applied revision after a
                # restart, so this ordering is what makes the new schema live.
                # On a format whose writers keep the lock this is the plan
                # gate, and the entrypoint applies. Absent while a migration
                # is armed (see cluster_apply_job).
                *pre_deploy_jobs,
                # Without the Lease and the Role the entrypoint's first API
                # call fails and the pod exits before serving.
                *(
                    [lock_handoff.lease, lock_handoff.role_binding]
                    if lock_handoff
                    else []
                ),
                # The pod's service_account_name is the IRSA SA this stack
                # creates via auth_binding (create_irsa_service_account=True);
                # wait for it so the initial apply doesn't transiently fail
                # with `serviceaccount "omnigraph-server" not found`.
                *auth_binding.irsa_service_accounts,
            ]
        ),
    )

    omnigraph_service = kubernetes.core.v1.Service(
        f"omnigraph-omnigraph-server-service-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=OMNIGRAPH_SERVER_SERVICE_NAME,
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec=kubernetes.core.v1.ServiceSpecArgs(
            selector={"app.kubernetes.io/name": OMNIGRAPH_SERVER_SERVICE_NAME},
            ports=[
                kubernetes.core.v1.ServicePortArgs(
                    name="http",
                    port=OMNIGRAPH_SERVER_PORT,
                    target_port=OMNIGRAPH_SERVER_PORT,
                    protocol="TCP",
                )
            ],
            type="ClusterIP",
        ),
        opts=ResourceOptions(depends_on=[omnigraph_deployment]),
    )

    # Scheduled compaction and version GC against the S3 store directly. Swept
    # per graph over exactly the ids cluster.yaml declares — the same
    # `cluster_graphs` dict rendered into the ConfigMap above, so a newly
    # managed repo joins the sweep in the deploy that creates its graph.
    #
    # Ordered behind the converge Job because a graph that has not been applied
    # yet is a hard error for `optimize --graph <id>` ("graph `X` is not applied
    # in cluster ..."), which would fail the first sweep of every new graph.
    if persisted_lock:
        # Both sweeps are direct writers, so beside a serving 0.12+ server
        # every run is refused with `state_lock_held`. One CronJob stops the
        # server for a nightly window instead, under its own ServiceAccount.
        omnigraph_maintenance = OmnigraphMaintenance(
            cron_jobs=[
                create_maintenance_window(
                    stack_info=stack_info,
                    namespace=namespace,
                    k8s_global_labels=k8s_global_labels,
                    image=omnigraph_server_image,
                    aws_region=aws_config.region,
                    cluster_configmap_name=CLUSTER_CONFIGMAP_NAME,
                    cluster_config_dir=CLUSTER_CONFIG_DIR,
                    server_deployment_name=OMNIGRAPH_SERVER_SERVICE_NAME,
                    server_termination_grace_seconds=SERVER_TERMINATION_GRACE_SECONDS,
                    schedule=maintenance_schedule,
                    cleanup_older_than=cleanup_older_than,
                    cleanup_iso_weekdays=cleanup_iso_weekdays,
                    maintenance_actor=CLUSTER_APPLY_ACTOR,
                    cleanup_keep=cleanup_keep,
                    # Behind the Deployment: the window needs the Lease the
                    # Deployment already waits for, and a graph the first boot
                    # has not applied yet fails its `optimize`.
                    depends_on=[
                        omnigraph_deployment,
                        *auth_binding.irsa_service_accounts,
                    ],
                    suspend=suspend_maintenance,
                ).cron_job
            ]
        )
    elif cleanup_keep is not None:
        msg = (
            "omnigraph:cleanup_keep is read only by the format-14 maintenance "
            "window; this stack's format runs the pre-0.12 sweeps"
        )
        raise ValueError(msg)
    else:
        omnigraph_maintenance = create_maintenance(
            stack_info=stack_info,
            namespace=namespace,
            k8s_global_labels=k8s_global_labels,
            image=omnigraph_server_image,
            service_account_name=OMNIGRAPH_SERVICE_ACCOUNT_NAME,
            aws_region=aws_config.region,
            storage_uri=storage_uri,
            graph_ids=list(cluster_graphs),
            optimize_schedule=optimize_schedule,
            cleanup_schedule=cleanup_schedule,
            cleanup_older_than=cleanup_older_than,
            depends_on=[
                *pre_deploy_jobs,
                *auth_binding.irsa_service_accounts,
            ],
            suspend=suspend_maintenance,
        )

    return OmnigraphDataTier(
        bucket=omnigraph_bucket,
        image_repository=image_repository,
        service=omnigraph_service,
        deployment=omnigraph_deployment,
        cluster_apply_job=cluster_apply_job,
        plan_gate_job=plan_gate_job,
        maintenance=omnigraph_maintenance,
        storage_uri=storage_uri,
        server_image=omnigraph_server_image,
        written_internal_schema=written_internal_schema,
    )
