# StarRocks restore runbook

How to get a lakehouse StarRocks cluster (`applications/starrocks` and
`substructure/starrocks`, stacks `lakehouse.{CI,QA,Production}`) back after its FE
metadata or its shared-data bucket is lost or damaged.

## Status: both paths run in CI on 2026-11-24 and on QA on 2026-12-02

Both paths were run against `lakehouse.CI` (StarRocks 4.1.8, one FE, one CN) on
2026-11-24, then every step of both against `lakehouse.QA` (4.1.8, three FEs, one
CN) on 2026-12-02. The steps below include what the QA run changed.

- CI, Path 2 steps 1, 2, 4-7 and the CN half of step 9: a hand-made table came
  back from the 18:07Z snapshot with its one pre-snapshot row, and a second row
  and a second table added after the snapshot were gone.
- CI, Path 1 steps 1-5 and 8: FE 0 started on empty volumes under a new service
  id, root needed its password set, and the Concourse deploy recreated all 11
  Commands.
- QA, Path 2 including step 3: a canary table was dropped and another created
  after the 16:50:49Z snapshot, and the 17:00:49Z snapshot then purged it.
  Restoring the old image directory (9 files) and the 705 files deleted after
  16:50:49Z brought the canary back with its row and without the later table.
  FE 0 finished restoring 29 s after its container started. Role grants,
  databases, catalogs, resource groups and b2b row counts matched the
  pre-rehearsal state. The two followers rejoined through `--helper`.
- QA, Path 1: the replica-count `pulumi up` made the operator re-render the FE
  StatefulSet (step 3) and add the followers (step 7). Step 10 rebuilt every b2b
  table and MV with the pre-rehearsal row counts in under 6 minutes. Only a
  hand-made `b2b_analytics.smoke_test` table was lost. Superset's and MIT
  Learn's new users read the b2b MVs from inside their pods, and
  ol-analytics-api's readiness check, which pings its StarRocks pool, passed.

Not run: restoring into a different bucket or cluster, and opening MIT Learn's B2B
dashboards in a browser (step 11 checked Learn's user from its pod instead).

## What lives where

The warehouse is not in StarRocks. Every dbt layer is Iceberg in the Glue catalog
on the data-lake buckets (ADR 0012), and StarRocks reads and writes it through the
`ol_data_lake_<env>` external catalogs. Losing StarRocks loses none of it.

What StarRocks holds itself:

| State | Where it lives | Recreated by |
|---|---|---|
| Catalogs, roles, grants, resource groups, security integrations, the `b2b_analytics` and `b2b_learner_records` databases, and the `SET GLOBAL` variables (query queue, remote spill, `enable_materialized_view_rewrite`, `new_planner_optimize_timeout`) | FE metadata (`lakehouse-fe-storage-meta-*` PVCs) | `pulumi up` on `substructure/starrocks` (every statement is idempotent or drop-and-create) |
| Native tables and MVs: the `b2b_analytics` and `b2b_learner_records` dbt groups | FE metadata plus tablet files in `ol-starrocks-lakehouse-<env>` | the Dagster `dbt_starrocks` assets in `lakehouse`, which drop and recreate each MV on every build |
| Vault dynamic users | FE metadata | Vault, on the next lease (revoke and reissue the VaultDynamicSecrets) |
| OIDC users | nowhere: ephemeral per connection | the group sync CronJob rewrites the group file |
| Ad-hoc native tables someone created by hand | FE metadata plus tablet files | nothing. Only the snapshot path recovers them |

The automated cluster snapshot (`substructure/starrocks`, hourly) writes an FE
metadata image to `builtin_storage_volume`, which is the shared-data bucket, and
keeps every tablet file that image references out of vacuum. StarRocks keeps one
snapshot and deletes the previous one when the next finishes. The bucket is
versioned with a 14-day noncurrent expiry (`applications/starrocks`), so earlier
images and the tablet files only they referenced stay recoverable for 14 days.

## Check that snapshots are being taken

```sql
ADMIN SHOW AUTOMATED CLUSTER SNAPSHOT;
SELECT snapshot_name, created_time, storage_path
FROM information_schema.cluster_snapshots;
SELECT snapshot_name, state, finished_time, error_message
FROM information_schema.cluster_snapshot_jobs
ORDER BY created_time DESC LIMIT 5;
```

The FE also exports `starrocks_fe_cluster_snapshot_consecutive_failures` and
`starrocks_fe_cluster_snapshot_last_finished_time` (epoch ms, 0 until the first
snapshot finishes). `StarRocksClusterSnapshotFailing` in
`grafana_alerting/metric_rules/starrocks.py` warns when the failure count is
above zero, which usually means the FE cannot write to the bucket, so check the
IRSA role's shared-data bucket policy first.

## Stopping the cluster

Both paths start from a cluster with nothing running. Pausing Dagster is not
enough: a running FE keeps taking snapshots, vacuuming and compacting the same
service-id prefix, and the operator recreates any pod or StatefulSet you delete.
All commands are in namespace `starrocks`, on the environment's data cluster.

1. Pause the `lakehouse` dbt schedules and sensors in Dagster. Note which were
   running, so the last step of either path restarts only those.
2. Where the stack sets `cn_config.keda` (QA and Production), pause the CN
   ScaledObject, which otherwise keeps writing the CN replica count:
   `kubectl -n starrocks annotate scaledobject lakehouse-starrocks-cn autoscaling.keda.sh/paused=true`.
   Unpause it with `autoscaling.keda.sh/paused-` when the schedules restart.
3. Stop the operator, so nothing reconciles while you work:
   `kubectl -n starrocks scale deploy/starrocks-operator-operator --replicas=0`.
4. Scale both StatefulSets to zero and wait for every pod to go:
   `kubectl -n starrocks scale sts/lakehouse-starrocks-fe sts/lakehouse-starrocks-cn --replicas=0`,
   then `kubectl -n starrocks get pods` until no FE or CN pod is left. The CN
   HPA scales the `StarRocksCluster` resource, not the StatefulSet, so with the
   operator stopped it cannot bring the CNs back.

Starting the operator again (`--replicas=1`) does not bring the pods back on its
own. In CI on 2026-11-24, with the `StarRocksCluster` resource unchanged, a
restarted operator left both StatefulSets at zero and kept a hand patch on the FE
StatefulSet, and on QA on 2026-12-02 it left them as scaled by hand for minutes.
A `pulumi up` that changes the resource does make it re-render: on QA, changing
the FE replica count brought the FE StatefulSet to that count about 35 s after
the operator started, while the CN StatefulSet, whose spec hadn't changed, stayed
at zero. Otherwise scale each StatefulSet back by hand, to the count the step you
are on calls for.

## Setting root's password on an empty FE

The FE and CN containers log in as root with `MYSQL_PWD`, from Secret
`lakehouse-starrocks-root-password`. That covers follower joins and CN
registration in the entrypoints, and the substructure stack reads the same
password. A FE that starts with empty metadata has a root with no password, and
the chart's `initPassword` job ran only at install. So as soon as FE 0 is up on
empty metadata, before any follower or CN starts, set it:

```bash
kubectl -n starrocks exec lakehouse-starrocks-fe-0 -c fe -- \
  sh -c 'pw="$MYSQL_PWD"; env -u MYSQL_PWD mysql -h127.0.0.1 -P9030 -uroot \
    -e "SET PASSWORD FOR root = PASSWORD(\"$pw\")"'
```

A snapshot restore instead brings back root's password as of the snapshot, so
that command (which logs in with no password) gets `ERROR 1045` there. If the
Secret changed after the snapshot, log in with the snapshot-era password and set
the current one. The old value is `starrocks:root_password` in the applications
stack's config as of the snapshot. Get it with `pulumi config get
starrocks:root_password --stack lakehouse.<env> --config-file <file>`, where
`<file>` is `Pulumi.lakehouse.<env>.yaml` from git at that time. Then pass it on
stdin, so it doesn't show up in a process list:

```bash
printf '%s\n' "$OLD_ROOT_PASSWORD" | kubectl -n starrocks exec -i \
  lakehouse-starrocks-fe-0 -c fe -- sh -c 'read -r old; pw="$MYSQL_PWD";
    MYSQL_PWD="$old" mysql -h127.0.0.1 -P9030 -uroot \
    -e "SET PASSWORD FOR root = PASSWORD(\"$pw\")"'
```

If the Secret did not change, there is nothing to do.

## Path 1: rebuild

Use this when the FE metadata is gone or untrustworthy and nothing hand-made in
`default_catalog` needs to survive. Nothing in Iceberg is touched.

1. While an FE is still up, record the service id the cluster writes under:
   `SELECT storage_path FROM information_schema.cluster_snapshots`. Then
   [stop the cluster](#stopping-the-cluster).
2. Delete every FE PVC (`lakehouse-fe-storage-meta-*` and
   `lakehouse-fe-storage-log-*`) and wait until `kubectl get pvc` no longer lists
   them. A follower that keeps its old meta skips the entrypoint's `--helper`
   join and comes back with the old cluster's state (`fe_entrypoint.sh`,
   `start_fe_with_meta`). Do not `pulumi destroy` the applications stack: it
   owns the shared-data bucket.
3. Set `starrocks:fe_config.replicas` to 1 in the applications stack config,
   `pulumi up` on `applications/starrocks`, then start the operator again
   (`--replicas=1`). The changed replica count makes the operator re-render the
   FE StatefulSet (on QA, FE 0 was scheduled about 35 s later). If the count was
   already 1, scale the FE StatefulSet to 1 by hand. The StatefulSet creates the
   volumes. A local `pulumi up` works for this stack; the diff should be the
   replica count, the FE PodDisruptionBudget (removed at one replica, back at
   step 7) and the k8s provider's kubeconfig.
4. [Set root's password](#setting-roots-password-on-an-empty-fe). Before it, root
   with `MYSQL_PWD` gets `ERROR 1045` and root with no password gets in; after
   it, the reverse.
5. Bring the CNs up: scale the CN StatefulSet back if it is still at zero,
   otherwise delete the CN pods. A CN registers with the FE only when its
   container starts (`cn_entrypoint.sh`), and one that started before step 4
   could not log in. `SHOW COMPUTE NODES` should list them all as alive.
6. A new FE writes under a new service id in the same bucket. `fe.log` names it
   (`get serviceId: <id> by bootstrapService`). The bucket can hold prefixes of
   older clusters too (QA has one from 2026-06), so delete only the id you
   recorded in step 1, never one found by elimination. If step 1 recorded no
   id, skip this step: the newest snapshot in the bucket need not belong to
   the failed cluster, step 2 deleted its `fe.log`, and a prefix left behind
   costs only storage. Otherwise check that the recorded id differs from
   `fe.log`'s new one, and leave the old prefix until the rebuild is verified.
   Then delete it, with the trailing slash so no sibling prefix matches:
   `aws s3 rm --recursive s3://ol-starrocks-lakehouse-<env>/<old_service_id>/`.
   Versioning keeps it recoverable for 14 days.
7. Set the FE replicas back to the stack's configured count (CI runs one) and
   `pulumi up` on `applications/starrocks`. The followers start on empty volumes
   and join through `--helper`.
8. Re-run the substructure SQL. Check first that the stack's Concourse deploy
   job (named below) can run now, because once the Commands are out of state
   the stack has no setup SQL until that job runs. Production's deploy is
   chained on the "[bot] Pulumi ol-substructure-starrocks lakehouse.QA
   deployed." issue in `GH_ISSUES_DEFAULT_REPOSITORY`
   (`ol_concourse/pipelines/constants.py`) being closed, and the QA and
   Production pipelines have a `preview-...` job (topology `preview-gated`).
   Clear whichever gate the job is waiting on.

   The `substructure/starrocks` Command resources are already "created" in
   state and their triggers (where they have any) hash SQL that has not changed,
   so an `up` will not run them against the empty FE. First remove them from
   state (this part runs fine from a laptop), so the next `up` creates them:
   `pulumi state delete --target-dependents <urn>` on each
   `command:local:Command` that is still in state, starting with
   `starrocks-<env>-roles-setup`, which the grant and resource-group Commands
   depend on. Check `pulumi stack --show-urns` afterwards for any left over.
   `--target-dependents` also drops non-Command resources downstream of them
   from state: the keycloak group sync's `OLVaultK8SSecret` and CronJob
   (`group_sync_job.py`), which depend on the group-provider Command. They keep
   running in the cluster, and the next `up` fails on them with AlreadyExists
   after creating the Commands (QA, 2026-12-02). So delete them before the
   deploy, which recreates them:
   `kubectl -n starrocks delete vaultdynamicsecret starrocks-group-sync-starrocks`
   and `kubectl -n starrocks delete cronjob starrocks-group-sync`.

   Then trigger the stack's Concourse deploy job (team `infrastructure`), not a
   laptop `up`: CI is `pulumi-starrocks-substructure-ci` /
   `deploy-ol-substructure-starrocks-lakehouse.ci` on cicd-ci.odl.mit.edu,
   Production is `pulumi-starrocks-substructure` /
   `deploy-ol-substructure-starrocks-lakehouse-production` on cicd.odl.mit.edu,
   and QA's runs on cicd-qa.odl.mit.edu. The Commands run `mysql` wherever
   Pulumi runs, against the FE's internal NLB, which admits the Concourse
   workers but not a laptop. A local `up` fails each Command with `ERROR 2002
   Can't connect` after about nine minutes.
9. Give every consumer a user that exists in the new FE.
   1. Revoke the old leases with `vault lease revoke -prefix
      database-starrocks/creds/`. After a rebuild none of their users exist, so
      each one fails to revoke; force them as in Path 2 step 8.3.
   2. Issue new credentials. VSO renews a lease only at `renewalPercent` (67) of
      its 90 days, so it would not notice the revoke for about 60 days. Recreate
      each VaultDynamicSecret from its own object instead: `kubectl get
      vaultdynamicsecret <name> -o json`, keep `apiVersion`, `kind`,
      `metadata.name`, `namespace`, `labels`, `annotations` and `spec`, delete
      it and `kubectl create` the copy. VSO issues a new lease for it at once.
      The copy can lose empty lists from the spec, and the owning stack's next
      preview then shows them added back (on QA, `transformation.includes: []` on
      the group sync's), which changes nothing.
   3. Make each consumer use them:

      | Consumer | VaultDynamicSecret (namespace, cluster) | Picks up the new user |
      |---|---|---|
      | Superset | `superset-starrocks-creds` (`superset`, data) | `kubectl rollout restart` of `superset`, `superset-worker`, `superset-celerybeat` and `superset-mcp`; `DB_CONNECTION_MUTATOR` reads `STARROCKS_USER`/`STARROCKS_PASS` from the environment |
      | MIT Learn | `starrocks-secrets-dynamic-secret` (`mitlearn`, applications) | its `rolloutRestartTargets` restart Learn's Deployments (on QA, as soon as the copy was created) |
      | MITx Online, Production only (where `mitxonline:vars` sets `STARROCKS_HOST`) | `starrocks-mitxonline-dynamic-secret` (`mitxonline`, applications) | its `rolloutRestartTargets` |
      | OpenMetadata | `openmetadata-connector-starrocks` (`open-metadata`, data) | the next CronOMJob run |
      | Keycloak group sync | `starrocks-group-sync-starrocks` (`starrocks`, data) | the next CronJob run |
      | ol-analytics-api | none: it reads `creds/app` with hvac at startup | `kubectl -n ol-analytics rollout restart deploy/ol-analytics-api-app` |
      | Dagster | none: it requests credentials per run | nothing |

10. Launch `b2b_analytics_starrocks_job` in the `lakehouse` code location, the
    job the `b2b_analytics_starrocks_nightly` schedule runs: the `tag:starrocks`
    dbt models and everything downstream, including `starrocks_mv_refresh`. On
    QA it took under 6 minutes.
11. Restart the schedules and sensors paused in
    [Stopping the cluster](#stopping-the-cluster) and unpause the CN
    ScaledObject. Confirm Superset's StarRocks database connects and the B2B
    dashboards in MIT Learn load.

## Path 2: restore from the cluster snapshot

Use this when hand-made native objects or the exact FE state must come back. It
restores the cluster as of the last snapshot, at most one hour old.

1. Find the service id while an FE is still up:
   `SELECT storage_path FROM information_schema.cluster_snapshots`. If none is
   up, take the prefix in `s3://ol-starrocks-lakehouse-<env>/` holding the
   newest `<service_id>/meta/image/automated_cluster_snapshot_<ms>/`.
2. [Stop the cluster](#stopping-the-cluster). Nothing may touch the bucket
   between here and step 6.
3. If the snapshot you need was already purged (the mistake was snapshotted
   over), page through `aws s3api list-object-versions --prefix <service_id>/`
   and make the older snapshot current again, all by delete markers:
   - remove the delete markers on its image directory
     (`meta/image/automated_cluster_snapshot_<ms>/`, which has to include
     `snapshot_meta.json`);
   - remove every other delete marker outside `meta/image/` dated at or after
     the snapshot's time (`<ms>` in its name), i.e. the tablet, log and metadata
     files vacuumed since;
   - delete every object in newer image directories. The FE picks the newest
     image directory that has a `snapshot_meta.json`.

   On QA that was 9 image files, 705 other files and one newer image directory,
   out of about 410,000 delete markers under the prefix. Each change is undone
   by deleting or restoring a delete marker.
4. Delete the meta and log PVCs of every FE except `lakehouse-starrocks-fe-0`
   and wait until they are gone. FE 0's can stay: the restore deletes its local
   image and BDB directories before it downloads the snapshot.
5. Write `cluster_snapshot.yaml`. Without its `cluster_snapshot` section the FE
   restores from its own local image, which is no use when the meta PVC is lost.
   A path ending in `/meta` makes the FE take the newest complete snapshot under
   it. The volume name has to match the snapshot's. `frontends: []` drops the
   snapshot's follower records (`RestoreClusterSnapshotMgr.updateFrontends`
   leaves them when the key is absent), so FE 0 comes up as a group of one.
   `compute_nodes` is left out: the CN pods keep their host names, so the
   snapshot's CN records still match them.

   ```yaml
   cluster_snapshot:
     cluster_snapshot_path: s3://ol-starrocks-lakehouse-<env>/<service_id>/meta
     storage_volume_name: builtin_storage_volume
   frontends: []
   storage_volumes:
     - name: builtin_storage_volume
       type: S3
       location: s3://ol-starrocks-lakehouse-<env>
       properties:
         - key: aws.s3.region
           value: us-east-1
         - key: aws.s3.use_aws_sdk_default_behavior
           value: "true"
   ```

6. Start FE 0 in restore mode. The FE reads
   `/opt/starrocks/fe/conf/cluster_snapshot.yaml` and restores when started with
   `--cluster_snapshot` or with `RESTORE_CLUSTER_SNAPSHOT=true` in its
   environment. `fe_entrypoint.sh` passes neither and links into `conf/` only the
   files of the operator's FE ConfigMap, so patch the stopped FE StatefulSet
   directly. With the operator stopped nothing reverts it, and no Pulumi change is
   needed:

   ```bash
   kubectl -n starrocks create configmap restore-cluster-snapshot \
     --from-file=cluster_snapshot.yaml
   kubectl -n starrocks patch sts lakehouse-starrocks-fe --type=json -p '[
     {"op": "add", "path": "/spec/template/spec/volumes/-",
      "value": {"name": "restore-snapshot",
                "configMap": {"name": "restore-cluster-snapshot"}}},
     {"op": "add", "path": "/spec/template/spec/containers/0/volumeMounts/-",
      "value": {"name": "restore-snapshot",
                "mountPath": "/opt/starrocks/fe/conf/cluster_snapshot.yaml",
                "subPath": "cluster_snapshot.yaml"}},
     {"op": "add", "path": "/spec/template/spec/containers/0/env/-",
      "value": {"name": "RESTORE_CLUSTER_SNAPSHOT", "value": "true"}}]'
   kubectl -n starrocks scale sts/lakehouse-starrocks-fe --replicas=1
   ```

   `fe.log` should show `FE start to restore from a cluster snapshot`, the
   snapshot it downloaded, and `FE finished to restore from a cluster snapshot`.
7. When FE 0 is up and `SHOW FRONTENDS` lists only it, remove the three
   additions from the StatefulSet (a JSON patch `remove` at each one's index;
   `kubectl get sts lakehouse-starrocks-fe -o json` shows them) and delete the
   ConfigMap. Starting the operator does not remove them (see
   [Stopping the cluster](#stopping-the-cluster)), and left in place every
   restart restores again. Applying the `remove` patch rolls FE 0, which then
   starts from the restored metadata. Start the operator; the CN StatefulSet
   stays at zero as long as the `StarRocksCluster` resource doesn't change, so
   run no `pulumi up` on `applications/starrocks` until step 9. The CN HPA, where
   there is one instead of a paused ScaledObject, also writes to that resource,
   so check `kubectl get sts lakehouse-starrocks-cn` before and after step 8 and
   scale it back to zero if it has come up. If the
   Secret changed after the snapshot,
   [set root's password](#setting-roots-password-on-an-empty-fe) with the
   snapshot-era one.
8. Bring authorization back to now while the CNs are still at zero, so nothing
   can read data yet. The restored FE has the users, grants, catalogs and
   settings of the snapshot (in CI the snapshot interval came back as it was at
   snapshot time), and Pulumi state was not rewound with it, so a plain
   `pulumi up` changes nothing.
   1. Run Path 1 step 8 (gate check, Command state reset, Concourse deploy).
   2. Replaying the Commands restores what the code grants. It revokes only
      the layer grants that `lake_grants` tracks, `ol_instructor`'s
      `default_catalog` read and the serving roles' old `ALL DATABASES`
      grants (`_serving_revokes_sql`), so a grant made by hand after
      the code ran comes back with the snapshot. Compare `SHOW GRANTS FOR ROLE
      <role>` for each custom role, and `SHOW GRANTS FOR` each non-Vault user,
      with the SQL the deploy just ran, and revoke anything extra.
   3. Retire every restored Vault user. `vault list
      sys/leases/lookup/database-starrocks/creds/<role>` lists lease IDs, not
      user names, so revoke them all with `vault lease revoke -prefix
      database-starrocks/creds/`. A lease whose user isn't in the restored FE
      fails to revoke; confirm the user is absent (`SHOW USERS`), then revoke
      that lease with `vault lease revoke -force -prefix <lease-id>` (`-force`
      requires `-prefix`). Drop any `v-` user still listed afterwards.
   4. Do Path 1 step 9 from its second sub-step (the leases are already
      revoked), which issues every consumer a new user.

   Writers stay paused until step 10.
9. Scale the CN StatefulSet back to the `StarRocksCluster`'s CN replicas; the
   CNs start with empty local caches and register with the restored FE (in CI
   the snapshot's CN record matched the pod's host name). Then scale the FE
   StatefulSet by hand to the stack's configured count. The CR still holds that
   count, so neither `pulumi up` nor the operator will do it. The new followers
   start with empty PVCs (step 4), so they join through the entrypoint's
   `--helper` path.
10. Check `SHOW DATABASES`, the b2b MVs' row counts and `SHOW RESOURCE GROUPS`,
    then restart the schedules and sensors and unpause the CN ScaledObject.
    Restoring into a different bucket or cluster needs every file under the
    old storage path copied first, plus a
    `compute_nodes` section from StarRocks' `conf/cluster_snapshot.yaml`
    template.

## Limitations

- Cluster Snapshot is a Beta feature in StarRocks 4.1 and keeps one snapshot.
- `ADMIN SET AUTOMATED CLUSTER SNAPSHOT OFF` deletes that snapshot from S3. The
  Pulumi Command that turns snapshots on has no delete step for this reason, so
  removing it from the stack leaves snapshots on. Only bucket versioning brings
  a snapshot back after an OFF.
- Ad-hoc native tables created between the last snapshot and the failure are
  lost on either path.
- The AuditLoader plugin (`starrocks_audit_db__`, user `ol_audit_loader`, where
  `starrocks:audit_loader_enabled` is set) is installed by the substructure
  stack from a zip that applications/starrocks mounts on every FE from a Secret
  (`/opt/starrocks/fe/ol-plugins/auditloader.zip`). Path 1 loses the install
  record and the loader user. Step 8 of Path 1 re-runs the substructure Commands
  that depend on roles-setup, which includes the AuditLoader ones, and brings
  both back. Path 2 keeps them, and a follower restored onto a new PVC still
  finds the zip.
- A snapshot is a point-in-time copy of the shared-data bucket's own view. It is
  not a backup against losing the bucket. Versioning covers deleted objects for
  14 days. Deleting the bucket itself is blocked only by its non-empty state.
