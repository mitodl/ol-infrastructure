"""Grafana metric alert rule groups (Prometheus/Mimir).

Migrated from grafana-alerts/cortex-rules/ (previously synced via cortextool).

Three-stage evaluation pipeline per rule
-----------------------------------------
Grafana-managed alert rules cannot use a bare PromQL expression as a condition
the way the Mimir ruler API can. Instead each rule needs:

  Stage A — instant PromQL query against the per-environment Mimir datasource.
             The PromQL already contains the threshold (e.g. "< 1.0"), so it
             returns a non-empty result set only when the condition is met.
  Stage B — reduce: passes each series returned by A through unchanged
             (reducer "last" on a single instant value is a no-op numerically).
  Stage C — threshold: fires per-series when B's value is > 0.

Stages B and C use "reduce"/"threshold" expressions rather than a single
"classic_condition", specifically so each matching series keeps its own
labels (cluster, namespace, pod, container, ...) on the resulting alert
instance. A classic condition instead collapses every matching series into
one alertname-only instance with no labels at all -- see
https://grafana.com/docs/grafana/latest/alerting/alerting-rules/templates/examples/
("You cannot use $labels ... if you are using classic conditions"). This
silently broke every `{{ $labels.x }}` reference in every rule's annotations
until fixed (all alerts fired with "[no value]" in place of the real labels).

no_data_state="OK"
-------------------
Every EKS rule has a cluster label selector baked into its PromQL expression
(e.g. cluster=~".*-(ci|qa)"). Each Grafana Cloud stack queries its own Mimir
tenant, which only has metrics from the matching environment's clusters. When
the selector returns no data (e.g. the production filter on the CI stack),
no_data_state="OK" keeps the rule silent instead of surfacing a NoData alert.

exec_err_state
---------------
Distinct from no_data_state: this fires on a query-evaluation *failure* (e.g.
a transient datasource blip), not on an empty result set. Left unset, it
silently defaults to Grafana's "Alerting" -- a datasource hiccup then pages
like a real incident on every affected rule. Every rule here sets it
explicitly: "OK" for warning-tier rules (going silent during an error is an
acceptable trade), "KeepLast" for critical-tier rules (holds the rule's last
known state through the error instead of either paging on a blip or going
silent through a genuine ongoing incident). See eks_general.py's docstring
for the incident that prompted this.

Sub-modules
-----------
  eks_general  — Source: grafana-alerts/cortex-rules/eks_general.yaml
  linux_host   — Source: grafana-alerts/cortex-rules/linux-host.yaml
  apisix_edge  — New in 2026-08. Per-host 5xx rate at the APISIX edge.
  dagster_pgbouncer
               — New in 2026-08. Dagster's PgBouncer pool: aggregate connection
                 headroom against the max_db_connections cap, queued clients,
                 and exporter health. Depends on the
                 pgbouncer_exporter sidecar added to the dagster stack in #5426.
                 Pairs with log_rules/dagster_database.py, which covers the
                 client side of the same relationship -- nothing here can see a
                 client that fails before it becomes a connection.
  dagster_control_plane
               — New in 2026-08. What that pool exists to serve: daemon
                 heartbeat staleness, stuck queued runs, run failure share, and
                 sensor/schedule tick failures, off the SQL exporter added in
                 #5476. Thresholds measured against five post-storm days on
                 data-production rather than chosen; see the module docstring
                 for why that window and not a plain "last 7 days".
  synthetic_monitoring
               — Imported 2026-08 from three hand-made UI rules. Unlike the
                 others it takes no folder_uid: its rules live in the Synthetic
                 Monitoring plugin's folder, not the one created here.
  witan        — New in 2026-08. The shared witan MCP service: the share of tool
                 calls that fail (the only continuous signal for a lost
                 `council` graph, since neither health endpoint can see one),
                 the nightly omnigraph compaction, CronJobs that have never
                 succeeded at all -- the gap eks_general.py's staleness rules
                 document and deliberately leave open -- and omnigraph-server
                 left scaled to 0 replicas, which DeploymentUnavailable*
                 excludes. Pairs with
                 log_rules/witan.py, which catches the same lost graph at boot
                 without needing traffic.
  otel_service_red
               — New in 2026-09. Whole-service p95 latency and 5xx-ratio
                 alerting on http_server_duration_milliseconds, the app's own
                 MeterProvider metric rather than trace-derived spanmetrics or
                 an edge/blackbox view. Pairs with
                 dashboards/service_red.py -- see that module and this one's
                 own docstring for why metrics rather than traces.
  otel_trace_pipeline
               — New in 2026-09. The trace pipeline itself: a service whose
                 SERVER spans stop reaching Tempo, and the tail sampler's
                 buffer and early-drop counters. The complement to
                 otel_service_red, which cannot see a service that has
                 stopped exporting at all.
  clickhouse   — New in 2026-09. The shared LLMOps ClickHouse cluster behind
                 Opik: server and Keeper health, replication, insert pressure,
                 disk, and the daily SQL backup's staleness. Off the Altinity
                 operator's exporter plus Keeper's own endpoint; see the
                 module docstring for which names were verified live.
  starrocks    — New in 2026-10. The StarRocks lakehouse: FE leader and
                 scrape loss, safe mode, FE volume, compaction score and
                 failures, query internal-error share, load rejections,
                 shared-data (S3) failures, replay lag and CN memory. Off the
                 FE/CN ServiceMonitors' allowlisted families; pairs with
                 dashboards/starrocks_overview.py.
  cert_manager — New in 2026-10. ClusterIssuer and Certificate readiness,
                 overdue renewals, and missing cert-manager metrics. Replaces
                 the ACME log rules in log_rules/cert_manager.py, which paged
                 on controller restarts.
  vector_edxapp_tracking
               — New in 2026-09. Source: grafana-alerts#9, recreated here rather
                 than merged there. edxapp tracking-log delivery off the Vector
                 sidecar's own metrics (PodMonitor added in #4822): source
                 silence, S3 sink errors, and no-bytes-delivered.
  alloy_pipeline
               — New in 2026-10. An Alloy instance whose config reload was
                 rejected and that is running its last good config. New pods
                 on the rejected config crash-loop and are caught by
                 PodCrashLoopingCritical; this covers the pods that keep
                 running, which nothing else alerted on during the
                 2026-10-23 log gap.
  open_metadata
               — New in 2026-11. OMJob main pods that have stopped starting,
                 which is what the omjob-operator looks like after its heap
                 runs out: Running, zero restarts, nothing reconciled.
  telemetry_archive
               — New in 2026-11. The self-hosted telemetry archive (ADR-0014):
                 writers dropping the archive's copy of a log stream, the
                 Loki compactor not applying retention, and the PDC agents
                 Grafana Cloud reads through. Ticket tier throughout; the
                 archive never pages and is never a rule's datasource.
  mit_learn_nextjs_memory
               — New in 2026-12. The MIT Learn Next.js JS heap floor (heap
                 used after major GC) above 70% of the V8 heap limit, off the
                 app's OTLP runtime metrics. Pairs with
                 dashboards/mit_learn_nextjs_memory.py.
  marimo_published_apps
               — New in 2026-12. Published marimo notebook apps on the data
                 cluster: per-app crash loops, OOM loops, Failed and
                 long-Pending pods (to #devops-warnings, not Rootly), and the
                 published-apps namespace's ResourceQuota nearly full.
"""

import json

from pulumi import ResourceOptions
from pulumiverse_grafana import alerting
from pulumiverse_grafana.oss.folder import Folder

from ol_infrastructure.infrastructure.grafana_alerting.metric_rules import (
    alloy_pipeline,
    apisix_edge,
    cert_manager,
    clickhouse,
    dagster_control_plane,
    dagster_pgbouncer,
    eks_general,
    linux_host,
    marimo_published_apps,
    mit_learn_nextjs_memory,
    open_metadata,
    otel_service_red,
    otel_trace_pipeline,
    starrocks,
    synthetic_monitoring,
    telemetry_archive,
    vector_edxapp_tracking,
    witan,
)

# Every Grafana Cloud stack provisions its own Mimir datasource with this same
# generic UID. The per-stack slug (e.g. grafanacloud-mitolci-prom) is only the
# datasource *name*; referencing it as a UID fails with "data source not found".
_MIMIR_DATASOURCE_UID = "grafanacloud-prom"


def _rule_data(expr: str, mimir_uid: str) -> list[alerting.RuleGroupRuleDataArgs]:
    """Build the three-stage data pipeline for a single alert rule."""
    return [
        # Stage A: run the PromQL expression against Mimir.
        alerting.RuleGroupRuleDataArgs(
            ref_id="A",
            datasource_uid=mimir_uid,
            relative_time_range=alerting.RuleGroupRuleDataRelativeTimeRangeArgs(
                from_=600, to=0
            ),
            model=json.dumps(
                {
                    "datasource": {"type": "prometheus", "uid": mimir_uid},
                    "expr": expr,
                    "instant": True,
                    "intervalMs": 1000,
                    "maxDataPoints": 43200,
                    "refId": "A",
                }
            ),
        ),
        # Stage B: reduce (per series, labels preserved -- unlike a classic
        # condition). "last" is a no-op on an instant query's single point.
        alerting.RuleGroupRuleDataArgs(
            ref_id="B",
            datasource_uid="-100",  # "-100" is Grafana's internal UID for expressions
            relative_time_range=alerting.RuleGroupRuleDataRelativeTimeRangeArgs(
                from_=600, to=0
            ),
            model=json.dumps(
                {
                    "type": "reduce",
                    "datasource": {"type": "__expr__", "uid": "-100"},
                    "expression": "A",
                    "conditions": [
                        {
                            "evaluator": {"type": "gt", "params": []},
                            "operator": {"type": "and"},
                            "query": {"params": ["A"]},
                            "reducer": {"type": "last", "params": []},
                            "type": "query",
                        }
                    ],
                    "reducer": "last",
                    "refId": "B",
                }
            ),
        ),
        # Stage C: threshold, per series -- fires when B's value is > 0.
        alerting.RuleGroupRuleDataArgs(
            ref_id="C",
            datasource_uid="-100",
            relative_time_range=alerting.RuleGroupRuleDataRelativeTimeRangeArgs(
                from_=600, to=0
            ),
            model=json.dumps(
                {
                    "type": "threshold",
                    "datasource": {"type": "__expr__", "uid": "-100"},
                    "expression": "B",
                    "conditions": [
                        {
                            "evaluator": {"type": "gt", "params": [0]},
                            "operator": {"type": "and"},
                            "query": {"params": []},
                            "type": "query",
                        }
                    ],
                    "refId": "C",
                }
            ),
        ),
    ]


def create(resource_opts: ResourceOptions) -> None:
    """Create all Grafana metric alert rule groups."""
    mimir_uid = _MIMIR_DATASOURCE_UID

    alerts_folder = Folder(
        "infrastructure-alerts-folder",
        title="Infrastructure Alerts",
        uid="infrastructure-alerts",
        opts=resource_opts,
    )

    def rd(expr: str) -> list[alerting.RuleGroupRuleDataArgs]:
        return _rule_data(expr, mimir_uid)

    eks_general.create(alerts_folder.uid, rd, resource_opts)
    linux_host.create(alerts_folder.uid, rd, resource_opts)
    apisix_edge.create(alerts_folder.uid, rd, resource_opts)
    dagster_pgbouncer.create(alerts_folder.uid, rd, resource_opts)
    dagster_control_plane.create(alerts_folder.uid, rd, resource_opts)
    witan.create(alerts_folder.uid, rd, resource_opts)
    clickhouse.create(alerts_folder.uid, rd, resource_opts)
    cert_manager.create(alerts_folder.uid, rd, resource_opts)
    starrocks.create(alerts_folder.uid, rd, resource_opts)
    otel_service_red.create(alerts_folder.uid, rd, resource_opts)
    otel_trace_pipeline.create(alerts_folder.uid, rd, resource_opts)
    vector_edxapp_tracking.create(alerts_folder.uid, rd, resource_opts)
    alloy_pipeline.create(alerts_folder.uid, rd, resource_opts)
    open_metadata.create(alerts_folder.uid, rd, resource_opts)
    telemetry_archive.create(alerts_folder.uid, rd, resource_opts)
    mit_learn_nextjs_memory.create(alerts_folder.uid, rd, resource_opts)
    marimo_published_apps.create(alerts_folder.uid, rd, resource_opts)
    # No folder_uid: these rules live in the Synthetic Monitoring plugin's own
    # folder rather than the one created above. See the module docstring.
    synthetic_monitoring.create(rd, resource_opts)
