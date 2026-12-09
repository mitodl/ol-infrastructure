# omnigraph storage-format upgrade runbook

How to roll out an `omnigraph-server` image whose binary bumps the **storage
format**, why the ordinary deploy cannot do it, and how to tell the two cases
apart before you start.

Every command here was run against the live CI deployment on 2026-08-05
(`operations-ci`, omnigraph 0.8.1, `internal-schema 4`), including a full
rehearsal of the rebuild — `cluster import` → `cluster apply` → `load` →
verification — on a scratch prefix with synthetic rows, which round-tripped
exactly. The one thing not exercised is the version gate itself: no
format-bumping image exists yet, so the drill ran the same binary on both
sides.

Step 4's commands changed with omnigraph 0.12 (`cluster import` is gone, and
every direct write keeps the root's lock). The 0.13 forms below were run on
2026-10-12 with the released 0.13.0 binary against local `file://` roots, not
in a pod against S3.

omnigraph 0.18 changed the rebuild again: it refuses the v2 cluster ledger
every older root carries, so the new root is bootstrapped by one `cluster
apply` and every graph is loaded through a 0.18 server running inside the Job's
pod. The automated path below describes that shape. It was rehearsed on
2026-12-07 with the released 0.17.1 and 0.18.0 binaries against a local copy
of CI's `fmt14` root, not in a pod against S3. The manual procedure further
down still shows the 0.13 forms.

## When this applies

Before 0.14, omnigraph storage is strict-single-version: a binary reads exactly
one internal-schema (storage-format) version, and the version gate is enforced
in both directions — including read-only opens. (0.14 opens older formats in
place; see [In-place upgrades](#in-place-upgrades-omnigraph-014-and-later).)
`omnigraph upgrade` converts a
standalone store in place, but it refuses a cluster-managed root, which is what
every deployed graph is, so there is no in-place migration here. A
mixed fleet where an old binary still writes a graph a newer binary has stamped
is unsupported; there is no mixed-version window.

The data tier is already built for the *same*-format case. `applications/omnigraph`
runs a single replica with `strategy=Recreate` (`data_tier.py`), so the old pod
is gone before the new one starts and the two binaries never touch S3 at once.
That is the whole of what Recreate buys, and it is enough for every normal image
bump.

It is **not** enough when the new binary changes the format. Recreate still
starts the new pod against a store the new binary refuses to open, and the
rollout fails on the version gate rather than corrupting anything. The graph is
intact; it is simply unreadable by the image you just shipped, and stays that
way until you either roll back or run the offline rebuild below.

> This is the "offline export/rebuild" path referenced from `data_tier.py`'s
> `strategy=Recreate` comment and from
> [ADR-0009](adr/0009-deploy-witan-as-shared-multi-tenant-mcp-service.md).

### In-place upgrades (omnigraph 0.14 and later)

Not every format change is a rebuild. omnigraph 0.14 writes format 16 but
opens a format-14 root in place (`omnigraph version`: `internal-schema 16
(serves v14 to v16)`), and stamps each branch 16 on its first write. agent-kit
labels both images with the range they serve
(`edu.mit.ol.omnigraph.min-internal-schema` and
`edu.mit.ol.omnigraph.internal-schema`), and preview accepts an image whose
range covers `omnigraph:internal_schema_version` with no migration armed. Such
an upgrade is an image deploy: `storage_prefix` and `internal_schema_version`
stay as they are, and the rebuild procedure below doesn't apply.

It is still one-way. A 0.13 binary refuses a branch 0.14 has stamped, and a
0.14 server rewrites the S3 lock in a form 0.13 refuses on its first start. So
the stack exports `written_internal_schema`, the highest format any image it
deployed onto each root writes, and preview refuses a later image that writes
less ("an image writing format 16 has already been deployed onto this root").
There is no rollback by image alone, and an image deploy takes no backup (only
the rebuild migration Job does). So before the first deploy of an image that
writes a newer format onto a root:

1. Stop every writer: suspend the maintenance CronJob, `witan-ci-indexer` and
   the view reaper, let any Job they started finish, and scale
   `omnigraph-server` to zero.
2. Take a whole-root backup, `__cluster/` included, and verify it (object
   count and bytes against the source prefix).
3. Deploy the image, then scale `omnigraph-server` back to one replica if it
   is still at zero (Pulumi doesn't put `replicas` back after something else
   changed it), and resume the CronJobs.

#### Deploy witan first when the HTTP contract changes

A release that changes the HTTP contract (`Omnigraph-Http-Api`, e.g. 0.13 to
0.14) needs the witan that speaks it running before the server moves, whether
or not the format changes too. witan-core negotiates the contract per server,
but only a witan already running can negotiate. Concourse orders nothing
between the two deploy gates: on 2026-11-04 Production released both together,
`deploy-ol-application-omnigraph-production` finished at 20:37Z, witan's only
started at 20:47Z, and the old witan (contract 0.13 only) failed every graph
call for about 15 minutes.

1. Release witan's gate and wait for `deploy-ol-application-witan-<env>` to
   finish, then for the previous witan pod to be gone
   (`kubectl -n witan get pods`). The deploy job can finish while the old pod
   is still terminating, and it keeps making graph calls through its 10s
   preStop drain and up to 120s of graceful shutdown
   (`applications/witan/deployment.py`).
2. Release omnigraph's gate.

The omnigraph stack enforces this. agent-kit labels the server image with the
contract it speaks (`edu.mit.ol.omnigraph.http-api-contract`) and the witan
image with the contracts it negotiates
(`edu.mit.ol.omnigraph.http-api-contracts`). The witan stack reads its own
image's label while deploying it and exports the list as
`witan_http_api_contracts` once its Deployment has rolled. The omnigraph stack
refuses a server image whose contract isn't in that list ("Release witan's
gate first"), and one the council probe's `SUPPORTED_HTTP_API_CONTRACTS`
(`scripts/check_council_health.py`) doesn't list, so a contract bump in
agent-kit needs a matching ol-infrastructure change to the probe first.

In QA and Production the refusal happens in
`preview-ol-application-omnigraph-<env>`, so no gate issue opens. In CI it
fails `deploy-ol-application-omnigraph-ci`. Either way nothing re-triggers it:
re-run that job by hand once witan's deploy has finished, then release the new
gate. A server image built before the label, or one whose labels ECR can't
serve, skips the whole check with a warning. A witan stack that exports no
contracts (its last deploy predates the export, or its image predates the
label) skips only the witan half; the probe is still checked. The witan stack
fails its own deploy, before anything rolls, if it can't read its image's
labels for any other reason, so a registry error there can't switch the check
off.

The omnigraph stack references the witan stack, which in turn reads
`omnigraph_server_addr` from it. A reference to a stack that doesn't exist
fails the program, so in a new environment run `pulumi stack init` for
`ol-application-witan` first. The omnigraph stack then sees no export and
skips, and witan deploys after it as usual.

To go back:

1. Pause the omnigraph pipeline's automatic deploys, then stop every writer as
   above. Nothing may write the root while it is restored: a running 0.14
   server or maintenance Job would overwrite restored objects or stamp them
   16 again.
2. Restore the root from the backup, `__cluster/` included.
3. Deploy the old image with `omnigraph:storage_restored_to_format` set to the
   format it writes and no migration armed. That lowers the root's mark, and
   preview accepts the old image on that one deploy.
4. Scale `omnigraph-server` back to one replica if it is still at zero, then
   resume the CronJobs once they run the old image, then the pipeline.
5. Remove `storage_restored_to_format` in the next change. Preview refuses it
   on any deploy that isn't a rollback, so a leftover can't permit a later
   rollback that has no restore behind it.

An aborted *rebuild* migration is different. Disarming it onto the old root with
a new image whose range covers that root is now accepted, and that new image
then upgrades the old root in place. To abort a rebuild without touching the
old root, disarm with the old image's digest.

## First: is this actually a format bump?

Most image bumps are not, and running this procedure on one buys an outage for
nothing. There are two numbers, and only one of them is the gate.

**The binary's format version** — `omnigraph version`, second line:

```console
$ kubectl -n omnigraph exec deploy/omnigraph-server -- omnigraph version
omnigraph 0.8.1
internal-schema 4
```

**The store's format version** — `omnigraph snapshot`, third line:

```console
$ kubectl -n omnigraph exec deploy/omnigraph-server -- \
    omnigraph snapshot --store s3://ol-data-witan-ci/graphs/council.omni
branch: main
manifest_version: 4
internal_schema_version: 4
edge:Addresses v1 branch=main rows=0
…
```

> **`manifest_version` is not the format version.** It is a per-store manifest
> revision counter and legitimately differs between graphs in the same cluster —
> on CI, `council` reads `manifest_version: 4` and
> `code-github-com-mitodl-agent-kit` reads `3`, while both are
> `internal_schema_version: 4`. Compare `internal-schema` (binary) against
> `internal_schema_version` (store). Nothing else.

Ask the candidate image directly rather than reading release notes — both images
carry the `omnigraph` CLI alongside the server:

```shell
kubectl -n omnigraph run omnigraph-version-probe --rm -it --restart=Never \
  --image=<new-image-ref> --command -- omnigraph version
```

Same number as the deployed stores → ordinary deploy, stop reading. Different
number → continue.

> **"Ordinary deploy" is not always ordinary.** An upgrade can leave
> `internal-schema` untouched and still require an offline, per-branch
> maintenance pass — omnigraph 0.10.0 kept schema 6 while changing the
> full-text analyzer (Lance 11), which makes every existing full-text index
> unproven and search fail closed with HTTP 409 until it is rebuilt. This gate
> is correct to pass it; it is not the only gate. See
> [`rebuild-full-text-indexes`](omnigraph-store-maintenance-runbook.md#omnigraph-rebuild-full-text-indexes--an-analyzer-generation-cutover)
> in the maintenance runbook, and read the upstream release notes for anything
> describing an index or analyzer change.

## Before you start

- **Pause the `pulumi-omnigraph` Concourse pipeline.** The chain is
  `build-omnigraph-server-image` → CI → QA → Production, each stage triggering
  on the previous stage having deployed *that same image*
  (`src/ol_concourse/pipelines/infrastructure/omnigraph/pipeline.py`). Unpaused,
  it keeps promoting a format-bumping image into the next environment while you
  are still migrating this one. Pause it before the build lands, or as soon as
  you see the failed CI deploy.
- **The witan writers freeze off the same knob, one deploy later.**
  `witan-ci-indexer` and `witan-view-reaper` live in the `witan` namespace and
  belong to the witan stack, and both write to the graphs. The omnigraph stack
  exports `writers_frozen` (true while `migrate_from_image` is set), and the
  witan stack suspends both CronJobs off it. The omnigraph apply cannot change
  witan's resources, so after arming (below) run the witan deploy for the same
  environment: the `pulumi-witan` pipeline job, or a local `pulumi up` in
  `applications/witan` with `WITAN_DOCKER_SHA` set to the deployed digest. A
  witan deploy mid-migration keeps them suspended, so `pulumi-witan` does not
  need pausing.

  **You do not need to check for running writer Jobs by hand.** The migration
  Job's pre-flight does it before taking a baseline: it waits, for up to 30
  minutes, until every writer CronJob (`omnigraph-optimize` and
  `omnigraph-cleanup`, or `omnigraph-maintenance` on an environment already at
  format 14, plus `witan-ci-indexer` and `witan-view-reaper`) show
  `suspend: true` and none owns a Job that lacks a `Complete` or `Failed`
  condition. `suspend` stops the next schedule, not a run already in progress,
  which is why both conditions are checked. A Job counts as running until it
  has a terminal condition, not only while `.status.active` is set, because a
  Job created just before suspension reads `status: {}` until the Job
  controller reconciles it. It also waits for the `omnigraph-server` and
  `witan-server` Deployments to declare 0 replicas and for every pod behind
  their selectors to be gone or in phase `Failed` or `Succeeded`: a pod keeps
  committing until its containers exit, and Pulumi does not put `replicas`
  back if something else changes it. `witan-server` goes to zero with the
  same witan deploy that suspends its CronJobs (`writers_frozen` in
  `applications/witan`), so clients queue task writes in their local journal
  instead of hanging on a server whose graphs are gone. The Job logs `waiting on graph writers: ...` while it waits. If
  it gives up it exits before exporting anything, naming every writer still
  able to write. The usual cause is a witan deploy that has not run yet. Once
  the writers are quiet, re-create the Job by replacing it (its spec is
  immutable, and nothing in the config changed to make Pulumi do so on its own):

  ```shell
  pulumi stack --show-urns --stack <CI|QA|Production> | grep 'batch/v1:Job::omnigraph-storage-migration-'
  OMNIGRAPH_DOCKER_SHA=sha256:<NEW-image-digest> \
    pulumi up --stack <CI|QA|Production> --replace '<the Job URN above>'
  ```

  If you check by hand anyway, a Job is finished only when `CONDITION` shows
  `Complete` or `Failed`; an empty `CONDITION` is still running:

  ```shell
  kubectl -n witan get cronjobs,jobs \
    -o custom-columns='KIND:.kind,NAME:.metadata.name,SUSPEND:.spec.suspend,ACTIVE:.status.active,CONDITION:.status.conditions[*].type'
  ```

  Do NOT filter with `--field-selector status.successful!=1` or
  `kubectl wait --for=condition=complete job --all`: both match long-dead
  *failed* Jobs (this cluster carries indexer failures over a month old), so
  they either report phantom work or block until timeout on corpses.

- **CI, then QA, then Production**, each with a soak. This rebuilds every graph;
  do it once somewhere cheap first.
- **Size the outage.** The data tier is down for the whole procedure — this is
  not a rolling change. Duration scales with total graph size.

  As of 2026-08-05 every environment's `council` is empty (0 rows in every
  table) and the code graphs are effectively unpopulated, so a migration today
  is minutes. Re-measure once real data lands rather than trusting that number.
- **Write down the old image digest.** It is the rollback.

## What gets rebuilt

Every graph in the cluster, not just `council`. `build_cluster_graphs()`
declares:

| Graph id | Schema | Source |
| --- | --- | --- |
| `council` | `schema.pg` | fixed — the Layer-1 memory/task/workflow graph |
| `code-bridge` | `bridge-schema.pg` | fixed — the Layer-2.5 cross-repo bridge |
| `code-<repo>` | `code-schema.pg` | one per entry in `omnigraph:managed_repos` |

CI currently declares 16 graphs. Enumerate from the running config, not from
`managed_repos` — the ids are derived, and re-deriving them by hand is how you
drop one. Produce a plain one-id-per-line list, because every loop below reads
it:

```shell
kubectl -n omnigraph get configmap omnigraph-cluster-config \
  -o jsonpath='{.data.cluster\.yaml}' | yq -r '.graphs | keys | .[]' \
  > /tmp/graph-ids.txt
wc -l /tmp/graph-ids.txt
```

Keep that file — every loop in the procedure reads it. It lives on your
workstation, and steps 2 and 4 each copy it into their workspace pod, which has
no ConfigMap mount of its own.

Then cross-check against what is actually in the bucket, which is not
necessarily the same set:

```shell
aws s3 ls s3://ol-data-witan-<env>/graphs/
```

Undeclared stores are not served and not migrated by `cluster apply`; decide
deliberately whether each one is dead (leave it, or clean it up separately)
rather than discovering it mid-migration. (CI's pre-rename `main.omni/` was one.
As of 2026-11-10 no root in CI, QA or Production has one.)

## The shape of the migration

The old store is never modified and never moved. Lance embeds absolute paths, so
a store cannot be relocated with `mv`/`cp` — only rebuilt via `export` →
`init`/`load`. That constraint drives the design:

**Rebuild under a new storage root, keeping every graph id identical.** Clients
address graphs by id (`WITAN_MEMORY_GRAPH=council`; witan-core's
`witan_core.graph_ids.code_graph_id()` for `code-<repo>`), never by storage path, so a new root is invisible to them.
The old root stays byte-for-byte intact, making rollback a config change rather
than a restore.

The root can be a **prefix inside the existing bucket** — `cluster validate`
accepts `storage: s3://ol-data-witan-ci/_fmt-drill`, verified 2026-08-05. So no
new bucket, no new IRSA policy (the existing grant is `<bucket-arn>/*`), and no
change to backups. Use `s3://ol-data-witan-<env>/fmt<N>` for new format `<N>`.

The alternative — rebuilding in place at the same paths — would require deleting
each old store first, leaving S3 object versioning as the only rollback. Do not
do that. Reassembling a Lance store from thousands of object versions is not a
recovery path anyone should be attempting under time pressure.

Repointing is a config change: **`omnigraph:storage_prefix`**. Unset (the
steady state) puts the graphs at the bucket root; set to `fmt5` they live at
`s3://ol-data-witan-<env>/fmt5`. Step 5 sets it, rollback sets it back to the
root it had before (see [Rollback](#rollback), which also needs
`storage_rollback_from`), and no code is edited during the outage.

It is a *prefix inside the managed bucket*, not a free-form URI, on purpose:
the bucket, its IAM policy and the IRSA grant are all keyed to the derived
name, so a full URI could aim the cluster at storage nothing has granted
access to — and that failure would land mid-migration. Keeping it inside the
bucket also means backups and versioning cover the new root for free. The
value is validated at `pulumi preview` time (single `[A-Za-z0-9._-]` segment,
no wrapping slashes), which is the only place it *can* be caught — see the
`cluster validate` note in step 4.

## Addressing: `--store`, not `--cluster`

The one thing most likely to waste your time. `--cluster <root> --graph <id>` is
for **maintenance** commands only (`optimize`, `repair`, `cleanup`, `cluster *`).
Data commands reject it:

```console
$ omnigraph snapshot --cluster s3://ol-data-witan-ci --graph council
Error: `snapshot` is a data command; --cluster addresses a cluster-scoped
command and does not apply.
```

`export`, `load`, `init`, and `snapshot` address a cluster graph by its store
URI, which is `<root>/graphs/<graph-id>.omni`:

```shell
omnigraph snapshot --store s3://ol-data-witan-ci/graphs/council.omni
```

The cluster's own state ledger lives at `<root>/__cluster/state.json`.

## The automated path (preferred)

Steps 2, 3, 4 and 6 below — baseline, export, rebuild, verify — run as a single
in-cluster Job. Use it. The manual procedure that follows is kept as the
reference for what the Job does, and as the fallback when something in the
middle needs picking apart by hand.

**Do step 1 first.** The Job takes its baseline and exports by reading the old
root directly, and it has no way to stop the server writing underneath it — a
snapshot taken while the Deployment is still serving is a baseline of a moving
target, and the export that follows can disagree with it. The tier has to be at
zero before the Job runs; arming is what puts it there.

Arming and running it is one apply:

```shell
cd src/ol_infrastructure/applications/omnigraph

# The image currently deployed — its binary is the only one that can still read
# the old root. `kubectl -n omnigraph get deploy/omnigraph-server \
#   -o jsonpath='{.spec.template.spec.containers[0].image}'`
pulumi config set omnigraph:migrate_from_image <OLD-image-ref> --stack <CI|QA|Production>
# Where the rebuild lands. Digits = the NEW internal-schema number.
# Rejected at preview unless it matches fmt<N>, so a typo cannot arm an outage
# for a Job that would refuse the root it was given.
pulumi config set omnigraph:migrate_to_prefix fmt<N> --stack <CI|QA|Production>

# A LOCAL run needs the image ref Concourse normally injects: without it the
# program raises `Either OMNIGRAPH_DOCKER_TAG or OMNIGRAPH_DOCKER_SHA must be
# set`, and with the wrong value the Job's main container runs the wrong
# binary. Use the NEW image's digest; `migrate_from_image` above stays the OLD
# one, and must be the FULL ECR ref, not a bare `sha256:...` — it is used
# verbatim as the initContainer's `image:`.
OMNIGRAPH_DOCKER_SHA=sha256:<NEW-image-digest> pulumi up --stack <CI|QA|Production>
kubectl -n omnigraph logs -f job/omnigraph-migrate-fmt<N>
```

Read the preview before accepting it. One apply does all of this, in order: the
two maintenance CronJobs are suspended, the Deployment goes to zero replicas,
and the Job is created behind both. It cannot start while maintenance is still
schedulable or the server is still serving. Then run the witan deploy so the
other two writers suspend and witan-server goes to zero (see **Before you
start**). The Job waits for them.

The apply returns as soon as the Job is created and does not wait for it to
finish (the Job carries `pulumi.com/skipAwait`). It has to: the stack
publishes `writers_frozen` only when the apply finishes, and the witan deploy
the Job is waiting on reads that output. So a failed migration does not fail
the apply. Follow the Job with `kubectl logs -f` and read its verdict.

Before the pre-flight, an initContainer copies `<old root>/__cluster` to
`s3://<bucket>/backups/pre-fmt<N>-<UTC timestamp>/__cluster/` and fails the Job
if that copied nothing. Its log line gives the exact destination:

```shell
kubectl -n omnigraph logs job/omnigraph-migrate-fmt<N> -c snapshot-cluster-state
```

**Arming is what scales the tier down, so there is nothing left to do by hand
and no reason to `--target`.** `data_tier.py` declares
`replicas=0 if migration_armed else 1`, so the scale-down and the scale-back-up
are both consequences of the config knob rather than separate manual steps.
Clearing `migrate_from_image` at cutover returns it to 1.

This was not always true, and the CI and QA cutovers on 2026-09-16 were run the
old way: `replicas=1` was unconditional, so a plain `pulumi up` scaled the tier
back up mid-migration, which is why those runs needed `pulumi up --target` on
just the migration ConfigMap, Job and the two CronJobs plus a manual
`kubectl scale`. If `data_tier.py` in the checkout you are reading declares a
bare `replicas=1`, you are on that older code: use the targeted procedure
instead, and read `git log` on this file for it.

The `cluster-apply` Job is not part of this either: while `migrate_from_image`
is set it is not created at all and nothing depends on it. On a format up to
9 (omnigraph 0.11) it is created again at cutover, once `storage_prefix` names
the new root, and converges the schemas against it. From format 14 (0.12 and
later) it is never created: a direct apply keeps the root's lock even when it
changes nothing, and the server would then be refused at boot. The server's
entrypoint applies instead, on every boot.

The Job's pre-flight is the backstop for the writer freeze. It is not a
substitute for reading **Before you start**.

**Two config knobs, and the distinction is the point.**
`migrate_to_prefix` is where the rebuild WRITES. `storage_prefix` is what the
cluster SERVES — setting it *is* the cutover, and it takes effect immediately
(`pulumi preview` shows `storage_uri` moving, the Deployment's config hash
rolling and both CronJobs following). Arming the migration on `storage_prefix`
would point the running server at an empty root before the rebuild had written
a row. The program refuses if both name the same prefix.

The Job runs one pod carrying **both** binaries: an initContainer on the old
image copies its `omnigraph` into a shared volume, and the main container runs
the new image. So every byte goes S3 → pod → S3, and the `kubectl exec`
transfer in steps 2–4 — the slowest part of the manual path, and the only step
that fails silently — does not happen at all.

It also **suspends `optimize` and `cleanup`** for the duration, because both
write directly to the store and scaling the Deployment to zero does not stop
them. Clearing `migrate_from_image` resumes them in the same `pulumi up`.

The rebuild runs in three steps, because 0.18 only serves a graph from a v5
ledger and only a fresh bootstrap writes one:

1. The old binary exports every graph's `main` (and only the old binary ever
   opens the old root). Each export is checked against the `snapshot` row
   counts and fingerprinted row by row before anything is written.
2. One direct `cluster apply` bootstraps the new root. It writes the v5
   ledger, creates each graph at `graphs/<id>.<ULID>.omni` and releases its
   admission lock. The policy it applies is rendered for the Job's own two
   actors only (`svc-witan-admin`, `svc-witan-ci`); the server's first boot on
   the new root renders the live membership and applies it.
3. A 0.18 `omnigraph-server` starts on 127.0.0.1 inside the pod with a bearer
   token minted for this run. Every graph is loaded through it
   (`POST /graphs/<id>/load/ndjson`, as the actor whose bundle grants `change`
   on `main`: `svc-witan-admin` for council, `svc-witan-ci` for the code
   graphs and the bridge), then indexed by a served `optimize` operation as
   `svc-witan-admin`. A direct `optimize --claim` is not an option: our
   bundles grant no actor `branch_claim` on `main`, and 0.18 denies it.

Neither the bootstrap nor a clean server stop leaves the root locked, and the
Job checks `cluster status` after each. A failed run leaves `fmt<N>` part-built
and the Job refuses a root that already has a ledger, so before re-creating
the Job, delete the prefix (`aws s3 rm --recursive
s3://ol-data-witan-<env>/fmt<N>/`, after checking `storage_prefix` does not
name it).

It verifies all of this before reporting success:

- per-table row counts match for every graph (a table the new schema added
  must be empty);
- every row of a 0.18 export of the new graph matches the old export's
  fingerprint for that row, so a row that loaded with a changed value fails;
- `omnigraph index status` shows every index `current` (`unsupported` is a
  schema fact and passes), and the served `optimize` deferred nothing;
- the BM25 stem pairs (`cluster`/`clusters`, `write`/`writes`,
  `migration`/`migrations`) rank the same council memories, which is the
  0.18 analyzer working on the new root;
- the storage format actually moved, to one version across every graph. A
  format that did not change means either the two images share one, so the
  outage bought nothing, or the wrong `migrate_from_image`.

The Job stops after verification. It does **not** cut over: that needs Pulumi
credentials a workload has no business holding, and writing the ConfigMap
instead would make it a second writer of a path Pulumi owns. On success it
prints the exact cutover commands — all four: `storage_prefix` and
`internal_schema_version` set together, `migrate_from_image` and
`migrate_to_prefix` cleared together, matching step 5 below — and writes the
verdict (per-graph, per-table before/after counts, the old and new formats, and
both binaries' versions) to
`s3://ol-data-witan-<env>/migrations/fmt<N>/verdict.json`. It writes it whether
or not verification passed, with `ok` as computed, so a failed run leaves its
evidence too. It overwrites that key with an `in_progress` marker before it
starts, so a re-run that dies early cannot leave an older `ok` verdict behind
for the cutover script to find.

The logs carry it twice: indented for `kubectl logs`, and as one compact line
after `MIGRATION_VERDICT_JSON`. Loki splits a multi-line record into one entry
per line and kept only the header of the Production fmt9 verdict, so the
marker line is the one to read once the pod is gone:

```shell
kubectl -n omnigraph logs job/omnigraph-migrate-fmt9 | grep MIGRATION_VERDICT_JSON
# after the pod is gone, in Loki:
#   {namespace="omnigraph"} |= "MIGRATION_VERDICT_JSON"
```

Open the cutover PR from the verdict instead of hand-editing step 5:

```shell
bin/omnigraph-cutover-pr --env QA \
  --verdict s3://ol-data-witan-qa/migrations/fmt9/verdict.json --dry-run
```

It refuses unless the verdict is `ok`, every graph landed on one format, the
verdict's roots are in that environment's bucket, and the stack config still
serves the verdict's old root with this migration armed. The old root has to be
named `fmt<N>`, with `internal_schema_version` set to that `N`, and the old
graphs' format has to sit between `N` and the target: a server since omnigraph
0.14 upgrades graphs in place, so an `fmt14` root can hold format 16 graphs. It
edits the four
config lines in a fresh clone of `main`, checks the diff touched only those
lines and that yamlfmt leaves the file unchanged, then prints the diff and the
PR body. Without `--dry-run` it pushes `omnigraph-cutover-<env>-fmt<N>` and
opens the PR through `bin/open-drift-pr`, as you (via `gh auth token`) unless
the `GITHUB_APP_*` variables are set. It never merges.

Then continue at **step 5** below (merging that PR is the config change), and
finish with step 7.

If the Job fails, it fails clean: the old root is untouched, the cluster still
serves it, and the exports are still on the pod. Read the logs before deleting
it — `ttlSecondsAfterFinished` keeps it for a week precisely so the evidence
outlives the run.

## Procedure (manual)

Set these first, **on your workstation** — steps 5, 6 and 7 use them there:

```shell
ENV=ci                                    # ci | qa | production
OLD_ROOT="s3://ol-data-witan-$ENV"
NEW_ROOT="$OLD_ROOT/fmt5"                 # digits = the NEW internal-schema number
```

`fmt5` is an example. **Substitute the real number** — `<` and `>` are legal in
S3 object keys, so a literal `fmt<N>` becomes a real prefix and the migration
silently rebuilds into the wrong place. The pod-shell blocks below re-set these
and guard against exactly that; the same guard is worth running here:

```shell
case "$NEW_ROOT" in
  *'<'*|*'>'*) echo "NEW_ROOT still has a placeholder — stop"; exit 1 ;;
esac
printf '%s\n' "$NEW_ROOT" | grep -qE '^s3://[a-z0-9.-]+/fmt[0-9]+$' \
  || { echo "NEW_ROOT malformed: $NEW_ROOT — stop"; exit 1; }
```

Each pod shell you open below needs the same three set again — a `kubectl exec`
shell inherits nothing from your workstation, and the steps that open one say so
where it matters.

All `omnigraph` work runs **in-cluster**, in a one-off pod on the
`omnigraph-server` ServiceAccount, which carries the bucket's IRSA grant — no
human AWS credentials, and it is the `svc-witan-admin` break-glass identity
(agent-kit ADR-0005 path (b)) rather than a side channel. There is no
`omnigraph` binary on your workstation, and after step 1 there is no running
server pod to `exec` into either, so each step below says which of the two
workspace pods it runs in. Commands starting with `kubectl` are the ones you
run locally.

> **The image ships `omnigraph`, `omnigraph-server`, its entrypoint, and a
> minimal `python3`** (`python3-minimal` + `python3-yaml`, there for the
> entrypoint's `render_groups.py` — and what the automated path's migration
> script runs on). There is no `aws` and no `curl`, so anything moving data in
> or out of a workspace pod goes through `kubectl exec`, not an S3 round trip —
> which is why steps 3 and 4 hand the exports across rather than staging them
> in the bucket. `aws` commands in this runbook run on your **workstation**.
>
> The upstream `modernrelay/omnigraph-server` image carries no `python3`; ours
> is built from `docker/omnigraph-server.Dockerfile` in agent-kit and does.

Two pods, because the migration spans two binaries: `omnigraph-migrate-old`
(step 2, baseline + export) and `omnigraph-migrate-new` (step 4, rebuild).
Both are cleaned up in step 7.

### 1. Take the graph out of the serving set

```shell
kubectl -n omnigraph scale deploy/omnigraph-server --replicas=0
kubectl -n omnigraph wait --for=delete pod \
  -l app.kubernetes.io/name=omnigraph-server --timeout=120s
```

Wait on the **pod being gone**, not on `rollout status`. The Deployment
reconciles to zero as soon as the old pod is marked for deletion — before
the old server has actually finished terminating — and until that process
exits it is still a writer against the old root. `rollout status` reports
the Deployment converged and would let you proceed with the server still
up, whether that gap turns out to be a second or the full grace period.

(Live-verified 2026-08-24, against CI: the image now logs `shutdown signal
received` on SIGTERM and the pod is typically gone within ~1s — a change
from when this note was written, when it took the full
`terminationGracePeriodSeconds` — see
`tk-halve-the-omnigraph-server-restart-outage-it-bur-13b26a`. That task
also considered lowering `terminationGracePeriodSeconds` below its 30s
default now that shutdown is typically fast, and deliberately did NOT: this
pod admits writes it expects to take up to 30s (the tool call's own
deadline — see the per-actor admission-cap comment in `data_tier.py`), so a
lower cap would let a routine restart SIGKILL a write the server had
already decided was safe to admit. `--timeout 120s` here is generous for
the same reason this step's advice stands regardless of the ~1s typical
case: shutdown speed is not something this procedure should depend on.)

Nothing may write to the old root from here until the migration completes or
rolls back. `optimize`/`cleanup` write directly to the store, bypassing the
server entirely, so scaling the Deployment to zero does **not** stop them.

The automated path suspends both when `migrate_from_image` is set. If you are
running the manual procedure, suspend them yourself — and note this is a real
exposure, not a formality: `optimize` rewrites Lance fragments, and a tick
landing between the step-3 export and the step-6 verification is a write to a
root this procedure has declared frozen.

```shell
kubectl -n omnigraph patch cronjob/omnigraph-optimize -p '{"spec":{"suspend":true}}'
kubectl -n omnigraph patch cronjob/omnigraph-cleanup  -p '{"spec":{"suspend":true}}'
kubectl -n omnigraph get jobs            # and confirm none is already mid-run
kubectl -n omnigraph get pods            # expect no omnigraph-server pod at all
```

> A hand-patched CronJob is reverted by the next `pulumi up` for anything at
> all, and a Production migration can span days. Prefer the config-driven
> suspension even if you are otherwise working through this manually — set
> `omnigraph:migrate_from_image` **and** `omnigraph:migrate_to_prefix` and the
> sweeps stay down until you clear them. Both, or the preview refuses: the two
> knobs are set together and cleared together. Note that arming this way also
> takes the Deployment to zero and skips the cluster-apply Job, which is what
> you want here anyway.

### 2. Start the OLD-image workspace pod

Step 1 scaled the Deployment to zero, so `kubectl exec deploy/omnigraph-server`
is gone with it and there is no `omnigraph` binary on your workstation. Steps 2
and 3 both need one, so start it here — a pod on the **currently-deployed**
image, which is the old binary that can still read the old root:

```shell
kubectl -n omnigraph run omnigraph-migrate-old --restart=Never \
  --image=<OLD-image-ref> \
  --overrides='{"apiVersion":"v1","spec":{"serviceAccountName":"omnigraph-server"}}' \
  --env=AWS_REGION=us-east-1 --command -- sleep 86400
kubectl -n omnigraph wait --for=condition=Ready pod/omnigraph-migrate-old --timeout=120s
kubectl -n omnigraph exec -i omnigraph-migrate-old -- sh -c 'cat > /tmp/graph-ids.txt' \
  < /tmp/graph-ids.txt
kubectl -n omnigraph exec -it omnigraph-migrate-old -- sh
```

Everything in steps 2 and 3 runs **inside this pod** unless it starts with
`kubectl`. Re-set the roots here — the pod shell inherits nothing — and
sanity-check the binary and its addressing before relying on either:

```shell
ENV=ci                                    # ci | qa | production
OLD_ROOT="s3://ol-data-witan-$ENV"
NEW_ROOT="$OLD_ROOT/fmt5"                 # real digits — see the guard in step 4
omnigraph version
omnigraph snapshot --store "$OLD_ROOT/graphs/council.omni" | head -3
```

Then record the baseline — per-table row counts for every graph. This is what
step 6 checks against, and it is the only thing that catches a load which
silently dropped a table:

```shell
for g in $(cat /tmp/graph-ids.txt); do
  echo "== $g"
  omnigraph snapshot --store "$OLD_ROOT/graphs/$g.omni" | grep -E 'entities=|internal_schema'
done | tee /tmp/baseline.txt
```

Copy it out so it survives the pod — from your workstation, in a second
terminal or after exiting the pod shell:

```shell
kubectl -n omnigraph exec omnigraph-migrate-old -- cat /tmp/baseline.txt \
  > /tmp/baseline.txt
```

### 3. Export every graph with the OLD binary

Still inside `omnigraph-migrate-old`:

```shell
mkdir -p /tmp/export
for g in $(cat /tmp/graph-ids.txt); do
  omnigraph export --store "$OLD_ROOT/graphs/$g.omni" > "/tmp/export/$g.jsonl"
  echo "$g: $(wc -l < /tmp/export/$g.jsonl) lines"
done
```

Then pull them onto your workstation, which is where step 4 pushes them from.
**The image has no `aws` or `curl`**, so the transfer goes through `kubectl`,
not an S3 round trip:

```shell
mkdir -p /tmp/export
for g in $(cat /tmp/graph-ids.txt); do
  kubectl -n omnigraph exec omnigraph-migrate-old -- \
    cat "/tmp/export/$g.jsonl" > "/tmp/export/$g.jsonl"
done
wc -l /tmp/export/*.jsonl
```

Keep that workstation copy until step 7 — it is the only artifact that survives
both pods being deleted. A failure anywhere in this step is a clean stop:
nothing has been written, so scale the Deployment back to 1 and investigate.

### 4. Rebuild at the new root with the NEW binary

> Rehearsed against CI on 2026-08-05 with synthetic rows: `cluster import` →
> `cluster apply` → `load --mode merge` → step 6's verification, on a scratch
> prefix. Row counts round-tripped exactly. What that drill could **not**
> cover is the version gate itself — both pods ran the same binary, because no
> format-bumping image exists yet. Expect the gate's behaviour, and only the
> gate's behaviour, to be new on the day.

This step needs the **new** binary, so it runs in a second pod. Do **all** of
the workstation-side setup first, in one go, and only then open the pod shell —
the rest of the step never leaves it. Interleaving the two is how `$NEW_ROOT`
ends up unset at the moment `sed` uses it.

The image carries the three schema files but **not** `cluster.yaml` — that
exists only inside the *server* pod, where the ConfigMap is mounted over the
same directory. A `kubectl run` pod has no such mount, so the config, the graph
list and the exports all get pushed in from here:

```shell
kubectl -n omnigraph run omnigraph-migrate-new --restart=Never \
  --image=<NEW-image-ref> \
  --overrides='{"apiVersion":"v1","spec":{"serviceAccountName":"omnigraph-server"}}' \
  --env=AWS_REGION=us-east-1 --command -- sleep 86400
kubectl -n omnigraph wait --for=condition=Ready pod/omnigraph-migrate-new --timeout=180s

# graph list
kubectl -n omnigraph exec -i omnigraph-migrate-new -- sh -c 'cat > /tmp/graph-ids.txt' \
  < /tmp/graph-ids.txt

# exports
kubectl -n omnigraph exec omnigraph-migrate-new -- mkdir -p /tmp/export
for g in $(cat /tmp/graph-ids.txt); do
  kubectl -n omnigraph exec -i omnigraph-migrate-new -- \
    sh -c "cat > /tmp/export/$g.jsonl" < "/tmp/export/$g.jsonl"
done

# schemas from the image + cluster.yaml from the ConfigMap
kubectl -n omnigraph exec omnigraph-migrate-new -- \
  sh -c 'mkdir -p /tmp/rebuild && cp /etc/omnigraph/cluster/*.pg /tmp/rebuild/'
kubectl -n omnigraph get configmap omnigraph-cluster-config \
  -o jsonpath='{.data.cluster\.yaml}' \
  | kubectl -n omnigraph exec -i omnigraph-migrate-new -- \
      sh -c 'cat > /tmp/rebuild/cluster.yaml'
```

Now open the shell. **Everything from here to the end of step 4 runs inside
it** — if you do leave, re-set the three roots before doing anything else:

```shell
kubectl -n omnigraph exec -it omnigraph-migrate-new -- sh
```

```shell
ENV=ci                                    # ci | qa | production
OLD_ROOT="s3://ol-data-witan-$ENV"
NEW_ROOT="$OLD_ROOT/fmt5"                 # <-- real digits, not fmt<N>

# Reject an unsubstituted placeholder and a malformed root. `<`/`>` are legal
# in S3 keys, so `fmt<N>` would happily become a real prefix.
case "$NEW_ROOT" in
  *'<'*|*'>'*) echo "NEW_ROOT still has a placeholder — stop"; exit 1 ;;
esac
printf '%s\n' "$NEW_ROOT" | grep -qE '^s3://[a-z0-9.-]+/fmt[0-9]+$' \
  || { echo "NEW_ROOT malformed: $NEW_ROOT — stop"; exit 1; }

omnigraph version        # must show the NEW internal-schema number
```

> The pod's `/bin/sh` is **dash**, not bash — `[[ ... =~ ... ]]` fails with
> `[[: not found`. Every guard in this runbook is POSIX `case`/`grep` for that
> reason; keep it that way if you add more.

Repoint `storage:` with `sed` — there is no `vi`, `vim`, `nano`, or `ed` in the
image, and no `busybox` to fall back on:

```shell
sed -i "s|^storage: .*|storage: $NEW_ROOT|" /tmp/rebuild/cluster.yaml

# storage: must name the new root. An EMPTY value here is the dangerous case.
grep '^storage:' /tmp/rebuild/cluster.yaml
grep -q "^storage: $NEW_ROOT\$" /tmp/rebuild/cluster.yaml \
  && echo "storage repointed OK" || echo "WRONG — do not continue"

grep -c 'schema:' /tmp/rebuild/cluster.yaml    # graph count must be unchanged
omnigraph cluster validate --config /tmp/rebuild
```

> **`cluster validate` does not catch an empty `storage:`.** A cluster.yaml
> with a blank storage value validates clean —
> `cluster config valid: 2 resource(s), 1 dependency edge(s)` — verified
> 2026-08-05. So if `$NEW_ROOT` were unset when `sed` ran, the blanked config
> would sail through validation and `cluster apply` would build the
> graphs somewhere other than the intended S3 root, with `load` then reporting
> success. That is why the `grep -q` above exists: validation is not the guard
> here.

What validation *does* catch is an unresolvable `schema:` reference and
structural damage. It reports `N resource(s), M dependency edge(s)` — two
resources and one edge per declared graph, so 16 graphs give
`32 resource(s), 16 dependency edge(s)`. A count that does not match the graph
list means the `sed` ate more than the storage line.

Every write from here on keeps the new root's lock after it exits (omnigraph
0.12 and later), and the next write is refused with `state_lock_held` until
that exact lock id is released. `cluster apply` prints
`Admission lock: <id>` and `load` and `optimize` print
`cluster admission retained: ... lock_id=<id>`, all on stderr. Define this once
in the pod shell and run every write through it:

```shell
write() {  # run one direct write, then release the lock it reports
  "$@" 2> /tmp/step.err; rc=$?; cat /tmp/step.err >&2
  [ $rc -eq 0 ] || return $rc
  id=$(grep -oE '(Admission lock: |lock_id=)[0-9A-Z]{26}' /tmp/step.err \
    | grep -oE '[0-9A-Z]{26}$')
  omnigraph cluster force-unlock --config /tmp/rebuild "$id" >&2
}
```

A write that fails keeps its lock, on purpose: 0.13 reports a failed load's
effects as unknown, and a locked root cannot be served by accident.

Now create the new root's state ledger and graphs:

```shell
write omnigraph cluster apply --config /tmp/rebuild --as svc-witan-admin
```

> **There is no `cluster import` step any more.** Through 0.11 a fresh root
> needed `cluster import` before its first `apply`. 0.12 removed the command,
> and a direct apply on an empty root writes `__cluster` itself.

Expect apply to end `"converged": true`. Then load each export:

```shell
for g in $(cat /tmp/graph-ids.txt); do
  write omnigraph load --store "$NEW_ROOT/graphs/$g.omni" \
    --data "/tmp/export/$g.jsonl" --mode merge --yes || break
done
```

One `load` is capped per table at 8,192 rows and, from 0.13, 32 MiB of parsed
rows (`resource limit exceeded for keyed ...`). A graph over either has to be
split into several loads, every node row before any edge row. The Job does
this (`chunk_export`); by hand it is the reason to use the Job.

`--mode merge` into a freshly-created empty graph is equivalent to a full load
and is the safe choice — `overwrite` is destructive and buys nothing here.
`--yes` is required because a non-local destructive write refuses without a TTY.

Then build the indexes. **`load` creates none**: from omnigraph 0.11 every write
path defers index builds, and `optimize` is the only command that creates them.
A rebuilt root without this serves correct results, but every traversal on a
large enough edge table falls back to a full edge scan per hop. That is what
Production's council did after the 2026-09-16 fmt9 cutover, logging
`indexed traversal falls back to a full edge scan ... edge=WorksOn
key_col="__src" reason=no BTREE index on '__src'` about 1.6 times a minute.
The nightly `omnigraph-optimize` CronJob would eventually build them, but it is
suspended for the migration and its next tick can be most of a day away.

```shell
for g in $(cat /tmp/graph-ids.txt); do
  echo "== $g"
  out=$(write omnigraph optimize --store "$NEW_ROOT/graphs/$g.omni" --json) \
    || { echo "!!! optimize FAILED for $g: do not cut over"; break; }
  printf '%s\n' "$out" | grep -A3 '"pending_indexes": \[$'
done

# The server refuses to boot on a locked root. This must not say `lock: held`.
omnigraph cluster status --config /tmp/rebuild
```

Optimize's exit status is checked before its output is filtered. Piped straight
into `grep`, a failed optimize and one with nothing deferred both print nothing.
Every edge table gets BTREEs on `__id`, `__src` and `__dst`, and node tables get
their declared indexes. A graph whose header is followed by nothing had no
deferred work; any output is a `pending_indexes` entry, which lists what it deferred
(a vector property with no vectors yet, full-text coverage needing
`rebuild-full-text-indexes`). Neither blocks the cutover. No `--as`: `optimize`
is a direct command and rejects it (see `maintenance.py`).

### 5. Repoint the cluster and deploy the new image

Set the prefix — the same one `$NEW_ROOT` names, without the `s3://<bucket>/`
— **and** `internal_schema_version` alongside it, to the same digits:

```shell
cd src/ol_infrastructure/applications/omnigraph
pulumi config set omnigraph:storage_prefix fmt5 --stack <CI|QA|Production>
pulumi config set omnigraph:internal_schema_version 5 --stack <CI|QA|Production>
```

★ **Check the commit reached `origin/main`, and check it by reading the remote
— not by the push's exit code.** A pre-commit hook (`yamlfmt`) can modify the
stack file and abort the commit while `git push HEAD:main` still reports
success, because it pushed the unchanged head. That leaves the old prefix on
main with the new format live, which is the outage described above waiting for
the next pipeline deploy. Also read the diff before committing: `pulumi config
set` rewrites the value as a quoted string and re-indents unrelated blocks.

```shell
git show origin/main:src/ol_infrastructure/applications/omnigraph/Pulumi.<env>.yaml \
  | grep -E 'storage_prefix|internal_schema_version'
```

Both are required, both a `pulumi preview` fails loudly on if missing or if
they disagree (`storage.py::validate_internal_schema_version`) — a leftover
`internal_schema_version` from the LAST migration, forgotten while
`storage_prefix` moves to this one, is exactly the drift this exists to
catch before it reaches the cluster as a crash-looping server rather than a
preview failure. It is a self-consistency check between two committed config
values, and it is still not a substitute for `check_format_moved`'s verdict
above or for following this runbook's ordering. It does not read the live
store's own `internal_schema_version`.

The DEPLOYING IMAGE is checked separately, by
`storage.py::validate_image_internal_schema` against the
`edu.mit.ol.omnigraph.internal-schema` label agent-kit stamps onto it
(agent-kit#358). While the migration is armed that comparison is against
`migrate_to_prefix`, since the image and the served root are supposed to
disagree during the rebuild; once the knobs clear it is against
`internal_schema_version`, so a cutover committing the wrong digits fails the
preview rather than the pod. An image carrying no readable label, which is
every image built before agent-kit#358, warns and skips rather than blocking
— that is what keeps a rollback deployable.

**Took the automated path?** Clear the migration knobs in this SAME config
change, not later at step 7:

```shell
pulumi config rm omnigraph:migrate_from_image --stack <CI|QA|Production>
pulumi config rm omnigraph:migrate_to_prefix --stack <CI|QA|Production>
```

Not optional, and not just tidiness: `__main__.py`'s
`if MIGRATE_TO_PREFIX == STORAGE_PREFIX` guard refuses the preview outright
once `storage_prefix` above is set to the same value the Job's
`migrate_to_prefix` is still armed with — "the cluster is already serving
the root this migration would rebuild into." Its own error message says to
clear both together; this is that advice. `migrate_storage_format.py`'s
own success output prints all four commands as one block for exactly this
reason. Clearing `migrate_from_image` also un-suspends the `optimize` and
`cleanup` CronJobs in this same `pulumi up`, earlier than step 7 describes
below — safe, since suspension was never gated on step 6's verification,
only on `migrate_from_image` being set. That holds up to format 9. Setting
`internal_schema_version` to 14 deletes both and creates the
`omnigraph-maintenance` stop window in their place: see step 7.

(The manual procedure never sets these two knobs at all, so this step does
not apply if you did not take the automated path — `pulumi config rm` on an
already-unset key is a no-op either way.)

A malformed `storage_prefix` value fails the preview rather than deploying:
wrapping slashes and anything outside a single `[A-Za-z0-9._-]` segment are
rejected, which includes an unsubstituted `fmt<N>`. That check lives here
because it cannot live downstream — `cluster validate` accepts any storage
string, empty ones included.

Confirm the generated config before applying:

```shell
pulumi preview --stack <CI|QA|Production> --diff | grep -E '^\s*[-+]?\s*storage:'
```

Expect a `-`/`+` pair showing the old root replaced by the new one. **Empty
output means the edit did not take** — the ConfigMap is unchanged and the deploy
will no-op back onto the old root. Stop and fix the edit rather than applying.

If the diff is hard to read (the ConfigMap `data` renders as one blob), fall
back to the generated value itself:

```shell
pulumi preview --stack <CI|QA|Production> --json \
  | jq -r '.steps[]?.newState?.inputs?.data?["cluster.yaml"] // empty' \
  | grep '^storage:'
```

Then let the paused pipeline's deploy job for this environment run (or
`pulumi up` directly with `OMNIGRAPH_DOCKER_SHA` set to the new digest).

The deploy regenerates cluster.yaml against the new root and starts the
Deployment on the rebuilt graphs. The pod-template config hash changes with
cluster.yaml, so the restart happens on its own. With `internal_schema_version`
at 14 or later the same apply creates the `omnigraph-unlock` Lease and the
server's Role on it, and the entrypoint runs the `cluster apply` itself before
serving (a no-op for the graphs, since step 4 already converged that root, and
the point at which policy group membership is rendered from the live token
map). Up to format 9 a `cluster apply` Job does that ahead of the Deployment.

### 6. Verify before releasing the outage

A graph that opens cleanly while missing half its rows looks perfectly healthy
to `/healthz`, so the row-count diff — every graph, not a spot check — is the
check that matters. From your workstation, with the server back up:

```shell
kubectl -n omnigraph exec deploy/omnigraph-server -- omnigraph version

for g in $(cat /tmp/graph-ids.txt); do
  echo "== $g"
  kubectl -n omnigraph exec deploy/omnigraph-server -- \
    omnigraph snapshot --store "$NEW_ROOT/graphs/$g.omni" \
    | grep -E 'entities=|internal_schema'
done | tee /tmp/after.txt
```

`snapshot` prints per-table counts as `entities=N` from omnigraph 0.9 onward.
`rows=` was the 0.8 spelling and matches nothing now, so a baseline taken with
it is silently empty and the diff below passes against nothing.

Two comparisons against the step 2 baseline, and they expect **opposite**
answers — which is why this is not one plain `diff`:

```shell
# 1. Row counts must be identical. Empty output = pass.
diff <(grep -E '^==|entities=' /tmp/baseline.txt) \
     <(grep -E '^==|entities=' /tmp/after.txt) && echo "row counts match"

# 2. The format version must have MOVED, uniformly, on every graph.
grep internal_schema /tmp/after.txt | sort -u
```

The second must print exactly one line, carrying the new binary's
`internal-schema` number. More than one line means some graph did not get
rebuilt; the old number means you are still serving the old root — go back to
step 5 and check the `pulumi preview --diff`.

Neither comparison looks at indexes, and a root with every index missing passes
both. Confirm step 4's `optimize` ran for every graph: the automated Job logs
`$ omnigraph optimize --store ...` once per graph, and the manual loop printed
one line per graph. Then, once real traffic has hit the server, check for the
symptom:

```shell
kubectl -n omnigraph logs deploy/omnigraph-server --since=30m \
  | grep -c 'falls back to a full edge scan'
```

Expect `0`. Treat it as a smoke check, not proof: the warning fires only when
the planner picks an indexed traversal, which it does on a large edge table
(Production's council) and may never do on a small one. A non-zero count with
`reason=no BTREE index` means indexes are missing; see Troubleshooting.

Finish by exercising a real client path (a `recall`, a `task_ready`) rather
than trusting probes.

### 7. Clean up, then retire the old root

Delete the workspace pods once verification passes — they hold an idle
`sleep 86400` on the `omnigraph-server` ServiceAccount, and leaving them around
is a stray identity with write access to the bucket:

```shell
kubectl -n omnigraph delete pod omnigraph-migrate-old omnigraph-migrate-new --ignore-not-found
```

**Confirm the maintenance sweeps resumed.** If you took the automated path
and cleared `migrate_from_image`/`migrate_to_prefix` at step 5 as instructed
there, this already happened — check rather than repeat:

```shell
kubectl -n omnigraph get cronjob    # SUSPEND must read False for both
```

If either still reads `True` — the automated-path clearing at step 5 was
skipped, or this is the manual path, where nothing suspended them in the
first place but they are worth confirming regardless — clear the migration
config now, which removes the Job and un-suspends both in one `pulumi up`:

```shell
pulumi config rm omnigraph:migrate_from_image --stack <CI|QA|Production>
pulumi config rm omnigraph:migrate_to_prefix  --stack <CI|QA|Production>
pulumi up --stack <CI|QA|Production>
kubectl -n omnigraph get cronjob    # SUSPEND must read False for both
```

Then run the witan deploy for the same environment, which reads
`writers_frozen: false` and un-suspends the other two:

```shell
kubectl -n witan get cronjob        # SUSPEND must read False for both
```

Left suspended, the first symptom is fragment bloat degrading query latency
weeks later, and a shared code graph that stops following its default branch,
with nothing pointing back at the migration that caused either. If you
suspended by hand instead, un-patch by hand.

**From `internal_schema_version` 14, `omnigraph-optimize` and
`omnigraph-cleanup` no longer exist.** Both write directly to the store, and
beside a serving 0.12+ server every run is refused with `state_lock_held`.
The cutover `pulumi up` deletes them and creates `omnigraph-maintenance`,
which stops the server for a nightly window
([store maintenance runbook](omnigraph-store-maintenance-runbook.md)). It has
to read `False` like the two witan CronJobs. Do not run `optimize` or
`cleanup` by hand on this format: a run that starts while the server is down
leaves a `graph_operation` lock that the server's entrypoint refuses at boot.

The old root itself waits. **Not the same day** — leave `$OLD_ROOT/graphs/`
untouched through at least one full soak (a week for Production), because it is
the only fast rollback. Delete it, and the workstation copy of the exports in
`/tmp/export/`, only after the next environment has migrated successfully too.

## Rollback

Before step 5 nothing is committed to roll back, but on the automated path the
way back up is the config, not `kubectl`:

```shell
pulumi config rm omnigraph:migrate_from_image --stack <CI|QA|Production>
pulumi config rm omnigraph:migrate_to_prefix --stack <CI|QA|Production>
```

Both, and in the same change: `__main__.py` refuses a preview with
`migrate_to_prefix` set and `migrate_from_image` cleared, because that state
brings the tier up while pointing the image format check at the rebuild target
instead of the served root. Clearing `migrate_from_image` is what returns the
Deployment to one replica, resumes both sweeps and restores the cluster-apply
Job, so a `kubectl scale --replicas=1` is undone by the next apply.

★ **Pin that apply to the OLD digest.** Arming did not only scale the tier
down, it also moved the Deployment's pod template to the new image. Clearing
the knobs brings the tier back up, so an apply carrying the NEW digest starts a
new-format binary against the old root. That is the failure the migration
exists to avoid, reached by rolling back:

```shell
OMNIGRAPH_DOCKER_SHA=sha256:<OLD-image-digest> pulumi up --stack <CI|QA|Production>
```

With a labelled image the storage-format check refuses that apply at preview;
with an image predating the label it warns and skips, so do not lean on it.

On the manual path, where no config was armed, scaling to 1 is the way back.

After step 5, edit the stack file (not `pulumi config set`, which rewrites
unrelated keys) to put back the root and format you are returning to, and name
the root you are leaving:

```yaml
  omnigraph:storage_prefix: fmt<OLD>
  omnigraph:internal_schema_version: <OLD>
  omnigraph:storage_rollback_from: fmt<NEW>
```

All three in one change. `validate_internal_schema_version` requires the first
two to agree. `validate_storage_prefix_progression` refuses any deploy that
moves `storage_prefix` to an older format than the stack last deployed, which
is what stops a stale ref from undoing a cutover (QA, 2026-09-16), and
`storage_rollback_from` is the only way past it. It has to name the root being
left. If the old root is the bucket root, remove `storage_prefix` and
`internal_schema_version` instead of setting them.

Then redeploy with `OMNIGRAPH_DOCKER_SHA` pinned to the **old** image digest.
Confirm with the same `pulumi preview --diff` check that `storage:` is back to
the derived root before applying.

The old root was never written to, so this is a revert, not a restore. Writes
that landed on the new root after step 5 are lost — which is the real reason
step 6 happens before you tell anyone the service is back.

Once the rollback has deployed, remove `storage_rollback_from`. Every preview
after that refuses while it is still set, because roots are always named
`fmt<N>`: left in place, it would start permitting stale refs again the next
time the environment is cut over to that same root.

## Troubleshooting

**The rollout fails on the version gate and you have not migrated.** Expected —
this is the failure this runbook exists for, and the store is undamaged. Pause
the pipeline so the image stops promoting, redeploy the old digest to restore
service, then schedule the migration.

**A write on the new root fails with `state_lock_held`.** The root
(`<root>/__cluster/lock.json`) is locked. From 0.12 that is the normal state
after any direct write, and step 4's `write` helper releases each lock as it
goes, so this means an earlier write was run without it or failed. Only this
procedure writes to the new root before the cutover, so once the command that
took the lock has exited it is safe to clear. The lock id comes from
`cluster status` or from the `state_lock_held` diagnostic, and is a required
argument:

```shell
omnigraph cluster status --config /tmp/rebuild
omnigraph cluster force-unlock --config /tmp/rebuild <LOCK_ID>
```

Do not do this on a root a server is serving or has served. That handoff
belongs to the server's entrypoint.

**A `code-<repo>` graph is missing after the rebuild.** Its id is derived by
`code_graph_id()`, which `cluster_config.py` imports from agent-kit's
`witan_core.graph_ids`. Enumerating from `managed_repos` instead of from the live cluster.yaml
will drop any repo whose normalization you got wrong. Re-check against the
ConfigMap listing in *What gets rebuilt*.

**Row counts do not match.** Do not release the outage. The exports are in
`/tmp/export/` on your workstation and the old root is intact — roll back and
reconcile offline. A partial load is the one outcome worse than a failed one,
because it looks like success.

**Traversals log `falls back to a full edge scan ... reason=no BTREE index`
after cutover.** The rebuilt root was never optimized, so it has no edge
BTREEs. Results are correct and only latency suffers, so this does not need
a rollback. Up to format 9, `optimize` is safe against a serving fleet
([store maintenance runbook](omnigraph-store-maintenance-runbook.md)); run
the CronJob now instead of waiting for its nightly tick:

```shell
kubectl -n omnigraph create job --from=cronjob/omnigraph-optimize optimize-after-cutover
kubectl -n omnigraph logs -f job/optimize-after-cutover
```

On format 14 `optimize` needs the server stopped. Either wait for the 03:20
UTC window, or accept the outage and run it now:

```shell
kubectl -n omnigraph create job --from=cronjob/omnigraph-maintenance maintenance-after-cutover
kubectl -n omnigraph logs -f job/maintenance-after-cutover
```

A different `reason`, such as `a fragment is missing physical_rows` or
uncovered fragments, means the indexes exist but writes since the last optimize
are not covered yet. The nightly run handles that.

## Not needed for

- an ordinary image bump at the same format — `Recreate` handles it;
- a **schema** change (adding a field to `schema.pg`) — the pre-deploy
  `cluster apply` Job converges those on every deploy;
- adding a managed repo — a cluster.yaml change the same Job handles.

## References

- [ADR-0009](adr/0009-deploy-witan-as-shared-multi-tenant-mcp-service.md) — the
  two-tier deployment this operates on; see its storage-format addendum.
- `src/ol_infrastructure/applications/omnigraph/data_tier.py` — the Deployment,
  `Recreate` strategy, cluster.yaml generation, and `cluster apply` Job.
- `src/ol_infrastructure/applications/omnigraph/storage_migration.py` — the
  migration Job, its initContainer, and why it stops short of the cutover.
- `src/ol_infrastructure/applications/omnigraph/scripts/migrate_storage_format.py`
  — what the Job actually runs: baseline, export, rebuild, verify.
- `src/ol_infrastructure/applications/omnigraph/maintenance.py` — the two
  sweeps and the `suspend` flag a migration sets.
- `src/ol_concourse/pipelines/infrastructure/omnigraph/pipeline.py` — the
  build-and-promote chain to pause.
- [witan token sync runbook](witan-token-sync-runbook.md) — the other
  operational path that restarts this Deployment.
