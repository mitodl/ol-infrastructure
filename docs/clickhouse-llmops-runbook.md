# ClickHouse LLMOps Runbook

This runbook covers operational procedures for the multi-tenant ClickHouse cluster
deployed on the data EKS cluster for LLMOps tooling (TensorZero, Opik).

**Architecture summary:** See [ADR-0007](adr/0007-clickhouse-llmops-multi-tenant.md)

**Pulumi stacks:**
- `infrastructure.aws.eks.data.<env>` — EKS cluster, namespaces, io-optimized node group
- `substructure.aws.eks.data.<env>` — Altinity operator, NVMe setup, local-path-provisioner
- `substructure.vault.static_mounts.operations.<env>` — Vault KV mount (`secret-clickhouse`)
- `applications.clickhouse.<env>` — S3 bucket, IRSA, Keeper, ClickHouseInstallation

---

## Table of Contents

1. [Initial Cluster Setup](#initial-cluster-setup)
2. [Adding a New LLMOps Tenant](#adding-a-new-llmops-tenant)
3. [Rotating Credentials](#rotating-credentials)
4. [Tiered Storage and the Opik v2 Cutover](#tiered-storage-and-the-opik-v2-cutover)
5. [Scaling the Cluster](#scaling-the-cluster)
6. [Monitoring and Alerting](#monitoring-and-alerting)
7. [Backup and Restore](#backup-and-restore)
8. [Upgrade Canary (QA)](#upgrade-canary-qa)
9. [Troubleshooting](#troubleshooting)
10. [Useful Commands](#useful-commands)

---

## Initial Cluster Setup

After deploying the Pulumi stacks, the per-tool databases must be created manually
(there is no ClickHouse Pulumi provider for DDL).

```bash
# Port-forward to the ClickHouse HTTP port
kubectl port-forward -n clickhouse svc/clickhouse 8123:8123 &

# Get admin password from Vault
ADMIN_PASSWORD=$(vault kv get -field=admin secret-clickhouse/credentials)

# Create per-tool databases
curl -s "http://localhost:8123/?user=admin&password=$ADMIN_PASSWORD" \
  --data "CREATE DATABASE IF NOT EXISTS tensorzero_db"
curl -s "http://localhost:8123/?user=admin&password=$ADMIN_PASSWORD" \
  --data "CREATE DATABASE IF NOT EXISTS opik_db"

# Verify
curl -s "http://localhost:8123/?user=admin&password=$ADMIN_PASSWORD" \
  --data "SHOW DATABASES"
```

---

## Adding a New LLMOps Tenant

To onboard a new tool (e.g., `langfuse`):

### 1. Update the Vault KV secret and users.xml template

Edit `src/ol_infrastructure/applications/clickhouse/__main__.py`:

a. Add the password config read:
```python
langfuse_password = clickhouse_config.get_secret("langfuse_password") or Output.secret(
    "changeme"
)
```

b. Add to the `vault.kv.SecretV2` data_json:
```python
.apply(json.dumps)  # add langfuse=langfuse_password to the Output.all()
```

c. Add the user block to the operator-native `ch_users` map:
```python
"langfuse/password_sha256_hex": _secret_ref("langfuse_sha256"),
"langfuse/profile": "llmops_profile",
"langfuse/quota": "llmops_quota",
"langfuse/networks/ip": ["::/0", "0.0.0.0/0"],
"langfuse/grants/query": [
    "GRANT ALL ON langfuse_db.*",
],
```

Prefer explicit `grants/query` entries over the legacy `allow_databases/database`
whitelist. `allow_databases` restricts the user's RBAC grants to *only* the listed
application databases, which denies access to any `system.*` table. If the tool
queries `system.parts` (or other system tables) — as opik does for storage
metrics — add a targeted `"GRANT SELECT ON system.parts"` rather than exposing the
whole `system` database, so cross-tenant isolation (e.g. `system.query_log`) is
preserved.

d. Add `"langfuse"` to the `LLMOPS_NAMESPACES` list for NetworkPolicy.

### 2. Set the password in each environment

```bash
cd src/ol_infrastructure/applications/clickhouse/
pulumi stack select applications.clickhouse.Production
pulumi config set --secret clickhouse:langfuse_password <generated-password>
```

### 3. Deploy

```bash
pulumi up
```

### 4. Create the database

```bash
kubectl port-forward -n clickhouse svc/clickhouse 8123:8123
ADMIN_PASSWORD=$(vault kv get -field=admin secret-clickhouse/credentials)
curl -s "http://localhost:8123/?user=admin&password=$ADMIN_PASSWORD" \
  --data "CREATE DATABASE IF NOT EXISTS langfuse_db"
```

---

## Rotating Credentials

### Rotate a per-tool password

```bash
# Generate a new password
NEW_PASS=$(openssl rand -base64 32)

# Set in Pulumi config (all environments)
for env in CI QA Production; do
  cd src/ol_infrastructure/applications/clickhouse/
  pulumi stack select applications.clickhouse.$env
  pulumi config set --secret clickhouse:tensorzero_password "$NEW_PASS"
done

# Deploy — VSO will sync the new users.xml within the refresh_after window (1h)
pulumi up

# Force immediate VSO sync if needed
kubectl annotate vaultstaticsecret -n clickhouse clickhouse-users-config \
  vault.hashicorp.com/requestedAt="$(date -u +%Y-%m-%dT%H:%M:%SZ)" --overwrite
```

### Rotate the admin password

Same process but for `clickhouse:admin_password`. The admin password change takes
effect when ClickHouse reloads the users.xml (happens automatically within ~60s
of VSO syncing the new secret).

### Vault's ClickHouse mount (`vault_admin`)

`clickhouse:vault_database_enabled` adds the `database-clickhouse` mount and the
`vault_admin` user it logs in as. Each replica reads `vault_admin`'s hash from
an environment variable (`secretKeyRef` on the `vault_admin_double_sha1` key of
the `clickhouse-users` Secret), so a replica sees a new hash only when it
restarts, and a replica that restarts before VSO has written the key fails
with `CreateContainerConfigError`. Pulumi can't wait for VSO, so each change
below is staged by hand.

Turning it on:

1. `pulumi config set --secret clickhouse:vault_admin_password "$(openssl rand -hex 32)"`
   (alphanumeric: it sits in a Go MySQL DSN) and
   `pulumi config set clickhouse:vault_database_enabled true`.
2. Apply only the KV write and the `clickhouse-users-config` VaultStaticSecret
   under `clickhouse-users-secret-<env>`, with a `pulumi up --target` for each
   (`pulumi stack --show-urns` lists them; the KV write is
   `clickhouse-vault-kv-secrets-<env>`).
3. Confirm the key landed:
   `kubectl -n clickhouse get secret clickhouse-users -o jsonpath='{.data.vault_admin_double_sha1}'`
   prints a non-empty value.
4. `pulumi up`. The operator restarts every replica once.
5. `vault write -f database-clickhouse/reset/clickhouse`, then issue and revoke
   a test credential (step 7 of [Before the window](#before-the-window)).

Rotating `vault_admin`'s password, outside a cutover window, since Vault can
neither issue nor revoke between steps 2 and 4:

1. `pulumi config set --secret clickhouse:vault_admin_password "$(openssl rand -hex 32)"`.
2. `pulumi up`. This writes the new hash to KV and the new password to Vault's
   connection config, but the pod template does not change, so no replica
   restarts.
3. Force a VSO sync (the `kubectl annotate` under
   [Rotate a per-tool password](#rotate-a-per-tool-password)) and confirm
   `vault_admin_double_sha1` in `clickhouse-users` changed.
4. Delete each `chi-clickhouse-default-0-<n>-0` pod in turn, waiting for it to
   be Ready before the next.
5. `vault write -f database-clickhouse/reset/clickhouse` and issue and revoke a
   test credential.

Don't use `vault write -f database-clickhouse/rotate-root/clickhouse`: ALTER
USER can't change a users.xml user.

Turning it off: setting `vault_database_enabled` to false deletes the mount's
connection config before the mount, so Vault can't drop the users its
outstanding leases created. Revoke them first:

```bash
vault lease revoke -prefix database-clickhouse/creds/
```

then confirm no issued user is left on any replica (issued names start with
`v-`) before applying:

```sql
SELECT hostName(), name FROM clusterAllReplicas('default', system.users)
WHERE name LIKE 'v-%';
```

The apply removes `vault_admin` and its environment variable, which restarts
every replica once.

### The `default` cluster secret

`clickhouse:cluster_secret_enabled` gives the `default` cluster a shared secret,
so `cluster()` and `clusterAllReplicas()` run on the other replicas as the user
who started the query instead of as the passwordless `default` user. The value,
`clickhouse:cluster_secret`, reaches each replica as
`CLICKHOUSE_INTERNODE_CLUSTER_SECRET` from the `cluster_secret` key of the
`clickhouse-interserver-credentials` Secret. As with `vault_admin`, a replica
reads it only when it restarts, and one that restarts before VSO has written the
key fails with `CreateContainerConfigError`. A peer accepts any user once the
secret checks out, so treat the value like the admin password.

Turning it on:

1. `pulumi config set --secret clickhouse:cluster_secret` with 48 random
   alphanumerics on stdin, and `pulumi config set clickhouse:cluster_secret_enabled true`.
2. Apply only the KV write (`clickhouse-vault-kv-secrets-<env>`) and the
   `clickhouse-interserver-credentials` VaultStaticSecret, with a
   `pulumi up --target` for each (`pulumi stack --show-urns` lists them).
3. Confirm the key landed:
   `kubectl -n clickhouse get secret clickhouse-interserver-credentials -o jsonpath='{.data.cluster_secret}'`
   prints a non-empty value.
4. `pulumi up`. The operator restarts every replica once. Until the last one
   is back, a cluster query started on a restarted replica fails on a peer
   that hasn't restarted (Code 516, "Interserver authentication failed (no
   salt/cluster secret)"), so don't run this during a cutover backfill.
5. `chi-clickhouse-common-configd` shows `<secret from_env=...>` under
   `remote_servers/default`, and a `clusterAllReplicas` query run as a
   non-admin user shows that user, not `default`, in the peer's
   `system.query_log`.

Rotating it: set a new `clickhouse:cluster_secret`, `pulumi up` (no replica
restarts, since the pod template doesn't change), force a VSO sync (the
`kubectl annotate` under [Rotate a per-tool password](#rotate-a-per-tool-password)),
then delete each `chi-clickhouse-default-0-<n>-0` pod in turn, waiting for it
to be Ready before the next. Cluster queries between replicas holding
different values fail in both directions until the last one restarts.

Turning it off: set `cluster_secret_enabled` to false and apply the
ClickHouseInstallation alone first (`--target` its URN), so the Secret keeps
the key while the operator rolls every replica. Then `pulumi up` to drop the
key from KV and the VaultStaticSecret.

---

## Tiered Storage and the Opik v2 Cutover

> _Draft. Nothing below has been run in any environment yet._

Every table in every environment is on ClickHouse's built-in `default` policy and
all parts sit on the hot `default` disk (checked 2026-10-20). The one tiering
policy defined in `config.d/storage.xml`, `tiered_replicated`, is the Opik
chart's `clickhouse.tieredStorage` layout (chart 2.2.103): volume `default` on
the `default` disk, volume `cold` on the `cold` disk, which is a read-through
cache over `cold_s3`. Tables move onto it one at a time. A table can only switch
to a policy that keeps every volume and disk of its current one, which is why
the hot volume is named `default`.

The move-to-cold interval lives in each table's TTL; there is no stack config
for it.

Opik's `traces` and `spans` can't usefully tier as they are: they are
unpartitioned, so each holds one or two huge parts spanning their whole history,
and a TTL move takes whole parts. Upstream Opik replaces them with
`traces_local_v2` / `spans_local_v2` (migrations 000101/000115, already applied
and empty here), partitioned by `toMonday(id_at)`, through an operator-run
cutover. After it, a move TTL moves whole weeks.

The upstream policy attachment is the chart's `clickhouse-tiered-storage-ttl`
Job (`clickhouse.tieredStorage.ttl.enabled`), not a Liquibase migration. It and
the chart's cold-tier migration Job render only when `clickhouse.enabled` is
true, i.e. when the chart runs ClickHouse itself. Our opik stack sets it false,
so we run the equivalent statements ourselves (step 7 of
[The cutover, QA first](#the-cutover-qa-first)).

### Before the window

1. Production must run 26.3. The upstream cutover scripts and runbook were
   verified against ClickHouse 26.3.
2. `tiered_replicated` is present on every replica:
   ```sql
   SELECT hostName(), policy_name, volume_name, disks
   FROM clusterAllReplicas('default', system.storage_policies)
   WHERE policy_name = 'tiered_replicated';
   ```
3. Check out `apps/opik-backend/data-migrations/{traces,spans}-local-v2-cutover`
   from comet-ml/opik at the tag matching `OPIK_CHART_VERSION` in
   `src/bridge/lib/versions.py`. Read its `README.md` in full; this section only
   maps it onto our deployment. Install a `clickhouse-client` matching the
   server major and port-forward `svc/clickhouse` 9000 in namespace
   `clickhouse`.
4. Every backend flag the cutover flips goes in the opik stack's
   `opik:backend_flags` (env var name to `true`/`false`), e.g.
   ```yaml
   opik:backend_flags:
     UUID_VALIDATION_ENABLED: true
   ```
   Applying a change rolls only `opik-backend`: the flags also land in a
   ConfigMap named `opik-backend-flags-<hash of the flags>` in the backend's
   `envFrom`, so a new set changes the pod template, and the apply waits for
   the rollout. Confirm it finished and that every pod belongs to the new
   ReplicaSet:
   ```bash
   kubectl -n opik rollout status deployment/opik-backend
   kubectl -n opik get pods -l component=opik-backend \
     -o custom-columns=NAME:.metadata.name,HASH:.metadata.labels.pod-template-hash,START:.status.startTime
   ```
   The flags still need upstream's positive per-pod checks; the rollout only
   shows the value reached the pods. The span weeks flags
   (`ANALYTICS_DB_DATA_MODEL_SPAN_WEEKS_*`) have their own ordering in the
   spans README: the span weeks backfill finishes before the spans cutover,
   and `SPAN_WEEKS_READ_ENABLED` goes on only after the spans `EXCHANGE`, not
   with the non-nullable flag.
5. Turn on `UUID_VALIDATION_ENABLED` at least 24 hours before the backfill
   (upstream prereq 1), so no new future-dated ids open partitions
   mid-cutover. With the chart's 24h `uuidV7ValidationWindow` the backend then
   rejects writes whose UUIDv7 id is more than 24 hours from now, in either
   direction, with HTTP 400. `UUID_VALIDATION_AUDIT_ONLY: true` counts and
   logs those writes instead (metric `opik.ingestion.uuid_v7.rejected`); run
   it that way first where clients might send old ids, then turn it off and
   wait 24 hours.
6. Right before each backfill, turn on
   `ANALYTICS_DB_DATA_MODEL_TRACE_DELETION_EVENTS_CAPTURE_ENABLED` (traces) or
   `ANALYTICS_DB_DATA_MODEL_SPAN_DELETION_EVENTS_CAPTURE_ENABLED` (spans).
   Keep it on through the soak, since a rollback's reverse replay reads the
   deletion bridge, and remove it after that table's `finalize.sh`. Trace
   capture should be off again before the spans cutover starts.
7. Issue the cutover user from Vault. The `opik-cutover` role on the
   `database-clickhouse` mount holds the forward path of upstream's "Required
   privileges" (all four privileges on every `RENAME`/`EXCHANGE` name,
   `ALTER DELETE` plus column-scoped `ALTER UPDATE(_row_exists)` for the
   lightweight deletes, no `TRUNCATE`); the statements are in
   `applications/clickhouse/vault_database_roles.py`. The mount exists only
   where `clickhouse:vault_database_enabled` is true.
   ```bash
   cutover_creds=$(vault read -format=json database-clickhouse/creds/opik-cutover)
   export CLICKHOUSE_USER=$(printf '%s' "$cutover_creds" | jq -er .data.username)
   export CLICKHOUSE_PASSWORD=$(printf '%s' "$cutover_creds" | jq -er .data.password)
   export CUTOVER_LEASE=$(printf '%s' "$cutover_creds" | jq -er .lease_id)
   unset cutover_creds
   ```
   This keeps the password off disk. A here-string (`<<<`) would not, since
   zsh backs one with a temporary file.
   Pass the password through `CLICKHOUSE_PASSWORD`, as the drivers do, not
   `--password <value>`: Vault's passwords can start with `-`. The user may
   log in from loopback (the port-forward) and the data cluster's pod
   subnets. The lease lasts 8 hours; `vault lease renew "$CUTOVER_LEASE"`
   extends it, up to 7 days, and a lapsed lease drops the user mid-backfill.
   `vault lease revoke "$CUTOVER_LEASE"` when the window closes. Issue it
   only with every replica up: each statement runs `ON CLUSTER`, so a down
   replica fails the request part way and leaves a user with no lease (drop
   it with `DROP USER ... ON CLUSTER '{cluster}'`). A replica rebuilt from an
   empty volume during the window does not get the user back; issue a new
   one. Then run
   `delta_replay.sh` once anchored at the current instant as the privilege
   smoke test.
8. Freeze Opik chart upgrades (Renovate) from the backfill until `finalize.sh`.
   A Liquibase change to `traces` or `spans` mid-window races the swap.
9. Take an on-demand SQL backup and don't start until it has finished:
   ```bash
   kubectl -n clickhouse create job --from=cronjob/clickhouse-backup clickhouse-backup-precutover
   kubectl -n clickhouse wait --for=condition=complete --timeout=1h job/clickhouse-backup-precutover
   kubectl -n clickhouse exec chi-clickhouse-default-0-0-0 -- clickhouse-client -q \
     "SELECT name, status, end_time FROM system.backups ORDER BY start_time DESC LIMIT 1"
   ```
   The last row must show `BACKUP_CREATED`. Data retention stays off
   (`RETENTION_ENABLED` unset), which the drivers require.

### The cutover, QA first

Run traces first, then spans, each per its upstream README. Every upstream
script takes `--database opik_db`: the README examples say `opik`, but our
database is `opik_db`. Stop after the `EXCHANGE` (no `--with-wrap`): we run one
shard, so the `Distributed` wrap buys nothing and adds a maintenance window.

1. `estimate.sh`, then `backfill.sh --dry-run`, then `backfill.sh`. Record the
   `backfill_start` it prints.
2. `delta_replay.sh --backfill-start '<backfill_start> UTC'`, then a full
   `verify.sh` (no sampling).
3. Set `ANALYTICS_DB_DATA_MODEL_TRACE_COLUMNS_NON_NULLABLE` (or the `SPAN_`
   one) in `opik:backend_flags`, apply and confirm the roll as in step 4 of
   "Before the window", and check it positively:
   an in-progress trace written through the API stores the epoch/NaN sentinel.
4. Final `delta_replay.sh` (record `delta_start`), then immediately
   `exchange_and_wrap.sh --backfill-start '<backfill_start> UTC'
   --confirm-retention-paused`, adding `--confirm-columns-non-nullable` for
   spans only once step 3's check has passed on every backend pod (the spans
   driver requires it; the traces driver rejects it as an unknown argument).
   Check that every per-host `ON CLUSTER` row reports status 0, and record
   `exchange_done`.
5. Immediately run `reconcile.sh --gap-start '<delta_start> UTC' --swap-done
   '<exchange_done> UTC' --confirm-retention-paused` until it prints
   `RECONCILED`, then `verify.sh --old-table traces_pre_cutover_backup
   --new-table traces --window-from '<delta_start>' --window-to
   '<exchange_done>'`. The upper bound is the swap, not now: the parked
   backup froze at the `EXCHANGE` while the live table keeps taking writes, so
   any row created after it fails the row-count match. The upstream spans
   README states this; the traces README still says `<now>`, but the same
   reasoning applies. Work the upstream "When the cutover is done" checklist.
   Keep `traces_pre_cutover_backup` parked through the soak.
6. After the soak, `finalize.sh` drops the parked backup. That is the point of
   no return. Then remove that table's deletion capture flag from
   `opik:backend_flags`.
7. Tier both tables, only after `finalize.sh`. Upstream freezes DDL on these
   tables until then (prereq 11, "Point of no return"). If one is tiered
   mid-soak and then rolled back (stage B) and finalized, the recycled empty
   `*_local_v2` shadow keeps `tiered_replicated` and the TTL, and a retry's
   `backfill.sh` aborts on the policy mismatch. The tables keep the names
   `traces` and `spans`, since there is no wrap. These are the chart TTL Job's
   statements; `<weeks>` is the hot window (chart default 13):
   ```sql
   ALTER TABLE opik_db.traces ON CLUSTER '{cluster}'
     MODIFY SETTING storage_policy = 'tiered_replicated';
   ALTER TABLE opik_db.traces ON CLUSTER '{cluster}'
     MODIFY TTL id_at + INTERVAL <weeks> WEEK TO DISK 'cold'
     SETTINGS materialize_ttl_after_modify = 0;

   ALTER TABLE opik_db.spans ON CLUSTER '{cluster}'
     MODIFY SETTING storage_policy = 'tiered_replicated';
   ALTER TABLE opik_db.spans ON CLUSTER '{cluster}'
     MODIFY TTL id_at + INTERVAL <weeks> WEEK TO DISK 'cold'
     SETTINGS materialize_ttl_after_modify = 0;

   -- Backfill the TTL onto parts written before it existed, at a quiet time:
   ALTER TABLE opik_db.traces ON CLUSTER '{cluster}' MATERIALIZE TTL;
   ALTER TABLE opik_db.spans ON CLUSTER '{cluster}' MATERIALIZE TTL;
   ```
   A later Opik migration that rebuilds either table drops its TTL, so check
   `SHOW CREATE TABLE` after every Opik upgrade.
8. Confirm parts reach `cold` past the hot window, and that queries spanning
   both return the pre-cutover counts:
   ```sql
   SELECT table, disk_name, count(), formatReadableSize(sum(bytes_on_disk))
   FROM system.parts WHERE database = 'opik_db' AND table IN ('traces', 'spans') AND active
   GROUP BY table, disk_name;
   ```
   Then set `ANALYTICS_DB_COLD_STORAGE_DISK_HEALTH_CHECK_ENABLED` in
   `opik:backend_flags`. That check only counts rows in `system.disks` named `cold_s3`, so
   it fails readiness when the disk is missing from the server's config, not
   when S3 is unreachable. Reachability shows up as failed moves and reads in
   the ClickHouse logs and `system.part_log`.

Run the same sequence in Production after QA has soaked.

---

## Scaling the Cluster

### Vertical scaling (larger instance type)

1. Update `instance_type` in `Pulumi.infrastructure.aws.eks.data.Production.yaml` under the `io-optimized` node group
2. `pulumi up` on `infrastructure.aws.eks.data.Production` — rolls the node group
3. ClickHouse StatefulSet pods will be rescheduled; Keeper maintains quorum during rolling restart

### Horizontal scaling (add a shard)

Currently the cluster runs 1 shard × 3 replicas. Adding a shard requires:

1. Update `shardsCount` in the ClickHouseInstallation CRD in `__main__.py`
2. Deploy new shard nodes; operator creates them automatically
3. LLMOps tools must update table DDL to use `Distributed` tables or sharding keys
   (this is a breaking change for existing tables)

Sharding is only recommended when a single shard exceeds ~2 TB hot data.

### Reducing hot storage tier size

If the hot disk is running low, shorten the move TTL on the tiered tables
(`ALTER TABLE ... MODIFY TTL id_at + INTERVAL <fewer weeks> WEEK TO DISK
'cold'`, see [Tiered Storage](#tiered-storage-and-the-opik-v2-cutover)).
Monitor via the `system.disks` query:
```sql
SELECT name, path, free_space, total_space
FROM system.disks
FORMAT PrettyCompact;
```

---

## Monitoring and Alerting

### Grafana dashboards

The `clickhouse` ServiceMonitor scrapes metrics from port 8123 at `/metrics` every 30s.
Useful PromQL queries:

```promql
# Disk usage percentage (hot NVMe)
100 - (clickhouse_disks_free_bytes{disk="hot_local"} / clickhouse_disks_total_bytes{disk="hot_local"} * 100)

# Replication queue depth (should stay near 0)
clickhouse_ReplicasMaxQueueSize

# Merge backlog (if high, writes may slow)
clickhouse_BackgroundMergesAndMutationsPoolTask

# Query latency p99 (seconds)
histogram_quantile(0.99, rate(clickhouse_query_duration_milliseconds_bucket[5m])) / 1000
```

### Key alerts to configure

| Alert | Condition | Severity |
|-------|-----------|----------|
| ClickHouseHotDiskUsageHigh | hot_local disk > 70% full | warning |
| ClickHouseHotDiskUsageCritical | hot_local disk > 85% full | critical |
| ClickHouseReplicationLag | ReplicasMaxQueueSize > 1000 for 10m | warning |
| ClickHouseKeeperDown | Keeper pod not ready | critical |
| ClickHousePodRestart | Pod restart count > 2 in 1h | warning |

---

## Backup and Restore

There are two recovery layers. Neither covers the other's case.

| Layer | What | Schedule / retention | Use it for |
|---|---|---|---|
| AWS Backup | EBS snapshot of every CH and Keeper PVC (`<cluster>-eks-backup-plan`, `infrastructure/aws/eks/aws_backup.py`) | Daily 05:00 UTC, 14 days | A lost or corrupted PVC. Crash-consistent and per volume, not coordinated across replicas. |
| SQL `BACKUP` | `clickhouse-backup` CronJob: every database except `system` / `INFORMATION_SCHEMA`, to `s3://ol-data-clickhouse-backup-<env>/backups/<UTC timestamp>/` | Daily 03:30 UTC, 14 days (`clickhouse:backup_retention_days`); overwritten or deleted objects kept 7 more days as noncurrent versions | Restoring tables or whole databases, into this cluster or another one at the same or a newer server version. |

The SQL backup runs on replica 0 (`chi-clickhouse-default-0-0`), where Opik's
migrations run, and `system.backups` only shows runs on the server that ran
them. The target is
the `backups` disk (`s3_plain`), the only disk `backups.allowed_disk` permits.
The cold-tier bucket is not a backup: once tiering is active it holds live
parts.

### Check the latest backup

```bash
kubectl -n clickhouse get jobs -l app.kubernetes.io/name=clickhouse-backup
kubectl -n clickhouse logs job/<job-name>
aws s3 ls s3://ol-data-clickhouse-backup-<env>/backups/
```

`system.backups` only lists runs since that server last restarted, and only on
the server that ran them.

### Restore

**Never restore into the cluster the backup came from while its tables still
exist, not even under a new table name.** Opik's replicated tables hardcode
their Keeper path in the engine definition, e.g.
`ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/opik_db/spans',
'{replica}', ...)`. `RESTORE ... AS opik_db.spans_restored` keeps that
definition, so the restored table registers under the live table's Keeper path
and replica name instead of becoming an independent copy.

Restore into a cluster with its own Keeper ensemble instead: a scratch
ClickHouseInstallation and ClickHouseKeeperInstallation, or a rebuilt cluster
after a total loss. Its IRSA role needs read access to the source environment's
backup bucket, and its `backups` disk must point at that bucket. Run the
restore on replica 0 of the target:

```sql
RESTORE DATABASE opik_db FROM Disk('backups', '<UTC timestamp>')
SETTINGS allow_different_table_def = 1;
RESTORE TABLE default.DATABASECHANGELOG, TABLE default.DATABASECHANGELOGLOCK
FROM Disk('backups', '<UTC timestamp>')
SETTINGS allow_different_table_def = 1;
```

Set `allow_different_table_def` whenever the backup was taken on an older
server version than the target. RESTORE compares the table it creates against
the definition stored in the backup, and a newer server can render some DDL
differently: 25.8 writes `CODEC(Gorilla(8), ...)` where a 24.8 backup holds
`CODEC(Gorilla, ...)`, so a restore without it fails with `CANNOT_RESTORE_TABLE`
on `opik_db.experiment_aggregates`. A 25.8 backup restored into 26.3 without
it (2026-11-23), so not every hop needs it. It is harmless on a scratch
restore, but it skips the definition check entirely, so it also hides a real
schema mismatch.

To recover individual rows into the live cluster, restore into the scratch
cluster first, then copy across with `INSERT INTO opik_db.<table> SELECT ...
FROM remote('<scratch host>', opik_db.<table>, ...)`.

### Scratch restore server

A single pod is enough for a drill or a version check. It needs no CHI or CHK,
just `clickhouse-server` running its own embedded Keeper. This is how the
2026-09-24 drill restored the production backup (168 s for 20 GiB, all 32
tables, row counts in
https://github.com/mitodl/ol-infrastructure/pull/5817#issuecomment-5823823703).

- Namespace `clickhouse` in the backup's own environment, `serviceAccountName:
  clickhouse`. The IRSA role on that service account can already read the
  backup bucket.
- Image: the server version under test.
- A gp3 PVC on `/var/lib/clickhouse`, sized at 2.5x the backup (50Gi for 20 GiB).
- One file in `config.d/` holding the `backups` s3_plain disk (copy the
  endpoint from the live `config.d/storage.xml`), `backups/allowed_disk`, a
  single-node `keeper_server` on localhost, `zookeeper` pointing at
  `localhost:9181`, and `macros` `shard=0`, `replica=restore-drill`.
  Never point it at `keeper-clickhouse`: see the warning above.

```sql
RESTORE ALL FROM Disk('backups', '<UTC timestamp>')
SETTINGS allow_different_table_def = 1 ASYNC;
SELECT status, error, dateDiff('second', start_time, end_time) FROM system.backups;
```

On 2026-10-21 the 33.43 GiB production backup restored into 25.8.28 in 287 s.
On 2026-11-23 the 53.92 GiB production backup `20261123T033007Z` (taken on
25.8.33.10003) restored into 26.3.60.10002 in 480 s, all 40 tables.

Compare `system.tables.total_rows` against replica 0. For the ReplacingMergeTree
tables (`traces`, `spans`, `trace_threads`), compare counts with
`last_updated_at` before the backup's start time instead, since prod keeps
writing and merging after the backup. Delete the pod, PVC and ConfigMap when
done.

---

## Upgrade Canary (QA)

QA runs 2 ClickHouse replicas and 3 Keeper nodes, so it exercises replication
and Keeper quorum the way production does. Every server, Keeper and operator
upgrade goes to QA first.

1. Confirm QA's latest `clickhouse-backup` job succeeded, and that
   `kubectl -n clickhouse get pods` shows both `chi-clickhouse-default-0-*`
   pods and all three `chk-clickhouse-cluster1-0-*` pods Ready. Don't go by the
   CHI status: it reported `Completed` for the three weeks QA ran one replica
   with the second Pending (see
   [Replica pod Pending on its data volume](#replica-pod-pending-on-its-data-volume)).
2. Change the version for QA only, and apply the stack that owns it:
   - Server: `CLICKHOUSE_SERVER_VERSION` in `bridge/lib/versions.py`, applied
     with the `applications/clickhouse` QA stack. Production stays on the old
     version by setting `clickhouse:version` in `Pulumi.Production.yaml` until
     the canary passes. In every stack that rolls, set `clickhouse:compatibility`
     to the version being upgraded from (e.g. `'25.8'` for 25.8 -> 26.3), so an upgraded replica
     writes parts the others can still read, and remove it in a later change
     once every replica runs the new version. A target more than a year or two
     LTS lines newer needs an intermediate version first.
   - Operator: `CLICKHOUSE_OPERATOR_VERSION` in `bridge/lib/versions.py`,
     applied with the `data.QA` stack of `substructure/aws/eks`, which installs the
     operator. The constant is shared and CI applies it on merge, so to
     canary in QA before CI, apply `data.QA` from the branch before merging.
     Otherwise CI goes first and QA and Production wait at their gates. The
     apply updates the CRDs, the config
     ConfigMaps and the `ol-overrides` ClickHouseOperatorConfiguration before
     it replaces the operator pod (a `config.kubernetes.io/depends-on`
     annotation on the Deployment). The Deployment uses strategy `Recreate`,
     so during the rollout the new operator starts only after the old pod has
     terminated: with no leader election, two running at once would both
     reconcile. Expect no operator for the old pod's shutdown plus the new
     one's startup. Recreate doesn't apply when the pod is evicted or deleted
     (e.g. a node drain), so avoid draining the operator's node mid-upgrade.
     Never
     delete the CRDs, or move them to another ConfigGroup: deleting a CRD
     deletes every CHI and CHK of that kind. Read the release notes for changes
     to the Keeper defaults, which roll every Keeper pod, and for changes to
     the generated StatefulSets, which roll every ClickHouse replica. Check the
     new operator's startup log for the merged `reconcile.statefulSet.update.timeout`
     (`OPERATOR_STATEFULSET_UPDATE_TIMEOUT_SECONDS`), then watch the CHI and
     CHK reach `Completed`.
   - Keeper: `CLICKHOUSE_KEEPER_VERSION` in `bridge/lib/versions.py`, applied
     with the `applications/clickhouse` QA stack. It is a floating tag
     (e.g. `26.9-alpine`) shared by every environment and bumped by Renovate, so a
     patch release reaches any Keeper pod that pulls the image without passing
     through QA. Pin it to a full version or digest before relying on the
     canary for Keeper.
   Shared constants go on a branch applied to QA first.
3. Watch the rollout. The operator restarts one host at a time.
   - Both replicas hold every replicated table. Run this on replica 0; it must
     return nothing:
     `SELECT database, table, total_replicas, active_replicas, absolute_delay,
     queue_size FROM system.replicas WHERE active_replicas < 2 OR
     total_replicas < 2 OR absolute_delay > 0 OR queue_size > 0`.
     Also compare `SELECT count() FROM system.replicas` across both replicas: a
     replica that failed to create its tables has an empty `system.replicas`,
     so a delay check alone passes on it. In Production use `< 3`.
   - Keeper quorum: `echo mntr | nc localhost 2181` on each Keeper pod. One
     reports `zk_server_state leader` with `zk_synced_followers 2`, the others
     `follower`.
   - The first upgraded replica took the compatibility value before the next
     one restarts: `getSetting('compatibility')` returns the old line, and for
     25.8 -> 26.3 `system.merge_tree_settings` shows
     `string_serialization_version = single_stream` and
     `propagate_types_serialization_versions_to_nested_types = 0` (26.3's own
     defaults are `with_size_stream` and `1`).
4. Opik smoke check on QA. Opik runs its Liquibase migrations (against
   replica 0) only in the `backend-migrations` init container, and a
   ClickHouse upgrade does not restart Opik, so restart it first:
   `kubectl -n opik rollout restart deployment/opik-backend`, then
   `kubectl -n opik logs deployment/opik-backend -c backend-migrations`.
   The UI lists recent traces, and a trace logged from the SDK shows up.
5. For a server upgrade, restore the latest production backup into a scratch
   server at the new version (above) to confirm production data loads.
6. Promote the same change to production.
7. Once every replica in an environment runs the new version, drop the system
   log tables the restart renamed. When a log table's definition changes (its
   columns across server versions, e.g. `metric_log`, or its engine or TTL),
   ClickHouse renames the old one to `<table>_N` on the first flush and never
   writes to it again. A renamed table keeps its old engine, so one that had no
   TTL keeps its data forever. On 2026-11-04 these held about 1 GiB per
   production replica (`metric_log_0` through `metric_log_2`, `query_log_0`,
   `part_log_0`, `error_log_0`, `backup_log_0`). Use the query and `DROP` from
   the comment starting "After a change to SYSTEM_LOG_TABLES_XML rolls out" in
   `applications/clickhouse/__main__.py`, dropping only the `<table>_N` names,
   on each replica, since system tables are not replicated.

---

## Troubleshooting

### Keeper quorum lost

If Keeper pods are unhealthy:
```bash
# Check Keeper status
kubectl exec -n clickhouse chk-clickhouse-cluster1-0-0-0 -- \
  bash -c "echo ruok | nc localhost 2181"

# Check Keeper logs
kubectl logs -n clickhouse chk-clickhouse-cluster1-0-0-0 --tail=100

# Force pod restart (Keeper uses Raft; majority must be healthy before restart)
kubectl delete pod -n clickhouse chk-clickhouse-cluster1-0-2-0
```

### ClickHouseInstallation not ready

```bash
# Check operator logs
kubectl logs -n kube-system deploy/clickhouse-operator -c clickhouse-operator --tail=50

# Check CHI status
kubectl get chi -n clickhouse clickhouse -o yaml | grep -A20 status:

# Check pod events
kubectl describe pod -n clickhouse chi-clickhouse-default-0-0-0
```

### Replica pod Pending on its data volume

A PVC keeps the StorageClass it was created with, so fixing the claim
template doesn't fix a PVC that is already Pending. Check why it is stuck:

```bash
kubectl -n clickhouse describe pvc clickhouse-data-chi-clickhouse-default-0-<n>-0
```

`specify either IOPS or IOPSPerGb, not both` means the PVC predates
https://github.com/mitodl/ol-infrastructure/pull/6361 and
sits under `ebs-gp3-sc` with the `ebs-gp3-iops-3000` VolumeAttributesClass.
Confirm the StatefulSet's template now names `ebs-gp3-iops-3000-sc`, otherwise
the recreated PVC fails the same way:

```bash
kubectl -n clickhouse get sts chi-clickhouse-default-0-<n> \
  -o jsonpath='{.spec.volumeClaimTemplates[*].spec.storageClassName}'
```

The rest of this section rebuilds the replica from a healthy peer, so it only
applies to QA and Production. CI runs one replica (`clickhouse:replicas: '1'`
in `Pulumi.CI.yaml`) and has no EBS snapshots (`eks:backup: false` in the data
CI EKS stack), so a lost CI volume is the total-loss case in
[Backup and Restore](#backup-and-restore): rebuild the cluster with its own
Keeper and restore the SQL backup. That has not been done in CI.

If the replica is replica 0, stop opik-backend before deleting anything. Its
`backend-migrations` init container runs Liquibase against replica 0's per-host
Service (`CLICKHOUSE_MIGRATIONS_HOST` in `applications/opik`), which selects
the pod whether or not it carries the ready label and publishes it before it is
Ready. An opik-backend pod that starts while replica 0 is empty (an eviction, a
node replacement, an opik apply, or an init container already crash-looping
because replica 0 was unreachable) finds no ledger there, creates a local one,
and replays every changeset against the empty replica. Pods already running
don't rerun migrations, but nothing prevents a new one. Opik is down until the
ledger check at the end of this section passes, and an opik stack apply
restores the chart's `replicaCount`, so hold opik applies too. `kubectl scale`
returns before the old pods terminate, so wait until every opik-backend pod,
Terminating ones included, is gone before deleting the PVC or pod:

```bash
kubectl -n opik get deployment opik-backend -o jsonpath='{.spec.replicas}'   # note it
kubectl -n opik scale deployment/opik-backend --replicas=0
kubectl -n opik wait --for=delete pod -l app.kubernetes.io/instance=opik,component=opik-backend --timeout=5m
kubectl -n opik get pods -l app.kubernetes.io/instance=opik,component=opik-backend   # must list nothing
```

Then delete the Pending PVC and pod, and the StatefulSet recreates both from the
template. Only do this for a PVC with no volume bound (`kubectl get pvc` shows
`Pending` and an empty `VOLUME`); a bound PVC holds that replica's data.

```bash
kubectl -n clickhouse delete pvc clickhouse-data-chi-clickhouse-default-0-<n>-0 --wait=false
kubectl -n clickhouse delete pod chi-clickhouse-default-0-<n>-0
```

The pod comes back with an empty data volume, and it starts taking Opik
queries as soon as it is Ready. Operator 0.27.4 writes the
`clickhouse.altinity.com/ready=yes` label, which the `clickhouse` Service
selects on, into the StatefulSet's pod template, so a pod the StatefulSet
recreates has it from the start. Every query routed there fails with
`Database opik_db does not exist` (QA, 2026-11-23). Take it out of the Service
as soon as the pod exists; queries routed to it between Ready and the label
removal still fail:

```bash
kubectl -n clickhouse label pod chi-clickhouse-default-0-<n>-0 clickhouse.altinity.com/ready-
```

The removal lasts only as long as that pod and until the operator's next
reconcile of the CHI. If the pod is recreated again (eviction, node replacement)
before the copy below finishes, it comes back with the label, so remove it
again. Hold clickhouse stack applies until the copy is done, since a reconcile
puts the label back; if one can't wait, scale `kube-system/clickhouse-operator`
to 0 for the duration (the abort procedure in the comment above
`keeper_tls_enabled` in `applications/clickhouse/__main__.py` does the same).

The operator does not create the schema on that replica either. In 0.27.4,
`shouldMigrateTables` (`pkg/controller/chi/worker-migrator.go`) skips a host the
CHI status already lists as having its tables. Don't force a reconcile to fix
it: on QA a new `spec.taskID` completed in 30 s, created no tables, and put the
label back. Compare the two counts from step 3 of the
[Upgrade Canary](#upgrade-canary-qa) on both replicas. If the new one is short,
copy the DDL from a healthy replica. The engine arguments use the
`{shard}`/`{replica}` macros, so the same statement registers the new replica in
Keeper and it fetches the parts.

Copy `opik_db` and `default`. `default` holds Opik's Liquibase ledger
(`default.DATABASECHANGELOG*`), which is `ReplicatedMergeTree` on every replica
in every environment. Production replicas 1 and 2 held plain `MergeTree` copies
until 2026-11-25; see [Opik's Liquibase ledger](#opiks-liquibase-ledger). The
source is replica 0 unless replica 0 is the one being rebuilt; then use replica
1.

When rebuilding replica 0, check that Liquibase didn't get there first (see the
opik-backend scale-down above). Before the copy, the rebuilt replica holds no
tables in either database, so this must return nothing:

```bash
k() { kubectl -n clickhouse exec "$@"; }
k chi-clickhouse-default-0-0-0 -- clickhouse-client -q "SELECT database, name, engine
    FROM system.tables WHERE database IN ('opik_db', 'default')"
```

If it lists anything, an opik-backend pod ran migrations against the empty
replica. Stop and compare replica 0's tables with replica 1's
before copying anything. That path has not been worked through.

Check that `opik_db` and `default` on the source hold nothing but `Replicated*`
tables and materialized views (on 2026-11-25: 38 tables and one view in
`opik_db`, the two ledger tables in `default`), since the copy below copies
nothing else. The commands are for bash; set `SRC` and `DST`:

```bash
k() { kubectl -n clickhouse exec "$@"; }
SRC=chi-clickhouse-default-0-<0, or 1 when rebuilding replica 0>-0
DST=chi-clickhouse-default-0-<n>-0
DBS="'opik_db', 'default'"
k "$SRC" -- clickhouse-client -q "SELECT database, engine, count() FROM system.tables
    WHERE database IN ($DBS) GROUP BY ALL"
```

If the replica existed before (its volume was lost or replaced, rather than
never created), Keeper still holds its old registration and `CREATE TABLE`
fails with `REPLICA_ALREADY_EXISTS`. Drop it from the source replica first (a
replica cannot drop its own registration), for each database in `DBS`. If the
pod was recreated within the last half minute or so, the drop fails with
`Can't drop replica ... because it's active` (Code 305): the old server's
Keeper session and its `is_active` node outlive it until the session times out.
Wait and run it again.

```bash
for db in ${DBS//[\',]/}; do
  k "$SRC" -- clickhouse-client -q \
    "SYSTEM DROP REPLICA '${DST%-0}' FROM DATABASE $db"
done
```

Then copy the replicated tables, and the materialized views after them. Opik's
one view (`span_weeks_mv`) writes to a table named with `TO`; a view with an
inner `.inner_id.*` table would need its own handling, so the first query skips
those:

```bash
k "$DST" -- clickhouse-client -q "CREATE DATABASE IF NOT EXISTS opik_db ENGINE = Atomic"
for t in $(k "$SRC" -- clickhouse-client -q "SELECT database || '.' || name FROM system.tables
    WHERE database IN ($DBS) AND engine LIKE 'Replicated%' AND name NOT LIKE '.inner%'") \
    $(k "$SRC" -- clickhouse-client -q "SELECT database || '.' || name FROM system.tables
    WHERE database = 'opik_db' AND engine = 'MaterializedView'"); do
  k "$SRC" -- clickhouse-client -q "SHOW CREATE TABLE $t FORMAT TSVRaw" \
    | sed -E 's/^CREATE (TABLE|MATERIALIZED VIEW)/CREATE \1 IF NOT EXISTS/' \
    | k -i "$DST" -- clickhouse-client --multiquery
done
```

The replica is caught up when its `system.replicas` lists the same number of
tables as `SRC`, with `absolute_delay = 0` and `queue_size = 0`, and `opik_db`
and `default` each have the same table count as on `SRC`.
`ClickHouseReplicaMissingTables` clears once its non-system table count matches
its peers. Then put it back in the Service:

```bash
kubectl -n clickhouse label --overwrite pod chi-clickhouse-default-0-<n>-0 clickhouse.altinity.com/ready=yes
```

When `DST` is replica 0, check the ledger before scaling opik-backend back up.
The changelog row count must match `SRC`, and `LOCKED` must be 0 on both: a lock
taken by a migration that was running when replica 0 died replicates with the
rest, and the next migration run waits on it. Clear a stale one with
`ALTER TABLE default.DATABASECHANGELOGLOCK UPDATE LOCKED = 0, LOCKGRANTED = NULL,
LOCKEDBY = NULL WHERE ID = 1 SETTINGS mutations_sync = 2` (it waits for every
replica), and only when no opik-backend pod is running.

```bash
for p in "$DST" "$SRC"; do
  k "$p" -- clickhouse-client -q "SELECT hostName(),
    (SELECT count() FROM default.DATABASECHANGELOG) AS changesets,
    (SELECT groupArray(LOCKED) FROM default.DATABASECHANGELOGLOCK) AS locked"
done
```

Don't scale opik-backend up unless both queries succeeded, `changesets` is the
same on both, and `locked` is `[0]` on both. Then:

```bash
kubectl -n opik scale deployment/opik-backend --replicas=<the count before>
```

### Opik's Liquibase ledger

opik-backend's `backend-migrations` init container runs Liquibase on every
restart, against replica 0 only (`CLICKHOUSE_MIGRATIONS_HOST`). Liquibase keeps
its ledger in `default.DATABASECHANGELOG` and `default.DATABASECHANGELOGLOCK`,
not in `opik_db`. A replica without them would look like a fresh install and
replay every changeset.

Both tables are `ReplicatedMergeTree` at
`/clickhouse/tables/{shard}/default/DATABASECHANGELOG*` on every replica, so in
QA and Production losing any one replica's volume, replica 0 included, is
recovered from a peer by
[Replica pod Pending on its data volume](#replica-pod-pending-on-its-data-volume).
That path (old registration dropped from a peer, DDL copied, rows fetched) was
exercised for replica 0 on a local two-replica 26.3 cluster on 2026-11-25.

Until 2026-11-25 Production replicas 1 and 2 held plain `MergeTree` copies
(an empty changelog and a stale `LOCKED = 1` row from August), so only replica
0 had the ledger. On each of them the copies were renamed aside, recreated from
replica 0's `SHOW CREATE TABLE`, and dropped once `count()` and
`sum(cityHash64(toString(tuple(*))))` matched replica 0 (180 rows and the lock
row). Check a replica:

```sql
SELECT hostName(), table, total_replicas, active_replicas, queue_size
FROM clusterAllReplicas('default', system.replicas)
WHERE database = 'default';
```

Every row should show `total_replicas` and `active_replicas` equal to the
replica count.

### Opik failing over TLS (moving Opik back to 8123)

With `clickhouse:tls_listeners_enabled` on, Opik reads that stack output and
connects on 8443. The plaintext 8123 listener stays open, so the first move
when Opik's TLS connection breaks (handshake or certificate errors in
opik-backend, failed `backend-migrations`) is to put Opik back on 8123 without
touching ClickHouse:

1. Set `opik:clickhouse_force_http: "true"` in that environment's
   `applications/opik/Pulumi.<Stack>.yaml` and apply the opik stack. No
   ClickHouse replica restarts.
2. Check that opik-backend's pods restarted with `ANALYTICS_DB_PROTOCOL=HTTP`,
   and that the `opik` user's queries now arrive in plaintext:
   ```sql
   SELECT is_secure, count() FROM system.query_log
   WHERE user = 'opik' AND event_time > now() - INTERVAL 5 MINUTE
   GROUP BY is_secure
   ```
3. Only if the listeners themselves have to go, set
   `clickhouse:tls_listeners_enabled: "false"` and apply the clickhouse stack,
   which restarts every replica. Don't do this first: it closes 8443 while
   Opik still points at it, and Opik has no database until its next apply. To
   stop a listener roll in progress, follow the abort procedure in the
   comment above `keeper_tls_enabled` in `applications/clickhouse/__main__.py`.

Remove `opik:clickhouse_force_http` and apply opik again to move back to TLS.

### VSO not syncing users.xml

```bash
# Check VaultStaticSecret status
kubectl describe vaultstaticsecret -n clickhouse clickhouse-users-config

# Force sync
kubectl annotate vaultstaticsecret -n clickhouse clickhouse-users-config \
  vault.hashicorp.com/requestedAt="$(date -u +%Y-%m-%dT%H:%M:%SZ)" --overwrite

# Verify the secret contents (should contain users.xml)
kubectl get secret -n clickhouse clickhouse-users -o jsonpath='{.data.users\.xml}' | base64 -d
```

### NVMe not mounting (QA/Prod)

```bash
# Check NVMe init DaemonSet status
kubectl get pods -n kube-system -l app=nvme-init
kubectl logs -n kube-system -l app=nvme-init -c nvme-setup --previous

# Manually verify NVMe is mounted on a node
kubectl debug node/<node-name> -it --image=amazonlinux:2023 -- \
  chroot /host mountpoint /mnt/nvme
```

### local-path-provisioner StorageClass missing

```bash
# Check if StorageClass exists
kubectl get storageclass local-nvme

# Check provisioner pods
kubectl get pods -n kube-system -l app=local-path-provisioner

# Re-deploy via Pulumi
cd src/ol_infrastructure/substructure/aws/eks/
pulumi stack select substructure.aws.eks.data.Production
pulumi up --target '*local-path-provisioner*'
```

---

## Useful Commands

```bash
# Connect to ClickHouse with clickhouse-client
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --user admin

# Check replication status across replicas
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --query "SELECT * FROM system.replicas FORMAT Vertical" --user admin

# Check disk usage
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --query "SELECT name, path, formatReadableSize(free_space), formatReadableSize(total_space) FROM system.disks" --user admin

# Check background merges
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --query "SELECT * FROM system.merges FORMAT Vertical" --user admin

# Force data movement to cold tier (manual TTL enforcement)
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --query "OPTIMIZE TABLE tensorzero_db.spans FINAL" --user admin

# Tail ClickHouse query log (useful for debugging slow queries)
kubectl exec -it -n clickhouse chi-clickhouse-default-0-0 -- \
  clickhouse-client --query "SELECT query, elapsed, read_rows FROM system.processes" --user admin
```
