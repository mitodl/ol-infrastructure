"""Grafana log-based alert rule groups (Loki/LogQL).

Migrated from grafana-alerts/loki-rules/ (previously synced via cortextool).

Three-stage evaluation pipeline per rule
-----------------------------------------
Same pattern as metric_rules, but Stage A queries the Loki datasource with a
LogQL metric expression instead of PromQL:

  Stage A — LogQL metric query against the per-environment Loki datasource.
             Must be metric-producing (count_over_time, rate, etc.) with the
             threshold baked in so it returns no rows when the condition is
             not met.

             EXCEPTION: witan.py's ``_no_bindings_expr`` deliberately returns
             a real, visible 0 in the healthy case instead of omitting the
             row -- ``sum(...) == 0`` alone would return a row carrying 0 and
             never fire against Stage C's ``last(A) > 0`` below, so it is a
             PRODUCT (line count when the condition is met, 0 when it isn't)
             rather than a bare comparison. Do not read that shape as
             violating this contract; it is the one rule that has to return a
             value either way, by construction of Stage C's threshold.
  Stage B — reduce: passes each series returned by A through unchanged.
  Stage C — threshold: fires per-series when B's value is > 0.

Stages B and C use "reduce"/"threshold" expressions rather than a single
"classic_condition", specifically so each matching series keeps its own
labels on the resulting alert instance -- a classic condition instead
collapses every matching series into one label-less instance, silently
breaking every `{{ $labels.x }}` reference in every rule's annotations (all
alerts fired with "[no value]" in place of the real labels). See
https://grafana.com/docs/grafana/latest/alerting/alerting-rules/templates/examples/

Differences from the original YAML
------------------------------------
- Bare log stream queries (no aggregation) are wrapped in
  count_over_time([5m]) > 0 to make them metric-producing. Affected rules:
  KeycloakInternalError, KeycloakSAMLAssertionDecryptError, KeycloakServerError.
- Expressions without a threshold have > 0 appended so Stage A returns no rows
  when the count is zero. Affected rules:
  OCWStudioContentSyncInvalidPassword{NonProd,Prod}.
- no_data_state="OK" is set on all rules. Each Grafana Cloud stack has its own
  Loki tenant; rules filtered to production clusters return no data on CI/QA
  stacks and vice versa. OK keeps those rules silent rather than surfacing
  NoData alerts.
- exec_err_state is set explicitly on every rule, same reasoning as
  metric_rules: left unset it silently defaults to "Alerting", so a
  transient datasource blip pages like a real incident. "OK" for
  warning-tier rules, "KeepLast" for critical-tier rules. See
  metric_rules/eks_general.py's docstring for the incident that prompted
  this.

Sub-modules
-----------
  admin_actions — OpenMetadata, Airbyte and Studio actions the December 2026
                 attacker used. Not a migration; written 2026-12-23.
  apisix_oidc  — OIDC callback failure rate at the gateway. Not a migration;
                 written 2026-08-14 against the APISIX access log.
  cert_manager — Source: grafana-alerts/loki-rules/cert-manager.yaml
  dagster_database — Dagster's own rate of failed connections to its metadata
                 database. Not a migration; written 2026-08-18 to cover the
                 client-side half of a failure that metric_rules/
                 dagster_pgbouncer.py structurally cannot see.
  edxapp       — Source: grafana-alerts/loki-rules/edxapp-logs.yaml
  exfil_dns    — Pods looking up request-capture, paste and tunnel services, from
                 CoreDNS's query log. Not a migration; written 2026-12-22 after
                 the December 2026 compromise. Sees only clusters with
                 eks:coredns_query_logging on.
  heroku       — Source: grafana-alerts/loki-rules/heroku-logs.yaml
  mit_learn    — Source: grafana-alerts/loki-rules/mit-learn.yaml
  omnigraph_versions — Per-graph omnigraph cleanup backlog: projected plan
                 time over an hour, and more than 5,000 versions added in a
                 day. Not a migration; written 2026-10-28 against the
                 omnigraph-version-census CronJob's logfmt lines. QA and
                 Production stacks only.
  opik_clickhouse — opik-backend queries refused by its ClickHouse quota or
                 concurrency limit (QUOTA_EXCEEDED,
                 TOO_MANY_SIMULTANEOUS_QUERIES). Not a migration; written
                 2026-11-04 after
                 llmops_quota refused trace writes on 2026-11-03. Carries
                 service="clickhouse" for Rootly attribution.
  vault        — Source: grafana-alerts/loki-rules/vault.yaml
  witan        — Cedar denial rate. Not a migration; written 2026-08-24.
                 Parses with `decolorize` first, because omnigraph writes
                 ANSI escapes between a field name and its value and a line
                 filter on a field silently matches nothing. Also omnigraph
                 0.13's blocked-graph line at startup (2026-10-13), a line
                 filter on message text, which carries no escapes.
                 Also the CI indexer writing zero cross-repo bindings across
                 a whole cycle (2026-09-01), which reads witan's own plain
                 stdout and needs no decolorize. QA and Production stacks
                 only: CI ships no logs to its Loki tenant.
"""

import json

from pulumi import ResourceOptions
from pulumiverse_grafana import alerting
from pulumiverse_grafana.oss.folder import Folder

from ol_infrastructure.infrastructure.grafana_alerting.log_rules import (
    admin_actions,
    apisix_oidc,
    cert_manager,
    dagster_database,
    edxapp,
    exfil_dns,
    heroku,
    mit_learn,
    omnigraph_versions,
    opik_clickhouse,
    vault,
    witan,
)

# Every Grafana Cloud stack provisions its own Loki datasource with this same
# generic UID. The per-stack slug (e.g. grafanacloud-mitolci-logs) is only the
# datasource *name*; referencing it as a UID fails with "data source not found".
_LOKI_DATASOURCE_UID = "grafanacloud-logs"


def _rule_data(expr: str, loki_uid: str) -> list[alerting.RuleGroupRuleDataArgs]:
    """Build the three-stage data pipeline for a single log alert rule."""
    return [
        # Stage A: run the LogQL metric expression against Loki.
        alerting.RuleGroupRuleDataArgs(
            ref_id="A",
            datasource_uid=loki_uid,
            # Grafana copies queryType from the model up to the data envelope;
            # omitting it here shows as a perpetual diff on every preview.
            query_type="range",
            relative_time_range=alerting.RuleGroupRuleDataRelativeTimeRangeArgs(
                from_=600, to=0
            ),
            model=json.dumps(
                {
                    "datasource": {"type": "loki", "uid": loki_uid},
                    "expr": expr,
                    "queryType": "range",
                    "refId": "A",
                    "intervalMs": 1000,
                    "maxDataPoints": 43200,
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
    """Create all Grafana log-based alert rule groups."""
    loki_uid = _LOKI_DATASOURCE_UID

    log_alerts_folder = Folder(
        "log-alerts-folder",
        title="Log Alerts",
        uid="log-alerts",
        opts=resource_opts,
    )

    def rd(expr: str) -> list[alerting.RuleGroupRuleDataArgs]:
        return _rule_data(expr, loki_uid)

    admin_actions.create(log_alerts_folder.uid, rd, resource_opts)
    apisix_oidc.create(log_alerts_folder.uid, rd, resource_opts)
    cert_manager.create(log_alerts_folder.uid, rd, resource_opts)
    dagster_database.create(log_alerts_folder.uid, rd, resource_opts)
    edxapp.create(log_alerts_folder.uid, rd, resource_opts)
    exfil_dns.create(log_alerts_folder.uid, rd, resource_opts)
    heroku.create(log_alerts_folder.uid, rd, resource_opts)
    mit_learn.create(log_alerts_folder.uid, rd, resource_opts)
    omnigraph_versions.create(log_alerts_folder.uid, rd, resource_opts)
    opik_clickhouse.create(log_alerts_folder.uid, rd, resource_opts)
    vault.create(log_alerts_folder.uid, rd, resource_opts)
    witan.create(log_alerts_folder.uid, rd, resource_opts)
