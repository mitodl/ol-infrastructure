"""Deploy omnigraph-server: the S3-backed graph service that backs witan.

``omnigraph-server`` (an external Rust binary,
https://github.com/ModernRelay/omnigraph — not vendored in either repo) is a
stateless service whose entire state lives in S3. This stack owns the
``omnigraph`` namespace and deploys a single ``Deployment`` + ClusterIP
``Service`` (``data_tier.py``), an ``OLBucket`` reached via IRSA, and the
generated ``cluster.yaml`` ConfigMap that keeps the bucket name/region and
graph list in lockstep with the Pulumi-managed bucket.

This is deliberately a standalone service, not part of the witan MCP stack:
witan (``applications/witan``) is one consumer of it, reaching this
Deployment over the cluster network via a ``StackReference`` to this stack's
``omnigraph_server_addr`` output. ToolHive is not involved here at all — it
only runs the witan MCP tier, which is an implementation detail of that stack,
not this one.

Access to the graph is gated by omnigraph-server's own bearer-token auth
(``OMNIGRAPH_SERVER_BEARER_TOKENS_FILE``), whose ``{actor_id: token}`` map is
the same artifact witan resolves per-user tokens from — synced here from Vault
into the ``actor-tokens`` Secret (agent-kit ADR-0004 D3). See
``docs/adr/0009-deploy-witan-as-shared-multi-tenant-mcp-service.md``.

Keycloak realm membership is turned into per-user entries in that map by the
CronJob in ``token_sync.py``, in environments that set
``omnigraph:keycloak_url``. Enabling it moves ownership of the actor-tokens
Vault path from this program to that job — see the writer split below.

Store upkeep — nightly fragment compaction and weekly version GC — runs as two
further CronJobs (``maintenance.py``), against the S3 store directly rather
than through the server. See ``docs/omnigraph-store-maintenance-runbook.md``.

The *other* kind of upkeep — data and schema migrations, which do go through the
server — runs in the witan stack as ``svc-witan-admin``, the break-glass
principal whose token this stack provisions alongside ``svc-witan-ci``. See
``docs/witan-admin-break-glass-runbook.md``.

Follow-up work this stack does NOT cover (tracked separately):
    - **Container image.** The ``omnigraph``/``pulumi-omnigraph`` Concourse
      pipeline builds the image once, owns the ECR repository itself
      (idempotent create-if-missing), and promotes the same image unchanged
      through CI -> QA -> Production — see ``data_tier.py``'s module
      docstring. ``schema.pg`` (agent-kit repo,
      ``mcp/servers/witan/schema/schema.pg``) must be baked into the image at
      build time — this Pulumi program has no access to agent-kit's tree.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

import pulumi_vault as vault
from pulumi import Config, Output, ResourceOptions, export

from bridge.lib.versions import AWS_CLI_VERSION
from bridge.secrets import sops as _bridge_sops
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.applications.omnigraph.cluster_config import (
    COUNCIL_GRAPH_ID,
)
from ol_infrastructure.applications.omnigraph.council_probe import (
    DEFAULT_PROBE_SCHEDULE,
    MAINTENANCE_WINDOW_PROBE_SCHEDULE,
    create_council_probe,
)
from ol_infrastructure.applications.omnigraph.data_tier import (
    CLUSTER_CONFIGMAP_NAME,
    DEFAULT_PER_ACTOR_BYTES_MAX,
    DEFAULT_PER_ACTOR_INFLIGHT_MAX,
    DEFAULT_SERVER_MEMORY_LIMIT,
    DEFAULT_SERVER_MEMORY_REQUEST,
    OMNIGRAPH_SERVER_SERVICE_NAME,
    WITAN_CI_ACTOR_ID,
    create_data_tier,
    omnigraph_server_addr,
)
from ol_infrastructure.applications.omnigraph.lock_handoff import (
    uses_persisted_lock,
)
from ol_infrastructure.applications.omnigraph.maintenance import (
    DEFAULT_CLEANUP_ISO_WEEKDAYS,
    DEFAULT_CLEANUP_OLDER_THAN,
    DEFAULT_CLEANUP_SCHEDULE,
    DEFAULT_MAINTENANCE_SCHEDULE,
    DEFAULT_OPTIMIZE_SCHEDULE,
    MAINTENANCE_SERVICE_ACCOUNT_NAME,
)
from ol_infrastructure.applications.omnigraph.storage import (
    validate_internal_schema_version,
    validate_migration_target_prefix,
    validate_storage_prefix,
    validate_storage_prefix_progression,
)
from ol_infrastructure.applications.omnigraph.storage_migration import (
    DEFAULT_MIGRATION_MEMORY_LIMIT,
    DEFAULT_MIGRATION_MEMORY_REQUEST,
    create_storage_migration,
)
from ol_infrastructure.applications.omnigraph.token_sync import (
    ACTOR_TOKENS_VAULT_PATH,
    DEFAULT_SYNC_SCHEDULE,
    SERVICE_TOKENS_VAULT_PATH,
    create_token_sync,
)
from ol_infrastructure.applications.omnigraph.version_census import (
    DEFAULT_CENSUS_SCHEDULE,
    create_version_census,
)
from ol_infrastructure.applications.witan.ci_indexer import (
    CRONJOB_NAME as CI_INDEXER_CRONJOB_NAME,
)
from ol_infrastructure.applications.witan.deployment import WITAN_SERVICE_NAME
from ol_infrastructure.applications.witan.view_reaper import (
    CRONJOB_NAME as VIEW_REAPER_CRONJOB_NAME,
)
from ol_infrastructure.components.applications.eks import (
    OLEKSAuthBinding,
    OLEKSAuthBindingConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SSecret,
    OLVaultK8SStaticSecretConfig,
    OLVaultRestartTarget,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    cached_image_uri,
    check_cluster_namespace,
    setup_k8s_provider,
)
from ol_infrastructure.lib.ol_types import (
    AWSBase,
    BusinessUnit,
    K8sGlobalLabels,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    optional_stack_output_value,
    parse_stack,
)
from ol_infrastructure.lib.vault import setup_vault_provider

# Resolve the bridge secrets directory once at module level using the sops
# module's own __file__ — the same base path read_yaml_secrets uses internally.
_BRIDGE_SECRETS_DIR = Path(_bridge_sops.__file__).parent

setup_vault_provider()

stack_info = parse_stack()
omnigraph_config = Config("omnigraph")

# Repos that get a per-repo `code-<repo>` graph on this cluster. Canonical repo
# URIs — the exact strings witan-code detects from a checkout's git remote and
# runs through witan_core.graph_ids.code_graph_id to pick its `--graph`;
# cluster_config imports the same function to declare the same id here.
#
# Provisioning a new repo is deliberately explicit: add it here, `pulumi up`,
# then `omnigraph cluster apply` + restart the server (see data_tier's
# build_cluster_graphs). A repo that is not listed fails to resolve rather than
# silently minting a graph nobody provisioned or backs up.
MANAGED_REPOS: list[str] = omnigraph_config.get_object("managed_repos") or []

# Storage-root override for a storage-format migration. Unset (the steady
# state) puts the cluster's graphs at the bucket root. Set it and they live at
# `s3://ol-data-witan-<env>/<prefix>` instead — which is how
# docs/omnigraph-storage-format-upgrade-runbook.md repoints the cluster at
# graphs rebuilt under a new root while the old root stays intact as the
# rollback.
#
# A prefix inside the managed bucket, NOT a full URI: the bucket, its IAM
# policy and the IRSA grant are all keyed to the derived name, so a free-form
# URI could aim the cluster at storage nothing has granted access to. It is
# also what keeps backups and versioning covering the new root for free.
#
# Validated here rather than at the point of use because the failure this
# guards against is silent: `omnigraph cluster validate` accepts any storage
# string, including an empty one, so a malformed root is not caught downstream
# — it just builds the graphs somewhere nobody looks. See the runbook's
# "cluster validate does not catch an empty storage:" note.
STORAGE_PREFIX: str = validate_storage_prefix(omnigraph_config.get("storage_prefix"))

# Cross-checked against STORAGE_PREFIX below — see
# validate_internal_schema_version's docstring for exactly what this does and
# does not catch. Required once storage_prefix follows the fmt<N> convention
# a migrated environment's served prefix uses; every environment does today
# (fmt6, see the runbook), so this fails preview immediately if unset rather
# than only on the NEXT migration that forgets to set it.
INTERNAL_SCHEMA_VERSION: int | None = omnigraph_config.get_int(
    "internal_schema_version"
)
validate_internal_schema_version(STORAGE_PREFIX, INTERNAL_SCHEMA_VERSION)

# Graph ids the server may DELETE. From omnigraph 0.13, applying a cluster.yaml
# that no longer declares a graph deletes its storage and history, so a repo
# dropped from `managed_repos` by accident would lose its code graph on the
# next restart. The entrypoint refuses that apply unless the graph is listed
# here. Set it in the same change that removes the graph and clear it
# afterwards: data_tier refuses an entry for a graph that is still declared.
GRAPH_REMOVAL_ALLOWLIST: list[str] = omnigraph_config.get_object(
    "graph_removal_allowlist", []
)

# Graphs left out of cluster.yaml that it would otherwise declare, to rebuild
# one whose schema change omnigraph cannot migrate in place. Listed together
# with GRAPH_REMOVAL_ALLOWLIST, the deploy deletes the graph; clearing both
# re-adds it, empty, from the image's schema. See build_cluster_graphs.
WITHHELD_GRAPHS: list[str] = omnigraph_config.get_object("withheld_graphs", [])

# Seconds the server's boot may take before the startupProbe kills it, when
# the default 135s is too short. Set it with a withheld graph whose delete runs
# in the boot apply at about 1,000 objects a minute, and clear it with the
# withheld graph. Unset leaves the Deployment spec as it is.
BOOT_BUDGET_SECONDS: int | None = omnigraph_config.get_int("boot_budget_seconds")

# The server container's memory request and limit. See
# DEFAULT_SERVER_MEMORY_LIMIT in data_tier.py for why Production differs.
SERVER_MEMORY_REQUEST: str = (
    omnigraph_config.get("server_memory_request") or DEFAULT_SERVER_MEMORY_REQUEST
)
SERVER_MEMORY_LIMIT: str = (
    omnigraph_config.get("server_memory_limit") or DEFAULT_SERVER_MEMORY_LIMIT
)
# The storage-migration Job's migrate container. See
# DEFAULT_MIGRATION_MEMORY_LIMIT in storage_migration.py.
MIGRATION_MEMORY_REQUEST: str = (
    omnigraph_config.get("migration_memory_request") or DEFAULT_MIGRATION_MEMORY_REQUEST
)
MIGRATION_MEMORY_LIMIT: str = (
    omnigraph_config.get("migration_memory_limit") or DEFAULT_MIGRATION_MEMORY_LIMIT
)

# The image to migrate FROM — the one currently deployed, whose binary can
# still read the old root. Set only while a storage-format migration is being
# run; unset (the steady state) means no migration Job exists at all. See the
# `if MIGRATE_FROM_IMAGE:` block below and storage_migration.py.
MIGRATE_FROM_IMAGE: str = (omnigraph_config.get("migrate_from_image") or "").strip()

# Where the migration REBUILDS INTO. Deliberately NOT `storage_prefix`, which
# is what the live cluster SERVES: setting that is the cutover, and it takes
# effect the moment it is set — `pulumi preview` shows storage_uri moving, the
# Deployment's config hash rolling and both maintenance CronJobs following. So
# arming the migration on `storage_prefix` would repoint the running server at
# an empty root before the rebuild had written a single row.
#
# Two knobs, in sequence: `migrate_to_prefix` while rebuilding, then
# `storage_prefix` once the Job's verdict says the rebuild is good.
MIGRATE_TO_PREFIX: str = validate_migration_target_prefix(
    omnigraph_config.get("migrate_to_prefix")
)

# ── The two migration knobs must agree with each other and with storage_prefix.
# Every check here is pure config, so it runs BEFORE anything is constructed:
# a half-cleared config would otherwise reach `create_data_tier` first and fail
# on the image storage-format check instead, whose remedy ("arm the migration")
# is the wrong advice for a config that already has a target set.
#
# The knobs arm DIFFERENT things — `migrate_from_image` arms the Job, the
# suspensions and the scale-down; `migrate_to_prefix` is what the deploying
# image's storage format is checked against — so a half-cleared config is not a
# tidiness problem, it is a hole. Leaving `migrate_to_prefix` behind while
# clearing `migrate_from_image` brings the tier back UP and simultaneously
# points the image check at the rebuild target instead of the served root,
# which is how a format-9 image passes preview against an fmt6 cluster: exactly
# the 2026-09-16 incident. Clearing `migrate_from_image` alone is also the
# normal way to scale the tier back up, so this is a state a hurried cutover
# reaches easily. Refuse it here rather than discovering it as a crashloop.
if MIGRATE_TO_PREFIX and not MIGRATE_FROM_IMAGE:
    ORPHAN_TARGET_MSG = (
        f"omnigraph:migrate_to_prefix is set to {MIGRATE_TO_PREFIX!r} but "
        "omnigraph:migrate_from_image is not, so nothing is armed: there is no "
        "migration Job, the sweeps are running and the data tier is serving. "
        "The two are set together and cleared together. If the cutover is "
        "done, clear migrate_to_prefix as well; if it has not started, set "
        "migrate_from_image to the currently-deployed image ref."
    )
    raise ValueError(ORPHAN_TARGET_MSG)

if MIGRATE_FROM_IMAGE and not MIGRATE_TO_PREFIX:
    MIGRATION_MSG = (
        "omnigraph:migrate_from_image is set but "
        "omnigraph:migrate_to_prefix is not. The migration needs a target "
        "root to rebuild into (fmt<N>, N being the NEW internal-schema "
        "number) — without one the only root it could write is the one it "
        "is migrating away from."
    )
    raise ValueError(MIGRATION_MSG)

if MIGRATE_FROM_IMAGE and MIGRATE_TO_PREFIX == STORAGE_PREFIX:
    CUTOVER_MSG = (
        f"omnigraph:migrate_to_prefix and omnigraph:storage_prefix are "
        f"both {MIGRATE_TO_PREFIX!r}, so the cluster is already serving "
        "the root this migration would rebuild into — it would export "
        "from the root it is writing to. If the cutover is done, clear "
        "migrate_from_image/migrate_to_prefix; if it is not, clear "
        "storage_prefix."
    )
    raise ValueError(CUTOVER_MSG)

# ── The served root must not move back to an older format by accident.
# Compared against this stack's own last `storage_prefix` output rather than
# anything in the ref being deployed, because the failure is a stale ref: the
# pipeline deploys the newest ref that passed preview, which after a cutover
# can still carry the old prefix (QA, 2026-09-16). Read before any resource is
# declared so a refusal cannot land after the ConfigMap has already changed.
# See validate_storage_prefix_progression.
STORAGE_ROLLBACK_FROM: str = validate_storage_prefix(
    omnigraph_config.get("storage_rollback_from"), key="storage_rollback_from"
)
_this_stack = make_stack_reference(projects.OMNIGRAPH, stack_info.name)
DEPLOYED_STORAGE_PREFIX: str | None = optional_stack_output_value(
    _this_stack, "storage_prefix"
)
validate_storage_prefix_progression(
    DEPLOYED_STORAGE_PREFIX, STORAGE_PREFIX, STORAGE_ROLLBACK_FROM
)
# ── Nor may it be handed to an image that can't open what was written to it.
# An in-place upgrade (0.13 -> 0.14) raises the format a root holds without
# touching storage_prefix or internal_schema_version, so this stack tracks the
# highest format it has deployed onto each root itself. See
# next_written_internal_schema; it runs in create_data_tier once the image's
# label has been read, and create_data_tier exports the result
# (written_internal_schema) before it registers the server Deployment.
DEPLOYED_WRITTEN_INTERNAL_SCHEMA: dict[str, float] | None = optional_stack_output_value(
    _this_stack, "written_internal_schema"
)
STORAGE_RESTORED_TO_FORMAT: int | None = omnigraph_config.get_int(
    "storage_restored_to_format"
)
# ── Nor may the server move to an HTTP contract the running witan can't speak.
# The witan stack reads this stack's omnigraph_server_addr, so the reference
# runs both ways; each reads the other's last completed deploy. A reference to
# a stack that doesn't exist fails the program, so a new environment needs
# `pulumi stack init` for the witan stack before this stack's first deploy
# (see the runbook). See image_schema.check_http_api_contract.
DEPLOYED_WITAN_HTTP_API_CONTRACTS: list[str] | None = optional_stack_output_value(
    make_stack_reference(projects.WITAN, stack_info.name), "witan_http_api_contracts"
)

# Keycloak realm -> actor-token sync. Set `omnigraph:keycloak_url` for an
# environment to turn it on; leaving it unset keeps that environment on the
# SOPS-only behaviour, which is the right default until its `witan-token-sync`
# OIDC client exists (substructure/keycloak/ol_platform_engineering.py). The URL
# is the switch rather than a separate boolean because there is nothing this can
# do without it, and one setting cannot disagree with itself.
KEYCLOAK_URL = omnigraph_config.get("keycloak_url")
KEYCLOAK_REALM = omnigraph_config.get("keycloak_realm") or "ol-platform-engineering"
TOKEN_SYNC_SCHEDULE = (
    omnigraph_config.get("token_sync_schedule") or DEFAULT_SYNC_SCHEDULE
)
_TOKEN_SYNC_ENABLED = bool(KEYCLOAK_URL)

# Cedar authorization is unconditional: cluster.yaml always carries the
# `policies:` block. There is no per-environment gate because there is nothing
# to stage — every environment finished its actor-token rollout on 2026-08-05,
# and until a bundle is applied the graph is default-deny (only `read`
# permitted), so an ungated environment is not a safer one, just an unusable
# one.
#
# It does depend on token sync, and not advisorily: with a `policies:` block
# and no bearer tokens omnigraph-server refuses to boot outright. Asserted here
# rather than left to the data tier, because the failure it prevents is a
# crash-looping server whose message ("policy file is configured but no bearer
# tokens") points at the symptom, not at the environment that never enabled
# sync. The SOPS-only service tokens would technically satisfy the server, but
# they grant no human anything — the graph would be authenticated and unusable.
if not _TOKEN_SYNC_ENABLED:
    msg = (
        "omnigraph:keycloak_url is unset, but the Cedar policy bundle is "
        "always applied. Without per-user actor tokens every human user is "
        "authenticated and then denied, and the server refuses to boot if the "
        "token map is empty. Enable token sync for this environment first."
    )
    raise ValueError(msg)

# Scheduled store maintenance (maintenance.py). Overridable per environment
# because the two things that set the right cadence — write volume and how much
# version history is worth keeping — differ between a CI store that is mostly
# reindex churn and a Production one backing real team memory. The defaults are
# sized for Production and are deliberately conservative; see maintenance.py
# for why retention is an age rather than a version count.
OPTIMIZE_SCHEDULE = (
    omnigraph_config.get("optimize_schedule") or DEFAULT_OPTIMIZE_SCHEDULE
)
CLEANUP_SCHEDULE = omnigraph_config.get("cleanup_schedule") or DEFAULT_CLEANUP_SCHEDULE
# From format 14 the optimize and cleanup sweeps are one nightly stop window
# (maintenance.create_maintenance_window), and the two schedules above are
# unused. The probe skips the window's hour there.
MAINTENANCE_SCHEDULE = (
    omnigraph_config.get("maintenance_schedule") or DEFAULT_MAINTENANCE_SCHEDULE
)
# `is None`, not `or`: a configured empty list means "optimize only, never
# clean up" and must not read as "unset" and become the default. The image
# renders it as an empty OMNIGRAPH_CLEANUP_ISO_WEEKDAY, which it parses as no
# cleanup days (agent-kit docker/omnigraph_maintenance.py parse_iso_weekdays).
# A bare `7` (the old cleanup_iso_weekday shape) and a boolean (an int subclass
# the image would refuse at start) are both rejected here, at preview.
_configured_cleanup_weekdays = omnigraph_config.get_object("cleanup_iso_weekdays")
if _configured_cleanup_weekdays is None:
    CLEANUP_ISO_WEEKDAYS = DEFAULT_CLEANUP_ISO_WEEKDAYS
elif (
    isinstance(_configured_cleanup_weekdays, list)
    and all(
        type(day) is int and 1 <= day <= 7  # noqa: PLR2004
        for day in _configured_cleanup_weekdays
    )
    and len(set(_configured_cleanup_weekdays)) == len(_configured_cleanup_weekdays)
):
    CLEANUP_ISO_WEEKDAYS = tuple(_configured_cleanup_weekdays)
else:
    msg = (
        "omnigraph:cleanup_iso_weekdays must be a list of distinct days from "
        "1 (Monday) to 7 (Sunday), or [] to never clean up, got "
        f"{_configured_cleanup_weekdays!r}"
    )
    raise ValueError(msg)
if (
    uses_persisted_lock(INTERNAL_SCHEMA_VERSION)
    and omnigraph_config.get("maintenance_schedule")
    and not omnigraph_config.get("council_probe_schedule")
):
    # The probe's default skips the default window's hour. A moved window
    # would otherwise fail the probe every night in its new hour.
    msg = (
        "omnigraph:maintenance_schedule is set without "
        "omnigraph:council_probe_schedule. The council probe has to skip the "
        "hour the data tier is stopped for maintenance; set both."
    )
    raise ValueError(msg)
COUNCIL_PROBE_SCHEDULE = omnigraph_config.get("council_probe_schedule") or (
    MAINTENANCE_WINDOW_PROBE_SCHEDULE
    if uses_persisted_lock(INTERNAL_SCHEMA_VERSION)
    else DEFAULT_PROBE_SCHEDULE
)
CLEANUP_OLDER_THAN = (
    omnigraph_config.get("cleanup_older_than") or DEFAULT_CLEANUP_OLDER_THAN
)
# `cleanup --keep` in place of `--older-than`. Moving off it has a cost; see
# maintenance.py below DEFAULT_CLEANUP_OLDER_THAN before setting or removing it.
# The upper bound is the CLI's: it parses the count as a u32.
CLEANUP_KEEP: int | None = omnigraph_config.get_int("cleanup_keep")
MAX_CLEANUP_KEEP = 2**32 - 1
if CLEANUP_KEEP is not None and (
    not 1 <= CLEANUP_KEEP <= MAX_CLEANUP_KEEP
    or omnigraph_config.get("cleanup_older_than")
):
    msg = (
        f"omnigraph:cleanup_keep must be from 1 to {MAX_CLEANUP_KEEP} and replaces "
        "omnigraph:cleanup_older_than rather than combining with it, got "
        f"cleanup_keep={CLEANUP_KEEP!r}"
    )
    raise ValueError(msg)

# Per-actor admission caps (data_tier.py). Overridable per environment for the
# same reason the schedules above are, and a sharper one: the count's default is
# derived from ONE measurement of ONE environment (CI, 2026-08-12), and the knee
# it encodes moves with graph size — a single-row insert costs a full-table read,
# so Production's larger tables are slower per write and saturate sooner. It will
# move again when that cost is attacked upstream. Retuning admission control
# during an incident must not mean editing this repo, cutting a release and
# rolling an image.
#
# ★ VALIDATED, and NOT with `or`. Two distinct traps, both silent:
#
#   `or` cannot tell 0 from unset. Zero is a MEANINGFUL setting here — it is how
#   an operator says "admit nothing", a real incident answer — and `or` would
#   quietly hand back the default, re-enabling the writes somebody was trying to
#   stop. `is None` is the only test that distinguishes them.
#
#   The server parses these into Rust `u32`/`u64`. A negative or oversized value
#   is not rejected loudly; omnigraph falls back to its own upstream defaults
#   (16 in flight, 4 GiB), which are far LOOSER than ours — so a typo does not
#   tighten the cap or crash the pod, it silently removes both safeguards. That
#   is the worst of the three outcomes and the one nothing downstream reports,
#   so it is refused here, at the point where the value is still readable.
_U32_MAX = 2**32 - 1
_U64_MAX = 2**64 - 1


def _bounded_cap(name: str, value: int | None, default: int, ceiling: int) -> int:
    """Return a stack-config admission cap, or the default.

    Refuses what omnigraph would silently discard — see the note above on the
    u32/u64 fallback.
    """
    if value is None:
        return default
    if not 0 <= value <= ceiling:
        msg = (
            f"omnigraph:{name}={value} is outside the range the server accepts "
            f"(0..{ceiling}). Out of range, omnigraph ignores it and reverts to "
            f"its own default, which is looser than the cap being set here."
        )
        raise ValueError(msg)
    return value


PER_ACTOR_INFLIGHT_MAX = _bounded_cap(
    "per_actor_inflight_max",
    omnigraph_config.get_int("per_actor_inflight_max"),
    DEFAULT_PER_ACTOR_INFLIGHT_MAX,
    _U32_MAX,
)
PER_ACTOR_BYTES_MAX = _bounded_cap(
    "per_actor_bytes_max",
    omnigraph_config.get_int("per_actor_bytes_max"),
    DEFAULT_PER_ACTOR_BYTES_MAX,
    _U64_MAX,
)

cluster_stack = make_stack_reference(projects.EKS, f"operations.{stack_info.name}")
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

NAMESPACE = "omnigraph"
# Where the witan stack runs the two graph writers it owns (see
# witan/__main__.py's NAMESPACE). Only the migration Job's pre-flight reads it.
WITAN_NAMESPACE = "witan"

cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(NAMESPACE, ns)
)

aws_config = AWSBase(
    tags={
        "OU": BusinessUnit.operations,
        "Environment": f"operations-{stack_info.env_suffix}",
        "Application": "omnigraph",
        "Owner": "platform-engineering",
    }
)

k8s_labels = K8sGlobalLabels(
    service=Services.omnigraph,
    ou=BusinessUnit.operations,
    stack=stack_info,
)
k8s_global_labels = k8s_labels.model_dump()

# {actor_id: token} JSON map omnigraph-server boots its bearer-token auth from
# (OMNIGRAPH_SERVER_BEARER_TOKENS_FILE). The same artifact witan resolves
# per-user tokens from in its own namespace — both sync from the one Vault
# source (secret-operations/witan/actor-tokens), agent-kit ADR-0004 D3.
ACTOR_TOKENS_SECRET_NAME = "actor-tokens"  # noqa: S105  # pragma: allowlist secret
ACTOR_TOKENS_SECRET_KEY = "tokens.json"  # noqa: S105  # pragma: allowlist secret
# Key the map is stored under *inside* the Vault secret. Populated below from a
# SOPS-encrypted, per-environment source file — this is the contract that file
# must follow (an "actor_tokens" mapping under this key), and the VSO template
# further down resolves to an empty Secret — and the app to an empty token
# map — if the Vault secret uses any other key.
ACTOR_TOKENS_VAULT_KEY = "tokens_json"  # pragma: allowlist secret
# The raw svc-witan-ci token, read by the witan CI indexer, the view reaper and
# (where svc-witan-admin is not provisioned) the migration Job. See
# applications/witan/__main__.py and witan_policy.hcl. The MCP tier's memory
# path does not read it: every memory call there runs as the caller's own actor
# token. Its value must match the "svc-witan-ci" entry of the actor-tokens map
# above; both come from the same SOPS source record below so they can't drift.
WITAN_CI_TOKEN_VAULT_KEY = "token"  # noqa: S105  # pragma: allowlist secret

# The break-glass maintenance principal (agent-kit ADR-0005 path b, ADR-0002 D4
# as amended). Same shape as the CI token above — a raw single-actor token
# carried on its own Vault path so the witan stack's maintenance Jobs mount only
# that one value, plus the matching entry in the actor-tokens map so
# omnigraph-server will accept it. Both come from the one SOPS record, checked
# against each other below.
#
# Separate from svc-witan-ci because the in-cluster migration Job would
# otherwise keep authenticating as the code-graph pipeline — an identity with no
# legitimate access to the memory graph at all — and separate from
# svc-witan-service because the serving tier should not hold a credential that
# can rewrite memory rows. Cedar grants it `change` only on the memory graph,
# where every human user already has it; on the code and bridge graphs it is
# read + schema only (agent-kit mcp/servers/witan/policy/).
#
# Optional, unlike the CI token: environments whose SOPS file predates this are
# left exactly as they were, still running maintenance as svc-witan-ci, and no
# resource here or in the witan stack materializes. Adding the two keys and
# deploying is what switches an environment over. See
# docs/witan-admin-break-glass-runbook.md.
WITAN_ADMIN_TOKEN_VAULT_PATH = "secret-operations/witan/admin-token"  # noqa: S105  # pragma: allowlist secret
WITAN_ADMIN_TOKEN_VAULT_KEY = "token"  # noqa: S105  # pragma: allowlist secret
WITAN_ADMIN_ACTOR_ID = "svc-witan-admin"

# The MCP serving tier's own account — the third and last of the non-human
# principals, same shape as the two above.
#
# It exists for the questions the tier asks *about* the server rather than of a
# graph: `omnigraph graphs list`, which witan_code.store.ensure_store runs before
# a write to confirm the cluster declares the target graph, and which backs
# code_indexed_repos. That listing is server-scoped (Cedar `graph_list`), belongs
# to no actor, and happens before witan_code.ingest._client swaps in the
# requesting actor's token — so it authenticates as the service or not at all.
# Until now the tier borrowed svc-witan-ci for it, which worked but attributed
# the serving tier's enumerations to the code-graph pipeline and coupled the two
# credentials' rotation.
#
# NOT OPTIONAL, unlike the admin principal — and this is the one real difference
# between them. An environment that skips `admin_token` keeps running maintenance
# as svc-witan-ci, which is a working arrangement. An environment that skips this
# one has an MCP tier that cannot enumerate graphs, and therefore cannot write a
# code graph at all: `graph_list` is denied, `ensure_store` fails ahead of every
# write, and `code_indexed_repos` returns nothing. The all-or-nothing checks
# below are hard requirements wherever a SOPS file exists, rather than the opt-in
# pair `admin_token` gets.
#
# WHAT THAT FAILURE LOOKS LIKE CHANGED, and the distinction matters for anyone
# debugging it. omnigraph-policy refuses to boot on a group with no members
# ("policy group '<name>' must not be empty", omnigraph-policy/src/lib.rs:302),
# so this was briefly a crash-looping data tier — it took CI down on 2026-08-06
# between the bundles landing and this account existing. agent-kit #188 then
# taught the boot-time renderer to DROP an unprovisioned group and every rule
# naming it, rather than emit one the server rejects. So today the server starts
# cleanly and the tier is simply granted nothing.
#
# That makes checking here MORE valuable, not less: the failure it prevents is
# now silent. A crash-loop announces itself; a dropped group looks like a healthy
# deploy until someone notices code-graph writes failing.
WITAN_SERVICE_TOKEN_VAULT_PATH = "secret-operations/witan/service-token"  # noqa: S105  # pragma: allowlist secret
WITAN_SERVICE_TOKEN_VAULT_KEY = "token"  # noqa: S105  # pragma: allowlist secret
WITAN_SERVICE_ACTOR_ID = "svc-witan"

# The synthetic-monitoring principal (agent-kit
# mcp/servers/witan/policy/memory.policy.yaml `witan-probe` group). Same shape
# as admin_token: a raw single-actor token on its own Vault path, plus the
# matching entry in the actor-tokens map, both from the one SOPS record.
#
# Optional, the same way admin_token is: an environment whose SOPS file
# predates this simply has no council-health CronJob deployed, rather than one
# that crash-loops on a missing Secret. Separate from every other identity —
# it is read-only on the memory graph and nothing else, so a leaked probe
# token is worth exactly that much.
WITAN_PROBE_TOKEN_VAULT_PATH = "secret-operations/witan/probe-token"  # noqa: S105  # pragma: allowlist secret
WITAN_PROBE_TOKEN_VAULT_KEY = "token"  # noqa: S105  # pragma: allowlist secret
WITAN_PROBE_ACTOR_ID = "svc-witan-probe"

##############################################
#   Vault secret source (SOPS -> Vault)       #
##############################################
# This stack is the sole writer of both Vault paths below — the witan stack
# (applications/witan) only ever reads them via its own OLVaultK8SSecret. One
# writer per path avoids two independent Pulumi programs racing to write the
# same Vault secret. The destination path is deliberately the same literal
# string in every environment: CI/QA/Production each already have their own
# physically separate Vault server (vault-<env>.odl.mit.edu, see
# setup_vault_provider), so environment separation comes from which Vault
# this stack's provider is pointed at, not from anything in the path itself.
# Not yet seeded for every environment (bootstrapping is manual), so a
# *missing* file is read best-effort — that environment just gets neither
# Vault write, leaving actor_tokens_secret's VSO sync exactly as unfulfilled
# as it is today rather than hard-failing the rest of this stack's resources
# (same tolerance open_metadata/__main__.py uses for its own connector
# secrets). A *present* file is not optional, though: a decrypt failure or
# missing/mismatched keys fails the whole preview/up rather than silently
# creating actor_tokens_secret and the Deployment that mounts it against an
# incomplete or absent Vault source — which would just recreate the
# ContainerCreating bug this stack exists to fix, with `pulumi up` reporting
# success.
_witan_secrets_path = Path(f"omnigraph/secrets.{stack_info.env_suffix}.yaml")
_witan_secrets_source: dict[str, Any] = {}
if (_BRIDGE_SECRETS_DIR / _witan_secrets_path).exists():
    _witan_secrets_source = read_yaml_secrets(_witan_secrets_path)
    if not isinstance(_witan_secrets_source, dict):
        msg = (
            f"Failed to decrypt omnigraph/secrets.{stack_info.env_suffix}.yaml: "
            f"expected a dict but got {type(_witan_secrets_source).__name__}. "
            "Check that sops can decrypt the file and that Vault-transit/KMS "
            "access is available."
        )
        raise TypeError(msg)

    _actor_tokens_map = _witan_secrets_source.get("actor_tokens") or {}
    _witan_ci_token = _witan_secrets_source.get("ci_token")
    if not _witan_ci_token or not _actor_tokens_map:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml is missing "
            "required keys: both 'ci_token' and a non-empty 'actor_tokens' "
            "map are required once the file exists."
        )
        raise ValueError(msg)
    if _actor_tokens_map.get(WITAN_CI_ACTOR_ID) != _witan_ci_token:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: ci_token must "
            f"match actor_tokens['{WITAN_CI_ACTOR_ID}'] (ADR-0009 decision "
            "point 3) — they are the same token exposed to two different "
            "consumers."
        )
        raise ValueError(msg)

    # Optional, but all-or-nothing. Half-configuring this is worse than not
    # configuring it: a token in the actor map with no `admin_token` record
    # leaves a credential omnigraph-server accepts that nothing can use, and an
    # `admin_token` with no map entry gives the witan stack's Jobs a token the
    # server 401s — a failure that surfaces as a migration Job crash-looping on
    # every deploy, at the point where it gates the MCPServer.
    _witan_admin_token = _witan_secrets_source.get("admin_token")
    _mapped_admin_token = _actor_tokens_map.get(WITAN_ADMIN_ACTOR_ID)

    # ABSENT AND BLANK ARE DIFFERENT THINGS, and every check below turns on
    # `is None` rather than truthiness because of it. A key that is simply not
    # in the file is an environment that has not opted in; a key present but
    # empty — or holding a stray space, which is *truthy* — is a mistake in a
    # hand-edited SOPS file, and the two must not resolve to the same behaviour.
    # Treated as absent, an empty `admin_token` silently leaves maintenance
    # running as svc-witan-ci while the operator believes they switched it over,
    # which is the exact failure the all-or-nothing rule below exists to catch;
    # treated as present, a whitespace token gets written to Vault and 401s
    # everything that reads it.
    for _label, _value in (
        ("admin_token", _witan_admin_token),
        (f"actor_tokens['{WITAN_ADMIN_ACTOR_ID}']", _mapped_admin_token),
    ):
        if _value is not None and not str(_value).strip():
            msg = (
                f"omnigraph/secrets.{stack_info.env_suffix}.yaml: {_label} is "
                "present but empty. Remove the key to leave this environment on "
                "svc-witan-ci, or give it a real token — an empty value is not "
                "the same as an absent one "
                "(see docs/witan-admin-break-glass-runbook.md)."
            )
            raise ValueError(msg)

    if (_witan_admin_token is None) != (_mapped_admin_token is None):
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: 'admin_token' and "
            f"actor_tokens['{WITAN_ADMIN_ACTOR_ID}'] must be set together or "
            "not at all — one without the other provisions a credential that "
            "cannot authenticate (see docs/witan-admin-break-glass-runbook.md)."
        )
        raise ValueError(msg)
    if _witan_admin_token is not None and _mapped_admin_token != _witan_admin_token:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: admin_token must "
            f"match actor_tokens['{WITAN_ADMIN_ACTOR_ID}'] — they are the same "
            "token exposed to two different consumers (agent-kit ADR-0005 path b)."
        )
        raise ValueError(msg)
    if _witan_admin_token is not None and _witan_admin_token == _witan_ci_token:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: admin_token must "
            "not equal ci_token. The whole point of the break-glass principal "
            "is that maintenance stops running as the code-graph pipeline; one "
            "shared value would make the two identities indistinguishable to "
            "the server while looking separate here."
        )
        raise ValueError(msg)

    # svc-witan, the serving tier's own account. REQUIRED, not opt-in — see
    # WITAN_SERVICE_TOKEN_VAULT_PATH. Caught here because the runtime failure is
    # silent: the boot-time renderer drops the unprovisioned `witan-service`
    # group and its rules, so the server starts cleanly and the MCP tier is
    # simply denied `graph_list` from then on.
    _witan_service_token = _witan_secrets_source.get("service_token")
    _mapped_service_token = _actor_tokens_map.get(WITAN_SERVICE_ACTOR_ID)

    for _label, _value in (
        ("service_token", _witan_service_token),
        (f"actor_tokens['{WITAN_SERVICE_ACTOR_ID}']", _mapped_service_token),
    ):
        if _value is None or not str(_value).strip():
            msg = (
                f"omnigraph/secrets.{stack_info.env_suffix}.yaml: {_label} is "
                "missing or empty, and it is required — without it the "
                "'witan-service' Cedar group has no members, the boot-time "
                "renderer drops it, and the MCP tier is denied `graph_list`. "
                "Every code-graph write then fails and `code_indexed_repos` "
                "returns nothing, on a data tier that looks healthy throughout. "
                "Mint one with `openssl rand -hex 32` and set both keys to it "
                "(see docs/witan-service-account-runbook.md)."
            )
            raise ValueError(msg)

    if _mapped_service_token != _witan_service_token:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: service_token must "
            f"match actor_tokens['{WITAN_SERVICE_ACTOR_ID}'] — they are the same "
            "token exposed to two different consumers, exactly as ci_token and "
            "admin_token are."
        )
        raise ValueError(msg)

    # Distinct from BOTH of the others. The serving tier is the one principal
    # that holds a credential while serving user traffic, so collapsing it into
    # either of the others is what would let a request-time identity reach
    # privileges it should not have: svc-witan-ci can write a graph's shared
    # default-branch view, and svc-witan-admin can rewrite memory rows. Cedar
    # distinguishes them by actor id alone, so two principals sharing a token
    # are one principal with the union of their grants, however separate the
    # groups look in the bundle.
    # Each pair carries the ACTOR ID, not a word derived from the key name. An
    # earlier version said "everything ci can do", which is ambiguous on its own
    # and actively misleading in this message: the same sentence already names
    # the environment, and that environment is literally called `ci`. The thing
    # being collapsed is an actor, so the message names actors.
    for _other_label, _other_actor, _other in (
        ("ci_token", WITAN_CI_ACTOR_ID, _witan_ci_token),
        ("admin_token", WITAN_ADMIN_ACTOR_ID, _witan_admin_token),
    ):
        if _other is not None and _witan_service_token == _other:
            msg = (
                f"omnigraph/secrets.{stack_info.env_suffix}.yaml: service_token "
                f"must not equal {_other_label}. Cedar tells these principals "
                f"apart by actor id alone, so a shared value makes "
                f"{WITAN_SERVICE_ACTOR_ID} and {_other_actor} one principal "
                f"holding both sets of grants — the serving tier would gain "
                f"everything {_other_actor} can do, while the bundle still "
                "shows them as separate groups."
            )
            raise ValueError(msg)

    # svc-witan-probe, the council-health CronJob's identity. Optional and
    # all-or-nothing, same shape as admin_token — see
    # WITAN_PROBE_TOKEN_VAULT_PATH.
    _witan_probe_token = _witan_secrets_source.get("probe_token")
    _mapped_probe_token = _actor_tokens_map.get(WITAN_PROBE_ACTOR_ID)

    for _label, _value in (
        ("probe_token", _witan_probe_token),
        (f"actor_tokens['{WITAN_PROBE_ACTOR_ID}']", _mapped_probe_token),
    ):
        if _value is not None and not str(_value).strip():
            msg = (
                f"omnigraph/secrets.{stack_info.env_suffix}.yaml: {_label} is "
                "present but empty. Remove the key to leave this environment "
                "with no council-health CronJob, or give it a real token — an "
                "empty value is not the same as an absent one."
            )
            raise ValueError(msg)

    if (_witan_probe_token is None) != (_mapped_probe_token is None):
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: 'probe_token' "
            f"and actor_tokens['{WITAN_PROBE_ACTOR_ID}'] must be set together "
            "or not at all — one without the other provisions a credential "
            "that cannot authenticate."
        )
        raise ValueError(msg)
    if _witan_probe_token is not None and _mapped_probe_token != _witan_probe_token:
        msg = (
            f"omnigraph/secrets.{stack_info.env_suffix}.yaml: probe_token must "
            f"match actor_tokens['{WITAN_PROBE_ACTOR_ID}'] — they are the same "
            "token exposed to two different consumers, exactly as ci_token and "
            "admin_token are."
        )
        raise ValueError(msg)
    for _other_label, _other_actor, _other in (
        ("ci_token", WITAN_CI_ACTOR_ID, _witan_ci_token),
        ("admin_token", WITAN_ADMIN_ACTOR_ID, _witan_admin_token),
        ("service_token", WITAN_SERVICE_ACTOR_ID, _witan_service_token),
    ):
        if (
            _witan_probe_token is not None
            and _other is not None
            and _witan_probe_token == _other
        ):
            msg = (
                f"omnigraph/secrets.{stack_info.env_suffix}.yaml: probe_token "
                f"must not equal {_other_label}. Cedar tells these principals "
                f"apart by actor id alone, so a shared value makes "
                f"{WITAN_PROBE_ACTOR_ID} and {_other_actor} one principal "
                f"holding both sets of grants — the probe would gain "
                f"everything {_other_actor} can do, while the bundle still "
                "shows them as separate groups."
            )
            raise ValueError(msg)
else:
    _actor_tokens_map = {}
    _witan_ci_token = None
    _witan_admin_token = None
    _witan_service_token = None
    _witan_probe_token = None

# A content fingerprint of the service-tokens map, independent of which of the
# two writers below is active. Not secret — sha256 of the map's own JSON
# encoding, not the tokens' plaintext — so it is safe to use as a plain
# resource annotation and to export.
#
# Every consumer that needs to react to a service-account being minted or
# rotated, rather than merely to a matching CR spec Pulumi happens to already
# be diffing, threads THIS through as a forced-update trigger:
#   - create_token_sync's service_tokens_fingerprint (below), so the
#     bootstrap Job re-runs the actor-tokens merge inside this `pulumi up`;
#   - actor_tokens_secret's dest_secret_annotations (below), because writing
#     to the Vault path does not by itself change anything Pulumi is tracking
#     on that VaultStaticSecret CR — the CR's own spec is otherwise static —
#     so without this the K8s API sees no update at all and the Vault
#     Secrets Operator falls back to its refresh_after poll (up to 15m)
#     rather than reconciling promptly;
#   - the exported `service_tokens_fingerprint`, which the witan stack folds
#     into its own copy of this token's Secret for the same reason on
#     rotation specifically — see that stack's witan_code_token_secret. On
#     first minting, `path` itself changes there and would carry the update
#     regardless; only rotation-in-place needs the fingerprint.
_actor_tokens_fingerprint = hashlib.sha256(
    json.dumps(_actor_tokens_map, sort_keys=True).encode()
).hexdigest()

# The non-human actors, on their own Vault path. This is always written, in
# every environment, and is the *input* the token-sync job merges Keycloak's
# per-user entries into — see WHO WRITES actor-tokens below.
service_tokens_vault_secret = None
if _actor_tokens_map:
    service_tokens_vault_secret = vault.generic.Secret(
        f"omnigraph-service-tokens-vault-secret-{stack_info.env_suffix}",
        path=SERVICE_TOKENS_VAULT_PATH,
        data_json=Output.secret(
            json.dumps({ACTOR_TOKENS_VAULT_KEY: json.dumps(_actor_tokens_map)})
        ),
    )

##############################################
#   WHO WRITES actor-tokens                   #
##############################################
# Exactly one writer, but which one depends on whether this environment has a
# Keycloak client provisioned for the sync job:
#
#   token sync OFF -> this program writes secret-operations/witan/actor-tokens
#                     straight from the SOPS map. There are no per-user entries
#                     to preserve, so the merged map and the service map are the
#                     same thing.
#   token sync ON  -> the CronJob in token_sync.py writes it, as
#                     service-tokens plus one act-<sub> entry per enabled
#                     human realm user, and this program stops writing it.
#
# The two must never overlap. A Pulumi write alongside the job's would revert
# every per-user entry on each `pulumi up` — every user 401ing until the next
# hourly run, plus an omnigraph-server restart at each end of that window.
#
# retain_on_delete is what makes the OFF -> ON transition safe. Removing this
# resource from the program would otherwise DELETE the Vault path, and the
# bootstrap Job that rewrites it is not ordered against that deletion; the
# window between them is one where omnigraph-server has no valid token for
# anybody. Retained, Pulumi drops it from state and leaves the content alone,
# and the job's first run takes over an already-populated path.
#
# WHICH MAKES THE ROLLOUT TWO STEPS, NOT ONE. Pulumi reads retainOnDelete from
# the STATE at deletion time, and a resource absent from the program is never
# re-registered — so the flag has to already be recorded before the environment
# is switched on. Deploy this change with the switch still off (one `pulumi up`
# that records the flag against an otherwise unchanged resource), and only then
# set `omnigraph:keycloak_url` and deploy again. Doing both in one `pulumi up`
# deletes the Vault path and leaves every user 401ing until the bootstrap Job
# lands. See docs/witan-token-sync-runbook.md.
actor_tokens_vault_secret = None
if _actor_tokens_map and not _TOKEN_SYNC_ENABLED:
    actor_tokens_vault_secret = vault.generic.Secret(
        f"omnigraph-actor-tokens-vault-secret-{stack_info.env_suffix}",
        path=ACTOR_TOKENS_VAULT_PATH,
        data_json=Output.secret(
            json.dumps({ACTOR_TOKENS_VAULT_KEY: json.dumps(_actor_tokens_map)})
        ),
        opts=ResourceOptions(retain_on_delete=True),
    )

if _witan_ci_token:
    vault.generic.Secret(
        f"omnigraph-witan-ci-token-vault-secret-{stack_info.env_suffix}",
        path="secret-operations/witan/ci-token",
        data_json=Output.secret(
            json.dumps({WITAN_CI_TOKEN_VAULT_KEY: _witan_ci_token})
        ),
    )

# The break-glass principal's own path, written the same way and by the same
# sole writer. Nothing in THIS stack consumes it — the maintenance Jobs that do
# live in the witan stack, which reads it through its own VSO sync (one writer
# per Vault path, as above).
if _witan_admin_token is not None:
    vault.generic.Secret(
        f"omnigraph-witan-admin-token-vault-secret-{stack_info.env_suffix}",
        path=WITAN_ADMIN_TOKEN_VAULT_PATH,
        data_json=Output.secret(
            json.dumps({WITAN_ADMIN_TOKEN_VAULT_KEY: _witan_admin_token})
        ),
    )

# The serving tier's account, same sole-writer arrangement. Consumed only by the
# witan stack's `witan-code-token` Secret, which used to point at ci-token.
if _witan_service_token is not None:
    vault.generic.Secret(
        f"omnigraph-witan-service-token-vault-secret-{stack_info.env_suffix}",
        path=WITAN_SERVICE_TOKEN_VAULT_PATH,
        data_json=Output.secret(
            json.dumps({WITAN_SERVICE_TOKEN_VAULT_KEY: _witan_service_token})
        ),
    )

# The council-health probe's account. Consumed only by this stack's own
# council-health CronJob below — unlike the other three, nothing outside this
# program reads this path, so it needs no cross-stack StackReference.
witan_probe_token_vault_secret = None
if _witan_probe_token is not None:
    witan_probe_token_vault_secret = vault.generic.Secret(
        f"omnigraph-witan-probe-token-vault-secret-{stack_info.env_suffix}",
        path=WITAN_PROBE_TOKEN_VAULT_PATH,
        data_json=Output.secret(
            json.dumps({WITAN_PROBE_TOKEN_VAULT_KEY: _witan_probe_token})
        ),
    )

##############################################
#   Vault auth binding (IRSA + VSO sync)      #
##############################################
# omnigraph-server needs AWS access for its S3-backed store (IRSA below;
# data_tier.py attaches the bucket policy once the OLBucket ARN is known) plus
# the Vault Secrets Operator sync wiring for the actor-tokens Secret.
omnigraph_auth_binding = OLEKSAuthBinding(
    OLEKSAuthBindingConfig(
        application_name="omnigraph",
        namespace=NAMESPACE,
        stack_info=stack_info,
        aws_config=aws_config,
        iam_policy_document=None,
        vault_policy_path=Path(__file__).parent.joinpath("omnigraph_policy.hcl"),
        cluster_name=cluster_stack.require_output("cluster_name"),
        cluster_identities=cluster_stack.require_output("cluster_identities"),
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        # The maintenance window needs the server's S3 access and is a
        # separate ServiceAccount for its Kubernetes access: it may scale the
        # server Deployment, which the server itself must not (maintenance.py).
        irsa_service_account_name=[
            "omnigraph-server",
            MAINTENANCE_SERVICE_ACCOUNT_NAME,
        ],
        create_irsa_service_account=True,
        # Must match the ServiceAccount OLVaultK8SResources creates for the VSO
        # to authenticate with, which is always f"{application_name}-vault".
        vault_sync_service_account_names=["omnigraph-vault"],
        k8s_labels=k8s_labels,
    )
)

##############################################
#   Keycloak realm -> actor tokens             #
##############################################
token_sync = None
if _TOKEN_SYNC_ENABLED:
    # _actor_tokens_fingerprint (module level, above) feeds the bootstrap
    # Job's own re-run trigger (token_sync.py) so that adding a service
    # account (e.g. `witan/service-token`) forces the actor-tokens merge to
    # run in THIS `pulumi up`, rather than leaving it to the next hourly
    # CronJob tick — see tk-close-the-witan-service-token-deploy-order-windo-91b403.
    # Without this, `service_token_provisioned` below flips true (and the
    # witan stack repoints `witan-code-token`) before the server has ever
    # heard of the new actor.
    token_sync = create_token_sync(
        stack_info=stack_info,
        namespace=NAMESPACE,
        k8s_global_labels=k8s_global_labels,
        # Non-None by _TOKEN_SYNC_ENABLED, which is exactly `bool(KEYCLOAK_URL)`.
        keycloak_url=KEYCLOAK_URL or "",
        keycloak_realm=KEYCLOAK_REALM,
        vault_address=Config("vault").get("address")
        or f"https://vault-{stack_info.env_suffix}.odl.mit.edu",
        vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
        vault_auth_name=omnigraph_auth_binding.vault_k8s_resources.auth_name,
        schedule=TOKEN_SYNC_SCHEDULE,
        service_tokens_fingerprint=_actor_tokens_fingerprint,
        # The job reads the service map on every run and refuses to write an
        # actor map without it, so the Vault write has to land first.
        depends_on=[
            omnigraph_auth_binding.vault_k8s_resources,
            *([service_tokens_vault_secret] if service_tokens_vault_secret else []),
        ],
    )

actor_tokens_secret = OLVaultK8SSecret(
    f"omnigraph-actor-tokens-secret-{stack_info.env_suffix}",
    resource_config=OLVaultK8SStaticSecretConfig(
        name=ACTOR_TOKENS_SECRET_NAME,
        namespace=NAMESPACE,
        labels=k8s_global_labels,
        dest_secret_labels=k8s_global_labels,
        dest_secret_name=ACTOR_TOKENS_SECRET_NAME,
        dest_secret_type="Opaque",  # pragma: allowlist secret  # noqa: S106
        mount="secret-operations",
        mount_type="kv-v1",
        path="witan/actor-tokens",
        exclude_raw=True,
        excludes=[".*"],
        templates={
            ACTOR_TOKENS_SECRET_KEY: (
                f'{{{{ get .Secrets "{ACTOR_TOKENS_VAULT_KEY}" }}}}'
            )
        },
        refresh_after="15m",
        # omnigraph-server SHA-256-hashes the token map once at boot and never
        # re-reads the file (upstream docs/user/operations/server.md "Auth
        # model"; there is no SIGHUP, admin endpoint, or runtime registration
        # — see the upstream ask filed alongside this). So syncing a new token
        # into the Secret is only half of "add a user": without a restart the
        # server keeps 401-ing that bearer token indefinitely, even though
        # witan's own ActorTokenResolver — reading the SAME file — picks it up
        # on the very next request. The two halves have to be one operation.
        #
        # Making that one operation the VSO's job, rather than the (not yet
        # built) Keycloak token-sync job's, is deliberate:
        #   - it holds for EVERY writer of the Vault path, not just that job —
        #     this stack's own SOPS-sourced write, a break-glass `vault kv
        #     put`, and the sync job alike;
        #   - the sync job would otherwise need RBAC to patch a Deployment in
        #     a namespace it has no other business in, and "write Vault" and
        #     "restart the server" would be two independently-failing steps
        #     with a silently-stale server as the failure mode;
        #   - the VSO already owns "Vault content changed -> Secret updated",
        #     so it is the one controller that can observe the change.
        # A restart fires only when the rendered Secret content actually
        # changes, not on every `refresh_after` poll, so steady state is
        # quiet; 15m is the resulting worst-case onboarding latency.
        #
        # BLAST RADIUS, deliberately accepted: the data tier is replicas=1 +
        # strategy=Recreate (see data_tier.py — its storage is
        # strict-single-version, so two binaries must never hold the same S3
        # store), which makes this a hard ~10-30s outage of the graph, not a
        # rolling one. Every witan MCP call in that window would fail, so it
        # is paired with connect-failure retry in the client that absorbs the
        # gap (agent-kit packages/witan-core/witan_core/omnigraph.py,
        # _UNAVAILABLE_MARKERS: a ~42s budget, connection-ESTABLISHMENT
        # failures only). Do not shorten refresh_after below the point where
        # two restarts could overlap that retry budget.
        restart_targets=[
            OLVaultRestartTarget(kind="Deployment", name=OMNIGRAPH_SERVER_SERVICE_NAME)
        ],
        # Forces a real update to this CR's spec (destination.annotations,
        # not bare metadata) whenever the service-tokens map's content
        # changes — bumping the object's generation the same way any other
        # spec edit would. Without this, a Vault write alone leaves the CR's
        # OWN spec byte-identical, so Pulumi issues no API call at all for it
        # and the VSO has nothing to react to except its refresh_after poll
        # (worst case 15m, per the comment above). This does not make
        # `pulumi up` itself block until the VSO has finished rendering the
        # Secret and rolling the Deployment — that would need the VSO's own
        # status condition, which this CR's generic apply does not await —
        # but it does mean the reconcile starts immediately rather than
        # possibly not for up to 15 more minutes.
        dest_secret_annotations={
            "ol.mit.edu/service-tokens-fingerprint": _actor_tokens_fingerprint
        },
        vaultauth=omnigraph_auth_binding.vault_k8s_resources.auth_name,
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
        # Whichever of the two writers this environment uses has to have
        # written the Vault path before the VSO is asked to render it —
        # otherwise the Secret comes up empty and the Deployment that mounts it
        # sits in ContainerCreating. Exactly one of these is ever non-None.
        depends_on=[
            omnigraph_auth_binding.vault_k8s_resources,
            *([actor_tokens_vault_secret] if actor_tokens_vault_secret else []),
            *([token_sync.bootstrap_job] if token_sync else []),
        ],
    ),
)

#########################################
#   omnigraph-server data tier           #
#########################################
data_tier = create_data_tier(
    stack_info=stack_info,
    namespace=NAMESPACE,
    k8s_global_labels=k8s_global_labels,
    aws_config=aws_config,
    auth_binding=omnigraph_auth_binding,
    actor_tokens_secret_name=ACTOR_TOKENS_SECRET_NAME,
    actor_tokens_secret=actor_tokens_secret,
    managed_repos=MANAGED_REPOS,
    optimize_schedule=OPTIMIZE_SCHEDULE,
    cleanup_schedule=CLEANUP_SCHEDULE,
    cleanup_older_than=CLEANUP_OLDER_THAN,
    storage_prefix=STORAGE_PREFIX,
    # Not used to build anything — these are what the DEPLOYING IMAGE's own
    # declared storage format is cross-checked against, once data_tier has
    # resolved the image reference. See validate_image_internal_schema.
    internal_schema_version=INTERNAL_SCHEMA_VERSION,
    migrate_to_prefix=MIGRATE_TO_PREFIX,
    deployed_written_internal_schema=DEPLOYED_WRITTEN_INTERNAL_SCHEMA,
    storage_restored_to_format=STORAGE_RESTORED_TO_FORMAT,
    deployed_witan_http_api_contracts=DEPLOYED_WITAN_HTTP_API_CONTRACTS,
    server_memory_request=SERVER_MEMORY_REQUEST,
    server_memory_limit=SERVER_MEMORY_LIMIT,
    per_actor_inflight_max=PER_ACTOR_INFLIGHT_MAX,
    per_actor_bytes_max=PER_ACTOR_BYTES_MAX,
    graph_removal_allowlist=GRAPH_REMOVAL_ALLOWLIST,
    withheld_graphs=WITHHELD_GRAPHS,
    boot_budget_seconds=BOOT_BUDGET_SECONDS,
    maintenance_schedule=MAINTENANCE_SCHEDULE,
    cleanup_iso_weekdays=CLEANUP_ISO_WEEKDAYS,
    cleanup_keep=CLEANUP_KEEP,
    # Arming a migration suspends the maintenance CronJobs for its duration.
    # They write directly to the store, so scaling the Deployment to zero does
    # not stop them, and `optimize` rewriting fragments between the export and
    # the verification is a write to a root the migration needs frozen. Tied to
    # the same config that creates the Job so the two cannot drift: clearing
    # `migrate_from_image` resumes them in the same `pulumi up`.
    suspend_maintenance=bool(MIGRATE_FROM_IMAGE),
    # Same switch, second effect: no cluster-apply Job while the migration
    # is armed. See data_tier.py's cluster_apply_job for why.
    migration_armed=bool(MIGRATE_FROM_IMAGE),
)

#########################################
#   storage-format migration (opt-in)   #
#########################################
# Absent unless an operator is deliberately running a migration. Setting
# `omnigraph:migrate_from_image` (the CURRENTLY-DEPLOYED image ref) together
# with `omnigraph:migrate_to_prefix` creates a one-shot Job that rebuilds every
# graph at `s3://<bucket>/<migrate_to_prefix>`, exporting with the old image's
# binary and loading with this deploy's. Clearing the config removes the Job.
#
# ARMING THIS DOES NOT CUT OVER, and that separation is the whole point.
# `storage_prefix` is what the cluster SERVES; setting it moves storage_uri,
# rolls the Deployment's config hash and redirects both maintenance CronJobs,
# immediately. If the migration reused it, arming would point the running
# server at an empty root before the rebuild wrote anything. So the rebuild
# target is its own knob, and the sequence is: migrate_to_prefix -> run the Job
# -> read the verdict -> storage_prefix.
#
# The Job rebuilds and verifies per-table row counts, then stops — see
# storage_migration.py and docs/omnigraph-storage-format-upgrade-runbook.md.
if MIGRATE_FROM_IMAGE:
    storage_migration = create_storage_migration(
        stack_info=stack_info,
        namespace=NAMESPACE,
        k8s_global_labels=k8s_global_labels,
        old_image=MIGRATE_FROM_IMAGE,
        new_image=data_tier.server_image,
        # SOURCE: the root the cluster serves right now, prefix and all. Only
        # for a first migration is that the bare bucket; after one cutover it
        # is s3://<bucket>/fmt<N>, and a second migration has to export from
        # there. Reading the bucket directly (as this did) works exactly once
        # and then silently exports from a path holding the pre-migration data.
        old_storage_root=data_tier.storage_uri,
        # DESTINATION: built from the bucket, NOT from the source — deriving it
        # as f"{source}/{prefix}" nests roots on every migration after the
        # first (s3://bucket/fmt5/fmt6).
        new_storage_root=data_tier.bucket.bucket_v2.bucket.apply(
            lambda name: f"s3://{name}/{MIGRATE_TO_PREFIX}"
        ),
        new_storage_prefix=MIGRATE_TO_PREFIX,
        cluster_configmap_name=CLUSTER_CONFIGMAP_NAME,
        service_account_name="omnigraph-server",
        maintenance=data_tier.maintenance,
        # Arming takes the Deployment to zero, but only this edge stops Pulumi
        # creating the Job alongside that update — the Job would otherwise
        # baseline and export a root the server is still writing.
        server_deployment=data_tier.deployment,
        backup_root=data_tier.bucket.bucket_v2.bucket.apply(
            lambda name: f"s3://{name}/backups"
        ),
        aws_cli_image=cached_image_uri(f"amazon/aws-cli:{AWS_CLI_VERSION}"),
        # The witan stack suspends these two off this stack's `writers_frozen`
        # output; the Job waits until it has.
        witan_namespace=WITAN_NAMESPACE,
        witan_writer_cronjobs=[CI_INDEXER_CRONJOB_NAME, VIEW_REAPER_CRONJOB_NAME],
        witan_server_deployment=WITAN_SERVICE_NAME,
        memory_request=MIGRATION_MEMORY_REQUEST,
        memory_limit=MIGRATION_MEMORY_LIMIT,
    )
    export("storage_migration_job", storage_migration.job.metadata.name)

##############################################
#   Per-graph version census                  #
##############################################
# Hourly per-graph counts of the `_versions/` objects cleanup has to plan,
# read by log_rules/omnigraph_versions.py in the grafana_alerting stack. QA and
# Production schedule no cleanup (omnigraph:cleanup_iso_weekdays: []), so
# nothing else reports how far behind they are. See version_census.py.
create_version_census(
    stack_info=stack_info,
    namespace=NAMESPACE,
    k8s_global_labels=k8s_global_labels,
    aws_cli_image=cached_image_uri(f"amazon/aws-cli:{AWS_CLI_VERSION}"),
    service_account_name="omnigraph-server",
    storage_root=data_tier.storage_uri,
    schedule=DEFAULT_CENSUS_SCHEDULE,
)

##############################################
#   Council-health synthetic probe            #
##############################################
# Entirely self-contained in this stack: unlike the admin/service tokens,
# nothing outside this program consumes the probe's Vault path, so there is no
# cross-stack StackReference to thread through — see WITAN_PROBE_TOKEN_VAULT_PATH.
PROBE_TOKEN_SECRET_NAME = "witan-probe-token"  # noqa: S105  # pragma: allowlist secret
PROBE_TOKEN_SECRET_KEY = "token"  # noqa: S105  # pragma: allowlist secret

council_probe = None
if witan_probe_token_vault_secret is not None:
    probe_token_secret = OLVaultK8SSecret(
        f"omnigraph-witan-probe-token-secret-{stack_info.env_suffix}",
        resource_config=OLVaultK8SStaticSecretConfig(
            name=PROBE_TOKEN_SECRET_NAME,
            namespace=NAMESPACE,
            labels=k8s_global_labels,
            dest_secret_labels=k8s_global_labels,
            dest_secret_name=PROBE_TOKEN_SECRET_NAME,
            dest_secret_type="Opaque",  # pragma: allowlist secret  # noqa: S106
            mount="secret-operations",
            mount_type="kv-v1",
            # Relative to `mount`, same as actor_tokens_secret's `path=
            # "witan/actor-tokens"` above — NOT the full
            # WITAN_PROBE_TOKEN_VAULT_PATH, which already includes the
            # `secret-operations/` mount prefix for the vault.generic.Secret
            # WRITE above (a different resource with a different path
            # convention). Passing the full path here double-counts the
            # mount and 403s: "GET .../secret-operations/secret-operations
            # /witan/probe-token".
            path="witan/probe-token",
            exclude_raw=True,
            excludes=[".*"],
            templates={
                PROBE_TOKEN_SECRET_KEY: (
                    f'{{{{ get .Secrets "{WITAN_PROBE_TOKEN_VAULT_KEY}" }}}}'
                )
            },
            refresh_after="1h",
            # No restart target: each CronJob run is a brand-new pod that
            # mounts the Secret fresh, unlike the always-running data-tier
            # Deployment the actor-tokens sync has to bounce on a change.
            vaultauth=omnigraph_auth_binding.vault_k8s_resources.auth_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[
                omnigraph_auth_binding.vault_k8s_resources,
                witan_probe_token_vault_secret,
            ],
        ),
    )
    council_probe = create_council_probe(
        stack_info=stack_info,
        namespace=NAMESPACE,
        k8s_global_labels=k8s_global_labels,
        omnigraph_server_addr=omnigraph_server_addr(NAMESPACE),
        graph_id=COUNCIL_GRAPH_ID,
        schedule=COUNCIL_PROBE_SCHEDULE,
        probe_token_secret_name=PROBE_TOKEN_SECRET_NAME,
        probe_token_secret_key=PROBE_TOKEN_SECRET_KEY,
        probe_token_secret=probe_token_secret,
    )

export("namespace", NAMESPACE)
export("omnigraph_server_addr", omnigraph_server_addr(NAMESPACE))
# Whether this environment has a council-health CronJob deployed — mint
# `probe_token` in omnigraph/secrets.<env>.yaml to turn it on (see
# WITAN_PROBE_TOKEN_VAULT_PATH). ol-infrastructure's eks_general.py staleness
# rule lists this CronJob by name unconditionally, so an environment that
# never provisions it just has a rule that permanently no-ops (no series,
# no_data_state=OK), not a false alert.
export("council_probe_provisioned", council_probe is not None)
# The Layer-1 graph id consumers must address (`--graph <id>`). Exported
# rather than left to each consumer's own default so the witan stack asks
# for exactly the graph declared in cluster.yaml here.
export("council_graph_id", COUNCIL_GRAPH_ID)
export("omnigraph_server_image_repository", data_tier.image_repository)
# The repos whose `code-<repo>` graphs this cluster serves. Exported so the
# witan stack's CI indexer sweeps exactly the set of graphs declared here: the
# writer's repo list and the cluster's graph list are the same list, and a
# second copy of it in another stack's config could only ever drift.
export("managed_repos", MANAGED_REPOS)
# Mid-migration, the question an operator has is "which root is being served",
# so export the resolved URI — not just the config knob that shaped it, which
# is empty in the steady state and says nothing about the bucket. The prefix
# goes out alongside it because that is the value they would set or clear.
export("storage_uri", data_tier.storage_uri)
export("storage_prefix", STORAGE_PREFIX)
# Whether every direct writer of the graphs should be held still. This stack
# suspends its own two sweeps off the same switch; the witan stack reads this
# to suspend witan-ci-indexer and witan-view-reaper, which it owns.
export("writers_frozen", bool(MIGRATE_FROM_IMAGE))
# Whether this environment's SOPS file carries the break-glass principal, and
# therefore whether secret-operations/witan/admin-token exists. A boolean, not
# the token: the witan stack needs to decide *whether* to declare its
# admin-token Secret and maintenance Jobs, which is a program-time branch, and
# it reads this eagerly (optional_stack_output_value) for exactly that reason.
# Publishing the value itself would put a live credential in this stack's
# outputs, where `pulumi stack output` and every consumer's state would carry
# it — the token travels through Vault, which is what Vault is for.
export("admin_token_provisioned", _witan_admin_token is not None)
# Read by the witan stack to decide whether `witan-code-token` syncs from
# service-token or falls back to ci-token. Always true once a SOPS file exists
# (the checks above are hard requirements), so the flag exists for exactly one
# case: an environment with no SOPS file at all, which provisions neither.
export("service_token_provisioned", _witan_service_token is not None)
# Read by the witan stack to force its own witan-code-token Secret CR to
# change alongside a service-token mint or rotation — see
# _actor_tokens_fingerprint above and witan_code_token_secret in the witan
# stack. A content hash, not the token itself, so it is safe to export.
export("service_tokens_fingerprint", _actor_tokens_fingerprint)
