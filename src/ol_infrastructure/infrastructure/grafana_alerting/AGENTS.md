# grafana_alerting — architecture reference

This Pulumi program manages alerting and uptime monitoring for MIT Open Learning.
It replaces two legacy systems:
- **Pingdom (manual)** → Pingdom checks managed via a Pulumi dynamic provider (`pingdom_checks.py`)
- **grafana-alerts repo + cortextool** → Grafana-managed alert rules and Alertmanager config

Grafana Synthetic Monitoring was evaluated as an alternative for uptime checks but
ruled out due to cost (~$3,200/month at 4 probe regions × 1-minute polling cadence).

---

## Grafana Cloud stacks

There are three separate Grafana Cloud stacks, one per environment:

| Stack | Secrets file |
|---|---|
| CI | `src/bridge/secrets/grafana_cloud/api.ci.yaml` |
| QA | `src/bridge/secrets/grafana_cloud/api.qa.yaml` |
| Production | `src/bridge/secrets/grafana_cloud/api.production.yaml` |

Every stack provisions its own Mimir and Loki datasources under the same
generic UIDs: `grafanacloud-prom` (Mimir) and `grafanacloud-logs` (Loki).
The per-stack slugs shown in the UI (e.g. `grafanacloud-mitolci-prom`) are
datasource *names*, not UIDs — using them as UIDs fails with
"data source not found".

Each stack has its own Mimir metrics backend, its own Alertmanager, and its own
set of Grafana-managed alert rules. The Pulumi stacks (CI, QA, Production) map
1:1 to the Grafana Cloud stacks.

Secrets files must be encrypted with SOPS before committing:
```
sops --encrypt --in-place src/bridge/secrets/grafana_cloud/api.<env>.yaml
```

---

## Alert pipeline (end to end)

```
Grafana Alloy (on EKS / EC2)
    │  scrapes metrics and ships to Mimir
    ▼
Mimir (per-stack metrics storage, exposed as a Prometheus datasource)
    │  Grafana evaluates RuleGroup rules against Mimir every N seconds
    ▼
Grafana Alertmanager
    │  matches fired alerts against the NotificationPolicy route tree
    ▼
Rootly webhook  ──or──  Slack (#devops-warnings)
```

**Grafana-managed vs Mimir ruler-managed rules**

The old cortextool approach pushed rules directly to Mimir's ruler API. Rules
were evaluated inside Mimir independently of Grafana. This program uses
Grafana-managed rules instead (`alerting.RuleGroup`), where Grafana itself
evaluates rules by querying Mimir as a datasource. The end result (alerts →
Alertmanager → Rootly) is identical; only the evaluation path differs.

**CloudWatch alerts (out of scope here)**

RDS and ElastiCache components across many app stacks emit CloudWatch alarms
that route to SNS topics (`OpsGenie_Critical_Notifications` /
`OpsGenie_Warning_Notifications` — misleadingly named, actually webhook to
Rootly). That path is independent of Grafana and is managed in
`src/ol_infrastructure/infrastructure/monitoring/`.

---

## File structure

| File | Responsibility |
|---|---|
| `__main__.py` | Provider bootstrap only. Reads secrets, creates provider, delegates to submodules. |
| `alertmanager.py` | Contact points (Rootly, Slack, oblivion drop sink) and the notification policy route tree. Translates `grafana-alerts/alertmanager.yaml`. |
| `metric_rules/` | Package. Grafana-managed alert rule groups for Prometheus/Mimir metrics. Migrated from `grafana-alerts/cortex-rules/`. |
| `metric_rules/base.py` | Mimir datasource UIDs, two-stage pipeline helper, folder creation, delegates to sub-modules. |
| `metric_rules/eks_general.py` | EKS workload alert rules (replicas, node readiness, crash loops, OOM, job failures, CronJob staleness, HPA). |
| `metric_rules/linux_host.py` | Linux host alert rules (CPU, memory, disk usage). |
| `metric_rules/apisix_edge.py` | Per-host 5xx rate at the APISIX edge (`apisix_http_status`). Two windows (fast cliff / slow creep) with a minimum-traffic gate. Currently unlabelled → `oblivion` while calibrating. |
| `metric_rules/dagster_pgbouncer.py` | Dagster's PgBouncer pool (`pgbouncer_*`, from the exporter sidecar added in #5426). Aggregate connections against the derived `max_db_connections` cap, clients queued behind it, and exporter health. The denominator is read from `pgbouncer_databases_max_connections` rather than hardcoded, because the cap differs per environment. Everything here is pool-side; the client side lives in `log_rules/dagster_database.py`. |
| `metric_rules/witan.py` | The shared witan MCP service. The share of MCP tool calls that fail (`witan_tool_calls_total`) is the only *continuous* signal for a lost `council` graph — omnigraph skips a graph it cannot open, so the pod stays Ready and `/healthz` returns 200 while every request against it fails, and neither health endpoint can be made deeper without converting backend slowness into frontend death. Also holds a 36h staleness rule for the *nightly* omnigraph-optimize (`eks_general.py`'s slow bucket puts it at 15 days) and the never-succeeded-at-all CronJob case that `eks_general.py` documents as a gap, scoped to the witan/omnigraph namespaces so it does not page for the pre-existing open-metadata pair. |
| `metric_rules/cert_manager.py` | cert-manager's own view of its resources (`certmanager_*`, from the controller ServiceMonitor enabled in `infrastructure/aws/eks/cert_manager.py`): ClusterIssuer not Ready, Certificate not Ready for 1h, renewal more than 2 days overdue, and a `CertManagerMetricsMissing` guard, since the others read NoData as OK. Replaced the `ACME client for issuer not initialised` log rules, which paged on controller restarts. |
| `metric_rules/clickhouse.py` | The shared LLMOps ClickHouse cluster behind Opik. Server and replication rules read the Altinity operator exporter's `chi_clickhouse_*` series; Keeper rules read Keeper's own endpoint. Several exporter series exist only once non-zero, so `increase()` alone misses their first appearance; the module docstring covers the workaround. Every rule carries `service="clickhouse"`, which the Rootly Grafana Production Service Route matches to `LLMOps - ClickHouse`. |
| `metric_rules/starrocks.py` | The StarRocks lakehouse, off the FE/CN ServiceMonitors' allowlisted families plus kube-state-metrics. FE leader loss, no FE scraped, safe mode, FE volume and a compaction score past 500 are a production Critical plus a CI/QA Warning; membership, CN registration, internal-error share, rejected loads, compaction, shared-data (S3) failures, replay lag and CN memory are Warning. Every rule carries `service="starrocks"`, which the Rootly Grafana Production Service Route matches to `Data Platform - StarRocks`; the production alert source sets that label to Medium urgency, so StarRocks posts to #devops-warnings and pages nobody (routing spec §1.2). |
| `metric_rules/synthetic_monitoring.py` | MIT Learn probe rules for the Next.js origin, the API health endpoint, and the homepage: two availability windows (`probe_success`) plus a latency rule (`probe_all_duration_*`) per check. Imported from hand-made UI rules; lives in the Synthetic Monitoring **plugin's** folder, so it takes no `folder_uid`. The latency rules sit alongside the plugin's own `HTTPRequestDurationTooHighAvg` rather than adopting it — its threshold lives in SM UI config, not in the rule. |
| `metric_rules/otel_trace_pipeline.py` | The trace pipeline itself, all to `#devops-warnings`. `TempoServiceSilent` fires when a service had SERVER spans in `traces_spanmetrics_calls_total` in the 24h before the last 24h and none since; it covers every service but cannot catch one that never emitted. `TempoServiceNeverSeen` covers that: it joins `kube_deployment_labels`' `label_ol_mit_edu_otel_service_name` (stamped on webapp Deployment metadata by `OLApplicationK8s` from `OTEL_SERVICE_NAME` / `OPENTELEMETRY_SERVICE_NAME`) against 24h of SERVER spans. The label metric exists only because `substructure/aws/eks/grafana.py` lists `deployments=[ol.mit.edu/otel-service-name]` in KSM's `metricLabelsAllowlist` *and* `kube_deployment_labels` in `clusterMetrics.kube-state-metrics.metricsTuning.includeMetrics` (the chart's default allowlist drops it); removing either silences the rule rather than breaking it. Deployments without the label (non-`OLApplicationK8s` webapps, apps with no OTel config) are not checked. Both rules are SERVER-only because event-driven celery workers go days without a task. Also the tail sampler's buffer (`sampling_traces_on_memory` over half of `numTraces`) and `sampling_trace_dropped_too_early_total`. |
| `metric_rules/alloy_pipeline.py` | `AlloyComponentUnhealthy`: a k8s Alloy pod reporting unhealthy components for 30m (`alloy_component_controller_running_components`, cluster-scraped series only; Alloy on EC2 does not export it), which is what a rejected config reload looks like on a pod that keeps running its last good config. New pods on the rejected config crash-loop instead and are caught by `PodCrashLoopingCritical`. Added after the 2026-10-23 to 10-26 log gap, when a backtick selector in `substructure/aws/eks/grafana.py` stopped log collection on every new node. To `#devops-warnings`. |
| `metric_rules/open_metadata.py` | `OpenMetadataIngestionStalled`: no OMJob main pod (`om-ingest-.+-main`) has started in `open-metadata` for 3h, from `max_over_time(kube_pod_start_time[7d])` so deleted pods still count. The threshold relies on the hourly `om-ingest-team-keycloak-sync` CronOMJob; the rest are daily or weekly and leave a 17h overnight gap. Added after the omjob-operator ran out of heap in production (2026-10-30, 2026-11-04) and QA (2026-11-03) and stayed Running with zero restarts, so no CronOMJob ran. Catches stalls without an OOM too. To `#devops-warnings`. |
| `metric_rules/mit_learn_nextjs_memory.py` | `MitLearnNextjsHeapFloorHigh`: a Next.js pod's JS heap floor (`ol_v8js_memory_heap_used_after_gc_bytes`, heap used after major GC) above 70% of `ol_v8js_memory_heap_limit_bytes` for 15m. A rising floor is a leak heading for GC storms and an OOM crash, so this fires while there is still time to take a heap snapshot. Both sides are `max by (instance)` because a container restart keeps the pod's `instance`. The threshold is uncalibrated: the metric is new in mitodl/mit-learn#4424. To `#devops-warnings`. Pairs with `dashboards/mit_learn_nextjs_memory.py`. |
| `metric_rules/marimo_published_apps.py` | Published marimo notebook apps (bare pods marimo-operator creates for each `MarimoNotebook` in the `marimo` namespace on the data cluster). Per-app `MarimoNotebookCrashLooping`, `MarimoNotebookOOMKilled` (3+ OOM restarts in an hour, which the crash-loop rule misses once the kubelet's 10-minute back-off reset kicks in; crash-looping pods that match it are left to it), `MarimoNotebookFailed` (eviction; the v0.3.0 operator never replaces a Failed pod) and `MarimoNotebookPending` (15m) join `kube_pod_owner{owner_kind="MarimoNotebook"}` for a `notebook` label and go to `#devops-warnings`, not Rootly, because each app is one author's code; the generic `PodCrashLooping*` and `PodOOMKilled*` rules exclude the namespace. `MarimoPublishedAppsQuotaNearlyFull` (any quota resource over 90%) is a plain warning to Rootly. Every selector is scoped to `cluster=~"data-.*"`. The operator Deployment is left to `DeploymentUnavailable*`. |
| `log_rules/` | Package. Grafana-managed alert rule groups for log queries. Migrated from `grafana-alerts/loki-rules/`. |
| `log_rules/base.py` | Loki datasource UIDs, two-stage pipeline helper, folder creation, delegates to sub-modules. |
| `log_rules/admin_actions.py` | The OpenMetadata, Airbyte and Studio actions the December 2026 attacker used: automation workflow, bot, bot token and user writes (OpenMetadata's request log); connector definition, connector builder, secret store and dataplane token calls, plus source and destination changes on the API host or through the public API (the APISIX access log); a course archive Studio refused as unsafe, and more than 10 course imports in an hour (Studio's Celery log). One request fires, unless nothing shows the caller signed in (the gateway answered it, or the answer was 401, 404, 405, 415 or 502 to 504): Warning in CI/QA, Critical in Production. Calls to the Airbyte paths the gateway blocks, which include creating a custom connector, raise only `AirbyteBlockedActionWarning`, because anybody can make them. The logs don't name the user, and an Airbyte call from another pod isn't seen because it doesn't pass through APISIX. The two data platform Critical names are matched in `saas/rootly` so they page outside business hours. |
| `log_rules/apisix_oidc.py` | Per-host OIDC callback 500 rate (`/.apisix/redirect`) from the APISIX access log — a rate over callback *requests*, not over users. Two windows (fast regression / chronic condition) with a minimum-callback gate. Currently unlabelled → `oblivion` while calibrating. |
| `log_rules/cert_manager.py` | cert-manager DNS challenge presentation failures. |
| `log_rules/dagster_database.py` | Dagster's own rate of failed connections to its metadata database, counted from the retry line its Postgres wrapper logs. Two windows (fast storm / chronic bleed), same shape as `apisix_oidc.py`. The client-side counterpart to `metric_rules/dagster_pgbouncer.py`: a client that cannot allocate a source port never becomes a connection PgBouncer counts, so the pool-side rules read healthy throughout. Neither is redundant with the other. |
| `log_rules/edxapp.py` | edxapp application log alert rules (500 errors, Redis OOM, credential issues, forum timeouts, SAML). |
| `log_rules/exfil_dns.py` | A pod looking up a request-capture, paste or tunnel service (requestcatcher, webhook.site, paste.rs, ngrok, interactsh and similar), from CoreDNS's query log. One lookup fires: Warning in CI/QA, Critical in Production, both to Rootly. The exception is paste and file-drop sites in applications-production, which are a Warning because learner notebooks run there. Covers only clusters with `eks:coredns_query_logging` on, and only lookups through CoreDNS: a pod that connects to an IP address or asks another resolver is not seen. The Production rule's name is matched in `saas/rootly` so it pages outside business hours. Add an incident's domains to `PASTE_DOMAINS` or `CAPTURE_AND_TUNNEL_DOMAINS` in `lib/exfiltration_domains.py` (only the second pages from applications-production). The DNS firewall in `infrastructure/aws/network` blocks the same lists, except paste sites in the applications VPC. |
| `log_rules/heroku.py` | Heroku application log alert rules (invalid AWS keys, OCW Studio, Keycloak). |
| `log_rules/mit_learn.py` | MIT Learn and MITx Online 5xx error rate alert rules. |
| `log_rules/omnigraph_versions.py` | The omnigraph cleanup backlog per graph, read from the hourly `omnigraph-version-census` CronJob's logfmt lines (`applications/omnigraph/version_census.py`). `OmnigraphCleanupPlanOverBudget*` fires when a graph's table version count x 0.15s passes an hour, and `OmnigraphVersionGrowth*` when a graph adds more than 5,000 versions in 24h. Both `channel=devops-warnings`. Thresholds and the measurements they come from are in the module docstring. QA and Production only, like `log_rules/witan.py`. |
| `log_rules/opik_clickhouse.py` | opik-backend logging ClickHouse `QUOTA_EXCEEDED` (Code 201) or `TOO_MANY_SIMULTANEOUS_QUERIES` (Code 202): queries refused by `llmops_quota` or `max_concurrent_queries_for_user` on the `opik` user (`applications/clickhouse/__main__.py`). Refused trace and span batch writes return 500; the Opik SDK retries twice within about 20 s and then drops the batch, so sustained refusals mean lost traces. `QUOTA_EXCEEDED` is Production Critical and CI/QA Warning, since a quota refuses until its hour ends; `TOO_MANY_SIMULTANEOUS_QUERIES` is Warning everywhere, since a burst can clear within the SDK's retries. All are `> 0` over 10 minutes with `for_=0m`. Carries `service="clickhouse"`, so Rootly attributes it to `LLMOps - ClickHouse` like `metric_rules/clickhouse.py`. Written after 2026-11-03, when opik-backend logged 5,837 `QUOTA_EXCEEDED` exceptions against the hourly `queries` cap over two hours. |
| `log_rules/vault.py` | Vault secret-absent and auth-failure alert rules. |
| `log_rules/witan.py` | Cedar denial rate, and omnigraph 0.13's `graph blocked during startup` line — the boot-time half of the lost-graph signal, which unlike `metric_rules/witan.py` needs no traffic but only speaks when a pod starts. Also the CI indexer writing zero cross-repo bindings across a whole cycle. **The Cedar rule parses with `decolorize` first**: omnigraph-server is a Rust `tracing` binary that writes ANSI escapes *between* a field name, its `=` and its value even off a tty, so `|= "allowed=false"` matches nothing and returns a confident zero rather than an error. The blocked-graph rule is a line filter on message text, which carries no escapes. Not deployed to the CI stack: operations-ci runs no log collector, so CI's Loki tenant is empty and the rules could only ever read NoData. |
| `dashboards/` | Package. Grafana dashboards. |
| `dashboards/base.py` | Shared panel-builder helpers, folder creation, delegates to sub-modules. |
| `dashboards/datasources.py` | Mimir/Loki/Tempo datasource ref constants, importable directly by sub-modules without a circular import through `base.py`. |
| `dashboards/user_journey.py` | Generic renderer: one dashboard per user-facing capability, scoped to that capability's endpoints and split by `service_version` for before/after release comparison. Takes journeys as data, so it is not edited to add one. |
| `dashboards/journeys.py` | The journey definitions (`Journey` / `JourneyStep`). Append here to cover another product capability. |
| `dashboards/keycloak_overview.py` | General service-health overview across all realms: logins, JVM, HTTP, DB pool, GC, JDBC cache, plus raw error/warning log tails. |
| `dashboards/keycloak_olapps_realm.py` | Holistic authentication-activity view for just the olapps realm -- logins, registrations, token flows, and a per-identity-provider breakdown (success + failure) from Loki. For devs/management, not hardware/JVM. |
| `dashboards/mit_learn_nextjs_memory.py` | Leak triage for the MIT Learn Next.js server, from the app's OTLP runtime metrics (`frontends/main/src/runtime-metrics.ts` in learn-frontend): the JS heap floor after major GC and heap by V8 space (a JS leak), V8-tracked external memory, native memory outside V8 (RSS minus committed heap minus external), V8 native/detached contexts and global handles, and GC time and pauses. Filters OTel series on `instance` (the pod name the app sets as `service.instance.id`) and the cAdvisor panel on `pod`. In "Application Performance". |
| `dashboards/starrocks_overview.py` | StarRocks lakehouse service health: FE quorum and JVM, queries/errors/latency by catalog, CN capacity and data cache, and the shared-data S3 path. Reads only the families kept by the ServiceMonitor allowlists in `applications/starrocks/__main__.py`; a panel on any other StarRocks family renders empty until that allowlist grows. |
| `dashboards/witan_memory.py` | Whether witan's stored memories reach sessions: the share of first task claims that carried a memory, how many people read them, and the surfaced memories themselves so their relevance can be judged. Reads Loki, because `witan_tool_calls_total` undercounts rare tools and memory tools are the rare ones. Raw read counts include the web UI's 30-second polling, so people is the reliable figure. |
| `pingdom_checks.py` | Pingdom uptime checks via Pulumi dynamic provider. Runs in the production stack only. |
| `release_markers.py` | The `concourse-release-markers` service account (no basic role, only `fixed:annotations:reader` and `fixed:annotations:writer`) and its token, written to `secret-concourse/infrastructure/grafana_annotations` for the k8s app Production deploy jobs, which post one organization annotation per release (`ol_concourse/pipelines/infrastructure/k8s_apps/scripts/grafana_release_marker.py`). Runs in the production stack only. |
| `AGENTS.md` | This file. |

---

## Submodule API

Each top-level module exports a single `create(...)` function. `__main__.py`
calls them in order. No global state is shared between modules; everything
needed is passed as a parameter.

```python
alertmanager.create(grafana_secrets: dict, resource_opts: ResourceOptions)
metric_rules.create(resource_opts: ResourceOptions)
log_rules.create(resource_opts: ResourceOptions)
dashboards.create(resource_opts: ResourceOptions)
pingdom_checks.create(api_token: Input[str], integration_ids: list[int])
```

Within `metric_rules/` and `log_rules/`, each sub-module receives the folder
UID and a pre-bound `rd(expr)` helper from its package `base.py`:

```python
# sub-module signature (metric_rules/* and log_rules/*)
create(folder_uid: Input[str], rd: Callable[[str], list[RuleGroupRuleDataArgs]], resource_opts: ResourceOptions)
```

`metric_rules/synthetic_monitoring.py` is the one exception — it omits
`folder_uid` because its rules must stay in the Synthetic Monitoring plugin's
folder (`grafana-synthetic-monitoring-app`), which Pulumi references but does not
create. The folder UID is half a rule group's import identity, so moving those
rules into "Infrastructure Alerts" would destroy and recreate them, losing their
alert-state history and any live silences.

Within `dashboards/`, each sub-module receives the folder UID, whichever
panel-builder helpers it actually uses, and a `create_dashboard` helper from
`base.py` -- not every sub-module takes every helper; `base.py` passes only
the ones each `create(...)` signature declares:

```python
# sub-module signature (dashboards/*) -- example using every available helper
create(folder_uid, timeseries_panel: Callable[..., dict], bar_gauge_panel: Callable[..., dict], stat_panel: Callable[..., dict], gauge_panel: Callable[..., dict], logs_panel: Callable[..., dict], row_panel: Callable[..., dict], create_dashboard: Callable[..., None], resource_opts: ResourceOptions)
```

---

## Alert rule design (metric_rules/ and log_rules/)

Each Grafana-managed rule uses a two-stage data pipeline:

- **Stage A** — instant PromQL query against the Mimir datasource. The
  expression already encodes the threshold (e.g. `< 1.0`), so it returns a
  non-empty result set only when the condition is met.
- **Stage B** — classic condition: fires when the row count of A is > 0.

`no_data_state="OK"` is set on all rules. EKS rules have cluster-label filters
baked into the PromQL (e.g. `cluster=~".*-(ci|qa)"`). Each Mimir tenant only
holds metrics from its own environment's clusters, so the filter returns no
data on non-matching stacks. `OK` keeps those rules silent rather than showing
a confusing NoData state.

### Adding a new metric alert rule

1. Open the relevant file in `metric_rules/` (`eks_general.py` for EKS
   workload rules, `linux_host.py` for host-level rules, or a new file for
   a new category).
2. Add a new `alerting.RuleGroupRuleArgs(...)` entry to the appropriate
   `alerting.RuleGroup`. If the rule belongs to a new group, create a new
   `alerting.RuleGroup` resource.
3. Use `rd(expr)` to build the two-stage data pipeline from a PromQL expression.
4. Set `for_`, `labels`, `annotations`, and `no_data_state` to match the
   original YAML.

### Adopting a rule that was created in the UI

Rule groups import with `{{ folderUID }}:{{ title }}`, where `title` is the rule
*group* name, not the rule name.

**Export the Grafana credentials first.** `pulumi import` resolves the resource
against the CLI's *default* provider rather than the explicit `grafana.Provider`
that `__main__.py` builds, and passing `--provider` does not change that. Without
configuration it fails with:

```
the Grafana client is required for this resource.
Set the auth and url provider attributes
```

Give the default provider the same credentials the program reads:

```
export GRAFANA_URL="$(sops -d src/bridge/secrets/grafana_cloud/api.production.yaml | yq -r '.grafana_url')"
export GRAFANA_AUTH="$(sops -d src/bridge/secrets/grafana_cloud/api.production.yaml | yq -r '.grafana_api_token')"

pulumi stack select Production
pulumi import grafana:alerting/ruleGroup:RuleGroup \
  <pulumi-resource-name> "<folder-uid>:<rule-group-name>"
```

Importing through the default provider does not strand the resource there: the
next `pulumi preview` shows the group as an update under the program's own
provider, not a replacement. Check that it does before applying.

Import the group before the first `pulumi up` that declares it — an apply
against an undeclared existing group fails as already-exists rather than
adopting it.

Two things to check first:

1. **What else is in the group.** Import adopts the whole group, and any rule in
   it that the code does not declare is deleted on the next apply. Check with
   `GET /api/v1/provisioning/folder/{folderUid}/rule-groups/{group}`.
2. **Pin each rule's `uid`** to the value it already has. Without it the
   provider assigns a fresh one, which orphans the rule's alert-state history,
   breaks live silences, and dead-links the Grafana URL embedded in every past
   Rootly alert.

Between the import and the first apply, every preview of the stack reports the
imported group as `~ update` with `diff: ~disableProvenance,rules`, on an
otherwise-empty diff and regardless of what the preview was actually run for.
That is the pending adoption showing itself, not drift: `rules` is the live
hand-made rule against what the code now declares, and `disableProvenance` is
unset in the imported state against the provider's `false` default. Both settle
on the first apply and do not re-diff, so `disable_provenance` does not need
setting explicitly in code.

The three MIT Learn synthetic-monitoring groups were misread this way in
2026-08 and filed as UI drift about to be silently reverted. The rules' own
version history (`GET /api/v1/provisioning/alert-rules/{uid}/versions`) settled
it: across all three, the only human edits were the original 2026-04 creation
and two self-reverted experiments (a 24-second pause/unpause, a trailing slash
on an instance label put back 9 minutes later). Nothing hand-tuned existed to
lose. **Read that endpoint before assuming a rule was edited in the UI** — it
names the author and timestamp of every version, and distinguishes a real hand
edit from an adoption that has not been applied yet.

After the first apply the rules report `provenance: "api"` and the Grafana UI
refuses to edit them, so UI-originated drift cannot recur for an adopted group.
Changes should therefore be made through this program, although another client
with provisioning-API access can still modify the group.

### Adding a new log alert rule

Same pattern, but open the relevant file in `log_rules/` and use a LogQL
expression. The expression must be metric-producing (use `count_over_time`,
`rate`, `sum`, etc. with a threshold baked in). Bare log stream queries must
be wrapped: `count_over_time({...} |= "pattern" [5m]) > 0`.

---

## Dashboards (dashboards/)

Each Grafana dashboard is its own file, one dashboard per file -- not one
file per product/platform. `metric_rules/` and `log_rules/` group several
related *rules* into one file per category (`eks_general.py`, `heroku.py`);
dashboards don't follow that grouping, because a single growing "keycloak.py"
holding every current and future Keycloak dashboard just recreates the same
"one file for everything in this topic" problem the `dashboards/` package
(vs. a single `dashboards.py`) already exists to avoid.

**Naming**: `<system>_<what-it-shows>.py`, e.g. `keycloak_olapps_realm.py`.
The `<system>` prefix (`keycloak`, in this case) is shared across every
dashboard for that system so they sort and grep together, but each distinct
dashboard -- a different concern, a different realm, whatever varies -- gets
its own file under that same prefix rather than being added to an existing
one. A second Keycloak dashboard about something unrelated (say, session
counts) would be `keycloak_session_counts.py`, not a new function inside
`keycloak_olapps_realm.py`.

### Panel-builder helpers (base.py)

| Helper | Panel type | Use for |
|---|---|---|
| `_timeseries_panel` | `timeseries` | Rate/count-over-time graphs. Pass `expr`/`legend_format` for a single query series, or `queries=[{"expr": ..., "legend_format": ...}, ...]` for more than one series in the same panel (e.g. p50/p95/p99 latency, or GC pause time + count by cause) -- each becomes its own lettered target. Never split a single measure with two different *units* across `queries` on one panel (e.g. seconds + a raw count) -- that reproduces the dual-axis anti-pattern in a single-axis panel; use two panels instead. |
| `_bar_gauge_panel` | `bargauge` | A ranked or windowed-total breakdown by label (e.g. `topk(5, ...)`, or a `$__range`-windowed total). |
| `_stat_panel` | `stat` | A single current/windowed number (pod count, error %, average GC pause time). |
| `_gauge_panel` | `gauge` | A bounded ratio with thresholds, e.g. an availability SLO (`min`/`max` default to 0/1, `unit` defaults to `percentunit`). |
| `_logs_panel` | `logs` | Raw log-line display (e.g. an error/warning tail). Defaults to the Loki datasource since a Mimir target makes no sense for this panel type. |
| `_row_panel` | `row` | A visual section divider between groups of panels. Pass the `y` gridPos it sits at; give it `title=""` for an unlabeled top row. |

All of the above except `_logs_panel`/`_row_panel` take a `unit` param --
`_gauge_panel` defaults it to `"percentunit"` (it's built for ratios), the
rest default to `"short"`. Set it explicitly for anything that isn't a plain
count: `"percentunit"` for ratios, `"s"` for durations, `"bytes"` for memory.

**`_timeseries_panel`'s legend defaults to summing every series across the
graph window** ("Total: ..."), which is only meaningful for a genuine
non-overlapping interval count -- e.g. a Loki `count_over_time(...
[$__interval])` panel, where each rendered point is a distinct bucket and
the buckets' sum equals the true total for the selected range. It is
**not** meaningful for a `rate()`/`irate()`-derived series (`logins/min`,
an error rate, GC pause time/count by cause): each rendered point is a
per-second rate sampled at the display resolution, so summing them
together is rate x sample-count rather than a real total, and the number
changes with Grafana's query step/`$__rate_interval` even though nothing
about the underlying data changed -- these need an explicit reducer too.
Nor is it meaningful for a gauge -- anything that's an instantaneous
reading rather than an accumulating count (memory used, connection-pool
size, CPU usage, a hit ratio) -- summing hundreds of samples produces a
number with no physical meaning: a heap panel summed to "1.73 TiB" against
a real 2.5 GiB max, `percentunit` CPU usage summed past 3000%.
`percentunit`/`percent` and duration (`s`) units already default to `mean`
automatically since both are near-universally gauge- or rate-like. **For
every other gauge-like or rate-derived panel, pass `legend_calc`
explicitly** -- `"max"` for a memory/capacity panel (peak usage is the
number that matters), `"mean"` or `"last"` for others. When adding a new
`_timeseries_panel` call, ask whether the underlying metric is a
non-overlapping interval count (`sum` is fine) or a rate/gauge (pass
`legend_calc`) before shipping it.

Tempo is queried by exactly one dashboard: `user_journey`'s database-work row,
via `_traceql_timeseries_panel` in `base.py` and `TEMPO_DATASOURCE_REF`.

The reason it is only one is worth keeping. An earlier version of
`keycloak_activity.py` also queried Tempo, pairing a sampled TraceQL request
count against an exhaustive Loki event count in one panel ("attempts vs
errors"). That comparison was structurally misleading -- Tempo only sees the
tail-sampled subset, Loki sees every event -- and was scrapped rather than
fixed. **Prefer Prometheus/Loki, both exhaustive, over Tempo for any
request-volume panel.** Tempo earns its place only where the question is
structural rather than volumetric: `user_journey` uses it to count Postgres
child spans under a request span, which no metric exposes, and states the
sampling bias on the panels rather than comparing a sampled count against an
exhaustive one.

Three Tempo constraints found the hard way (2026-09-17/18, production stack):

- Its responses carry an `exemplar` frame beside every series frame, and
  Grafana's server-side expression engine rejects the mixed frame set. A
  `$A / $B` math node over two TraceQL metrics queries fails with
  `sse.dependencyError` even though both return 200 alone, and `exemplars: 0`
  does not suppress the extra frames. A panel needing a ratio of two TraceQL
  queries has to be two panels.
- TraceQL's double-quoted strings interpret escape sequences, so a span name
  holding a backslash (`GET ^logout\/?$`) fails with `invalid char escape`.
  Use a backtick (raw) string for any attribute carrying a URL pattern.
- A TraceQL *metrics* query is capped at 25 hours: `metrics query time range
  exceeds the maximum allowed duration of 25h0m0s`. A panel inheriting a wider
  dashboard range renders blank, with the error reachable only by inspecting
  the panel, so keep the dashboard default under the cap. Do **not** reach for
  a panel-level `timeFrom` to escape it: the override resolves to
  `now-24h`..`now` wherever the dashboard's window sits, so on a past range it
  renders a populated panel answering a different question, and Grafana ignores
  it entirely when the dashboard range is absolute -- which is what zoom-out,
  drag-select and (with "Lock time range" on) shared links produce. Blank is
  the better failure here.

### Template variables

A dashboard that needs to filter by realm or restrict Loki queries to
one cluster declares its own `templating.list` entries directly in
`_dashboard_json(...)` -- there's no shared helper for this, since the
variable's datasource and query differ per dashboard. Follow the pattern in
`keycloak_overview.py`: `type: "query"`, `multi: True`, `includeAll: True`,
`current: {"text": "All", "value": "$__all"}`, so the default view shows
everything and a viewer can narrow it. A `$realm` variable queries Mimir
(`label_values(keycloak_user_events_total{namespace="keycloak"},realm)`); a
`$cluster` variable queries Loki
(`label_values({service_namespace="keycloak"},k8s_cluster_name)`)
since that's confirmed to carry the label -- don't add `cluster=~"$cluster"`
to a Micrometer/Prometheus query without first confirming that metric
family actually carries a `cluster` label (`keycloak_user_events_total`
doesn't), since a missing label on a non-default variable value silently
returns no data rather than erroring.

### Cloud/archive source dropdowns

`_create_dashboard` passes every dashboard through
`datasources.with_source_selector`, which repoints each Cloud Mimir/Loki
reference at a `$metrics_source` / `$logs_source` dropdown (Cloud by default,
the telemetry archive for ranges past Cloud's 31 days) and adds only the
dropdowns a dashboard uses. Tempo is untouched; the archive has no traces. The
vendored ClickHouse dashboards get the same dropdown through their own
`DS_PROMETHEUS` variable. Metrics carry the same names and labels on both
backends. **Log selectors must use only labels both backends index**:
`service_name`, `service_namespace`, `k8s_cluster_name`, plus a container as the
pair `container=~"x|", k8s_container_name=~"x|"`. `namespace`, `cluster` and a
lone `container` exist only on Cloud and render the archive panel empty;
`test_dashboard_source_selector.py` fails on them.

### Adding a new dashboard

1. Add `dashboards/<system>_<what_it_shows>.py` with a `_dashboard_json(...)`
   builder and a `create(folder_uid, ...helpers..., create_dashboard,
   resource_opts)` function, matching the signature in
   [Submodule API](#submodule-api) above. Take only the panel-builder helpers
   this dashboard actually calls -- an unused parameter fails lint (`ARG001`).
2. Use the helpers above rather than building panel dicts by hand, so
   styling stays consistent across dashboards. They default to the shared
   Mimir datasource; for a Loki-backed panel, pass
   `datasource_ref=LOKI_DATASOURCE_REF` (import from `datasources.py`, not
   `base.py`, to avoid a circular import). Prefer
   counting straight from Loki over deriving a Prometheus counter via an
   Alloy `stage.metrics` block: a `metric.counter` only exists once
   incremented, so a low-volume counter's first-ever appearance is invisible
   to PromQL's increase() (no prior sample to diff against), and it gets
   evicted and reset after any gap longer than `max_idle_duration` -- both
   silently undercount. LogQL's `count_over_time` reads directly from
   Loki's stored lines at query time: no persistent counter state, so
   neither failure mode applies.
3. Import the new sub-module in `base.py` and call its `create(...)` from
   `base.create(...)`, passing the shared folder UID and whichever helpers
   its signature declares.
4. Dashboards are filed in per-subject folders, created in `base.create()`:
   `"Keycloak"` (`keycloak-dashboards`), `"Application Performance"`
   (`application-performance-dashboards`), `"ClickHouse"`
   (`clickhouse-dashboards`), `"StarRocks"` (`starrocks-dashboards`),
   `"User Journeys"` (`user-journey-dashboards`) and `"Witan"`
   (`witan-dashboards`). If a new dashboard belongs
   to none of them, add another `Folder` there rather than widening an
   existing one to hold something it has nothing to do with.

   "User Journeys" is scoped by user-facing capability rather than by system,
   so a dashboard belongs there only if its subject is a product capability
   whose cost spans several services. Adding one means appending a `Journey`
   to `journeys.py`; `user_journey.py` renders whatever is in that list and
   does not need editing.

---

## Pingdom uptime checks (pingdom_checks.py)

Pingdom checks are account-wide resources managed via a Pulumi dynamic provider
that wraps the Pingdom v3 REST API. They run from the **production Pulumi stack
only** to avoid creating duplicate checks across CI/QA/Production stacks.

- **Production checks** (`alert_sensitivity="high"`): 2 probe regions (NA + EU), 1-minute polling
- **Non-production checks** (`alert_sensitivity="low"`): 1 probe region (NA), 1–5 minute polling

Checks labelled `env: production` carry `pingdom_integration_ids`, which is the
Pingdom webhook into Rootly's "Pingdom" alert source; every other check carries
none. That source gives High urgency to anything whose payload is not
`importance_level: LOW`, and `GET /checks/{id}` returns no severity field to set
it with, so an integration on a QA or RC check would page the on-call.

The integration ID must be one Pingdom accepts on `PUT /checks/{id}`. The value
originally in the secret (`12483531`) is rejected with `Invalid parameter value
'integrationids'`, and every check the migration created on 2026-07-20 ended up
with no integration at all: no uptime check reached Rootly from then until
2026-12-11. `GET /integrations` returns 404, so `142907` was chosen because the
`MITx production login` transaction check carries it and its alerts reach Rootly.
After changing integrations, read a check back (`GET /api/3.1/checks/{id}`) and
confirm `integrationids` holds the value.

Each `_PingdomCheck` resource calls `PUT /checks/{id}` on update and never
deletes a check (see below). On create it first lists the account's checks
and, if one already has the same name, updates that check in place and records
its ID in state; it only calls `POST /checks` when no check has the name, and it
fails if more than one does. That is how the checks created before Pulumi
tracked them get into state: `pulumi import` cannot adopt a Python
dynamic-provider resource (see
[docs/adr/0010-pingdom-checks-unmanaged-in-pulumi-state.md](../../../../docs/adr/0010-pingdom-checks-unmanaged-in-pulumi-state.md)),
so the first `pulumi up` adopts them by name instead. Check names (`job`) must
therefore be unique across the whole Pingdom account, including checks this
module does not declare (`test_pingdom_checks.py` covers the declared ones).

Adopting by name means that when a resource's URN changes (a different
`_resource_name()`, a parent, a type), the new URN adopts the same check ID
the old URN holds, and Pulumi deletes the old URN after creating the new one.
A real delete there would remove every check the refactor touched, so
`_PingdomCheck` sets `retain_on_delete` and the provider has no `delete()`:
Pulumi drops the old URN from state and the check keeps running. The Pulumi
resource name is derived from `job`, and `test_resource_names_are_pinned` fails
if `_resource_name()` changes, since that would show every check as a create
plus a delete in the preview.

### Removing a Pingdom check

Removing an `_SMCheck` (or `pulumi destroy`) only drops the check from Pulumi
state. Delete it in Pingdom afterwards, in the UI or with `DELETE
/api/3.1/checks/{id}`: otherwise it keeps running, a production check keeps
paging Rootly once its target is gone, and it holds one of the plan's check
slots.

The checks deploy through the `grafana-alerting` simple_pulumi pipeline like the
rest of this stack, Production only. `read()` returns the inputs unchanged, so
`pulumi refresh` does not detect a check edited in the Pingdom UI; the next
`pulumi up` overwrites such edits only if the declared inputs changed.

### Adding a new Pingdom check

Add an `_SMCheck(...)` entry to the `_CHECKS` list in `pingdom_checks.py`. Its
`job` is the Pingdom check name. Changing a `job` later depends on the new
name: one that leaves `_resource_name()` unchanged (e.g. a change of case)
renames the check in place; a new name matching another live check adopts that check;
any other new name creates a check, and the old one stays in Pingdom until it
is deleted by hand (see above). Set `alert_sensitivity="high"` for production
services and `"low"` for QA/RC/staging. Set `paused=True` if the target is known to be down at creation
time. The account's plan allows 50 uptime checks: `GET /api/3.1/credits`
reports `defaultchecklimit` and the free slots as `availabledefaultchecks`
(8 on 2026-12-11; `availablechecks` counts extra purchased slots and reads 0).

During the July 2026 migration `create()` sometimes reported failure while the
check was created in Pingdom (the ADR's Issue 2). Because create now matches
by name, re-running the deploy adopts such a check instead of duplicating it.

---

## Notification routing

The notification policy in `alertmanager.py` mirrors the original
`grafana-alerts/alertmanager.yaml` route tree:

1. `channel=devops-warnings` → a pair of Slack contact points by severity.
   `HPAAtMaxReplicas*` uses this route deliberately (see
   `metric_rules/eks_general.py`) to stay off the paging path entirely --
   at-max is a capacity fact, not an incident.
2. `alertname=~Kube.*` → silenced (built-in k8s noise, not actionable).
3. `alertname=~Pod(OOMKilled|CrashLooping)(Warning|Critical)` → Rootly, but
   grouped at the namespace level (root `group_bies` drops to `deployment`,
   no `pod`/`container`) with `group_interval=30m`/`repeat_interval=12h`, so
   a churning workload reports once instead of minting one alert per pod
   name.
4. `severity=warning` → Rootly.
5. `severity=critical` → Rootly.
6. Default (catch-all) → `oblivion` (empty contact point, acts as drop sink).

OpsGenie is no longer active. All actionable alerts route to Rootly.

**Rule 6 is load-bearing, not just a fallback.** A rule carrying no `severity`
label is still evaluated and still recorded in `grafanacloud-alert-state-history`
— it is simply delivered nowhere. `metric_rules/apisix_edge.py` uses that
deliberately, to calibrate new thresholds against real firing data at zero paging
risk; promoting such a rule means adding a `severity` label and nothing else.

That "nothing else" holds only if the rule's resource-identifying label is
already in `NotificationPolicy.group_bies`. A rule aggregating `sum by (X)`
carries `X` as its only such label, and if `X` is missing from that list every
firing instance collapses into one notification group per rule — the bundling
the list exists to prevent. `matched_host` was added there for
`apisix_edge.py`; when adding a rule that groups by a new label, add it too.

The same mechanism silently swallows rules that lost their label *by accident*:
`HTTPRequestDurationTooHighAvg` fired 1,168 times in 30 days into `oblivion`
before anyone noticed (still 333 times in the 14 days to 2026-08-24). When
adding a rule, be explicit about which of the two you mean.

That rule is plugin-owned and stays in `oblivion` deliberately — the latency
signal it carries is now covered by the `- Elevated Request Latency` rules in
`metric_rules/synthetic_monitoring.py`, which reach `#devops-warnings`.

**Route 2 swallows by *name*, not just by missing label.** `alertname =~ Kube.*`
sits above the severity routes and carries `continue_=False`, so any rule whose
name starts with `Kube` goes to `oblivion` no matter what `severity` it carries.
Our own `KubernetesJobFailedWarning`/`Critical` matched it and were undeliverable
for as long as they existed — 254 firings in 30 days on the production stack and
104 on QA, none of which reached Rootly. They are now `WorkloadJobFailed*`.
**Do not name a rule `Kube*` unless you intend it to be silenced**; route 2 is
meant for the built-in kube-state-metrics alerts, not for rules defined here.

---

## Secrets reference

Required keys per secrets file:

```yaml
# All stacks:
grafana_url: https://<stack>.grafana.net
grafana_api_token: <service-account-token>
rootly_bearer_token: <rootly-webhook-bearer-token>
slack_notifications_devops_warnings: <slack-webhook-url>  # required; used by devops-warnings contact points

# Production only (Pingdom checks run from production stack only):
pingdom_api_token: <pingdom-api-token>
pingdom_integration_ids: [<integration-id>, ...]  # attached to env=production checks only; the Rootly webhook
```

---

## Drift detection for the parts Pulumi cannot manage

`bin/alerting-drift-check` asserts live state that no provider can express, so
the only honest control over it is detection:

- Sentry metric detectors. pulumiverse-sentry cannot write a trigger action's
  `settings` blob, so these stay UI-managed and are asserted against
  expectations recorded in the script's `SENTRY_DETECTORS` table. That table is
  currently **empty**: all six detectors were deleted on 2026-08-28 because
  measurement showed none of them could fire. Until the replacement set is
  built, any detector appearing in Sentry is reported as `DRIFT` — it means
  someone created alerting that nothing is checking. Adding an entry to the
  table is how a rebuilt detector comes under assertion.
- The CI/QA Rootly route rules that keep non-production alerts off the paging
  path. Pulumi cannot model a route rule's `enabled` flag; these two sat
  disabled for 19 days with no diff to show for it.
- Contact-point **delivery**, per stack, read from each notifier's own
  last-attempt result. A declared-config == live-config check cannot catch a
  contact point holding a malformed or revoked webhook: every Slack contact
  point here held a JSON-escaped URL for six weeks while `pulumi preview`
  showed no diff. `oblivion` is exempt — its permanent send failure is the
  design.
- Absence: whether any Sentry-sourced alert has reached Rootly at all
  recently, qualified by whether those projects are still emitting errors.
  Every per-object assertion above can pass while nothing is delivered.

Findings come out at three levels. `DRIFT` means live differs from
expectation, and exits 1. `KNOWN` means live matches an expectation that is
itself a filed, unfixed defect — recorded so the check goes red if someone
changes it halfway. `INFO` means not assertable right now, e.g. a contact
point that has never attempted a notification, whose empty error field proves
nothing.

It never repairs. Auto-repairing config a provider cannot fully represent is
how the empty-shell rules got there. The nightly `alerting-drift` Concourse
job (`src/ol_concourse/pipelines/infrastructure/alerting_drift/pipeline.py`)
runs it and opens a PR against `docs/generated/alerting-drift-report.md` when
the report changes.

---

## Phase status (as of 2026-08-05)

- **Phase 5** — Done. The legacy Grafana Concourse pipelines have been deleted:
  `src/ol_concourse/pipelines/infrastructure/grafana_cloud/` (grizzly dashboard
  sync + cortextool cortex/loki rule sync) and the older hand-written YAML
  pipelines `pipelines/infrastructure/{grizzly,cortextool}/`. Alert rules and
  Alertmanager config are now managed solely by this Pulumi program, deployed
  via the `grafana-alerting` simple_pulumi pipeline. Note that the hourly
  CI → QA → Production sync of the `mitodl/grafana-dashboards` repo went away
  with it and has no Pulumi replacement.
- **Phase 6** — Rename SNS topics `OpsGenie_Critical_Notifications` /
  `OpsGenie_Warning_Notifications` to reflect Rootly (cosmetic, low priority).
  Note: renaming an SNS topic changes its ARN and requires updating all
  CloudWatch alarm subscriptions that reference it.
