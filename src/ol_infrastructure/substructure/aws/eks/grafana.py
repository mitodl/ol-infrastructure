# ruff: noqa: E501
from pathlib import Path
from typing import Any

import pulumi_kubernetes as kubernetes
from pulumi import Output, ResourceOptions

from bridge.lib.versions import GRAFANA_K8S_MONITORING_CHART_VERSION
from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Component,
    Services,
    cluster_addon_labels,
)
from ol_infrastructure.lib.pulumi_helper import StackInfo
from ol_infrastructure.lib.telemetry_archive import (
    ARCHIVE_NAMESPACE,
    MIMIR_RULER_URL,
    MIMIR_RULES_LABEL,
    push_target,
)

# The K8sGlobalLabels keys that alert rules join on to tier and route a
# workload's alerts. kube-state-metrics surfaces each as a label_ol_mit_edu_*
# column on kube_<kind>_labels.
_OL_ROUTING_LABEL_KEYS = ",".join(
    f"ol.mit.edu/{field}"
    for field in ("service", "component", "alert_tier", "environment")
)

_READ_VERBS = ["get", "list", "watch"]
# The Alloy chart's default ClusterRole rules minus "configmaps" and "secrets",
# which it grants in every namespace. alloy-logs is a DaemonSet, so with them
# any node holds a token that reads every Secret in the cluster. Re-check these
# against rbac.rules and rbac.clusterRules in the chart's
# collectors/upstream/alloy-values.yaml when bumping it.
_ALLOY_CLUSTER_RULES: list[dict[str, Any]] = [
    {"apiGroups": api_groups, "resources": resources, "verbs": _READ_VERBS}
    for api_groups, resources in (
        (
            ["", "discovery.k8s.io", "networking.k8s.io"],
            ["endpoints", "endpointslices", "ingresses", "pods", "services"],
        ),
        ([""], ["pods", "pods/log", "namespaces"]),
        (["monitoring.grafana.com"], ["podlogs"]),
        (["monitoring.coreos.com"], ["prometheusrules"]),
        (["monitoring.coreos.com"], ["alertmanagerconfigs"]),
        (
            ["monitoring.coreos.com"],
            ["podmonitors", "servicemonitors", "probes", "scrapeconfigs"],
        ),
        ([""], ["events"]),
        (["apps", "extensions"], ["replicasets"]),
        ([""], ["nodes", "nodes/pods", "nodes/metrics"]),
    )
] + [{"nonResourceURLs": ["/metrics"], "verbs": ["get"]}]
_GRAFANA_NAMESPACE = "grafana"
_RELEASE_NAME = "grafana-k8s-monitoring"
# Every Alloy instance the chart creates. The last one is the tail-sampling
# collector, which the chart names after its destination.
_ALLOY_SERVICE_ACCOUNTS = [
    f"{_RELEASE_NAME}-{collector}"
    for collector in (
        "alloy-logs",
        "alloy-metrics",
        "alloy-receiver",
        "alloy-singleton",
        "gc-otlp-endpoint-sampler",
    )
]


def _alloy_subjects() -> list[dict[str, str]]:
    """List every Alloy instance's service account as a binding subject.

    :returns: RBAC subjects, one per Alloy instance.
    :rtype: list[dict[str, str]]
    """
    return [
        {
            "kind": "ServiceAccount",
            "name": service_account,
            "namespace": _GRAFANA_NAMESPACE,
        }
        for service_account in _ALLOY_SERVICE_ACCOUNTS
    ]


def _collector_cluster_access() -> list[dict[str, Any]]:
    """Grant the Alloy instances the cluster-wide reads that discovery needs.

    The operator would create a ClusterRole per instance itself, but for that it
    needs ``bind`` and ``escalate`` on ClusterRoles, which makes its token
    equivalent to cluster-admin.

    :returns: a ClusterRole and its ClusterRoleBinding, for the chart's
        ``extraObjects``.
    :rtype: list[dict[str, Any]]
    """
    name = f"{_RELEASE_NAME}-alloy-collectors"
    return [
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": name},
            "rules": _ALLOY_CLUSTER_RULES,
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": name},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": name,
            },
            "subjects": _alloy_subjects(),
        },
    ]


def _destination_secret_access(destinations: list[str]) -> list[dict[str, Any]]:
    """Let the Alloy instances read the chart's destination Secrets by name.

    Alloy's ``remote.kubernetes.secret`` only issues a GET for one named Secret,
    so the grant needs neither ``list`` nor ``watch``. A Secret that a
    ServiceMonitor names for scrape auth is granted next to that ServiceMonitor
    (see ``applications/edxapp/meilisearch.py``).

    :param destinations: the chart destination names whose Secrets to grant.
    :returns: a Role and its RoleBinding, for the chart's ``extraObjects``.
    :rtype: list[dict[str, Any]]
    """
    name = f"{_RELEASE_NAME}-alloy-destination-secrets"
    metadata = {"name": name, "namespace": _GRAFANA_NAMESPACE}
    return [
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": metadata,
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["secrets"],
                    "resourceNames": [
                        f"{destination}-{_RELEASE_NAME}"
                        for destination in sorted(set(destinations))
                    ],
                    "verbs": ["get"],
                }
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": metadata,
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": name,
            },
            "subjects": _alloy_subjects(),
        },
    ]


# Processors every OTLP destination runs, so the Cloud and archive copies of a
# metric are the same series.
#
# Second half of the unmatched-path collapse in
# applicationObservability.metrics.transforms below. That rewrite leaves one
# datapoint per original path, all with the same labels; sent as-is, each pod
# would push several cumulative histograms into one Mimir series. Summing
# them here yields a single valid cumulative series. It has to live in the
# destination's processor: the chart renders a transform's metric context
# before its datapoint context, so the feature's own transform cannot
# aggregate after it sets.
_OTLP_DESTINATION_METRIC_TRANSFORMS = [
    'aggregate_on_attributes("sum") where IsMatch(name, "^http[.]server[.]")',
]
# Traefik's tracing.otlp exporter (see traefik.py) runs with traceVerbosity:
# detailed on the websecure entrypoint, which spans every internal middleware
# Traefik invokes per request -- including the "Metrics" middleware, which
# does no request-handling work of its own -- it only records Prometheus
# counters/histograms. That made "Metrics" Traefik's single highest-volume
# span, ahead of real GET/POST traffic, with no server.address or other
# diagnostic value (confirmed via Tempo: entry_point is exclusively
# "websecure" on these spans -- they are not the separate :9100
# Prometheus-scrape entrypoint, which carries zero trace volume).
#
# Traefik has no per-middleware trace toggle -- traceVerbosity is
# all-or-nothing for internal middlewares -- so the span has to be dropped
# downstream instead. Traefik's own Prometheus metrics (what this middleware
# actually produces) are unaffected; only the trace span is dropped.
_OTLP_DESTINATION_FILTERS = {
    "enabled": True,
    "traces": {
        "span": [
            'resource.attributes["service.name"] == "traefik" and name == "Metrics"',
        ],
    },
}


def _apisix_cookie_metrics_alloy_config() -> str:
    """
    Alloy River stage blocks that extract cookie header telemetry from APISix
    access logs and emit Prometheus histograms.

    This string is injected into the loki.process "pod_logs" component by the
    k8s-monitoring chart via podLogsViaLoki.extraLogProcessingStages. It runs
    after the standard relabeling stages so retained stream labels (e.g.
    namespace, container, and stream) are already available. There is no
    `service` stream label in this pipeline, only service_name.

    The APISix access log format appends cookie telemetry at the end of each
    line. This pipeline extracts the three numeric fields:
      cookie_bytes=NNN cookie_count=N oidc_session_bytes=NNN

    The stage.metrics blocks emit Prometheus histograms that Alloy exposes on
    its own metrics endpoint (:12345/metrics), from where they are scraped and
    forwarded to Grafana Cloud Prometheus. Alloy prefixes each name with
    `loki_process_custom_`, e.g. loki_process_custom_apisix_cookie_header_bytes.
    Each alloy-logs DaemonSet pod exposes its own histograms, so there is one
    series set per node running an APISix pod, labelled with that Alloy pod's
    instance/pod; aggregate with `sum without (instance, pod)`. host is
    extracted but deliberately not promoted to a label, since that would also
    add it to the Loki stream. Use LogQL (`| logfmt | unwrap cookie_bytes`)
    for per-host breakdowns.

    Privacy: only numeric cookie metrics are extracted; cookie values are never
    logged or extracted.
    """
    return r"""
stage.match {
  selector = "{namespace=\"operations\", container=\"apisix\", stream=\"stdout\"} |= \"cookie_bytes=\""
  pipeline_name = "apisix_cookie_metrics"

  // Extract host, status, and the three numeric cookie fields appended at the
  // end of each APISix access log line. host and status appear early in the
  // line; the cookie fields are always at the tail after request="...".
  stage.regex {
    expression = `.*\bhost=(?P<host>\S+).*\bstatus=(?P<status>\d+).*\bcookie_bytes=(?P<cookie_bytes>\d+)\s+cookie_count=(?P<cookie_count>\d+)\s+oidc_session_bytes=(?P<oidc_session_bytes>\d+)`
  }

  stage.metrics {
    metric.histogram {
      name        = "apisix_cookie_header_bytes"
      description = "Size in bytes of the Cookie request header at the APISix ingress"
      source      = "cookie_bytes"
      buckets     = [256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536]
    }

    metric.histogram {
      name        = "apisix_cookie_count"
      description = "Number of cookies in the Cookie request header at APISix ingress"
      source      = "cookie_count"
      buckets     = [1, 2, 3, 5, 8, 12, 20, 30, 50]
    }

    metric.histogram {
      name        = "apisix_oidc_session_cookie_bytes"
      description = "Size in bytes of the APISix OIDC session cookie only"
      source      = "oidc_session_bytes"
      buckets     = [0, 256, 1024, 2048, 4096, 6144, 8192]
    }
  }
}
"""


def _keycloak_olapps_idp_login_redact_alloy_config() -> str:
    """
    Alloy River stages that redact PII from olapps-realm brokered-login
    events and let the rest of the line through to Loki, so
    dashboards/keycloak_olapps_idp_logins.py can count logins per IdP
    directly from LogQL (count_over_time) instead of from a derived
    Prometheus counter.

    An earlier version of this pipeline extracted a Prometheus counter via
    stage.metrics instead of keeping any log record. That turned out to have
    three compounding problems, all found via live QA testing: (1)
    metric.counter's `source` is required, not optional, to actually
    increment (unset, it looks for a field that never exists and silently
    never fires); (2) `source` alone doesn't attach a label, so a separate
    stage.labels promotion was needed for a per-IdP breakdown; (3)
    max_idle_duration drops and recreates the counter after any gap between
    logins, and because Prometheus's increase() only detects a reset via a
    *decrease* (not a gap), a reset landing on the same value as before it
    silently reports zero increase -- and metric.counter's own first-ever
    appearance (no prior sample to diff against) hits the identical blind
    spot on every single login until a second one confirms a real delta.
    Every fix for one of these surfaced the next. Redacting and keeping the
    actual log line sidesteps all three: count_over_time reads directly from
    Loki's stored lines at query time, so there's no persistent counter
    state to evict, reset, or have a cold start.

    Keycloak's jboss-logging event listener is configured (see
    applications/keycloak/__main__.py) with success-level=info so that
    successful LOGIN/IDENTITY_PROVIDER_LOGIN events reach our logs; that
    setting is all-or-nothing per Keycloak, logging every successful event
    type (CODE_TO_TOKEN, REFRESH_TOKEN, LOGOUT, REGISTER, ...) across every
    realm on the shared instance, not just logins on olapps.

    1. Match INFO-level LOGIN/IDENTITY_PROVIDER_LOGIN events on olapps that
       carry an identity_provider detail (i.e. were actually brokered
       through an external IdP, not a direct username/password login), and
       redact username and identity_provider_identity (the federated email)
       -- the only PII these events carry -- in place. identity_provider
       itself is just an IdP alias (e.g. "touchstone-idp"), not PII, and is
       left untouched so the dashboard can query and group by it. The
       (redacted) line is kept, not dropped.
    2. Drop every other INFO-level org.keycloak.events line: both direct
       (non-brokered) olapps logins, which this dashboard doesn't cover, and
       the rest of the noisy INFO volume (CODE_TO_TOKEN, REFRESH_TOKEN, etc.)
       that success-level=info produces across every realm. The selector
       excludes lines carrying identity_provider=", since those are exactly
       the ones stage 1 already redacted and wants kept.
    3. Match WARN-level LOGIN_ERROR/IDENTITY_PROVIDER_LOGIN_ERROR events on
       olapps that carry an identity_provider detail, and redact username the
       same way. These were never dropped -- WARN/ERROR events are the
       pre-existing failure logs already relied on for debugging (e.g.
       diagnosing a broken IdP integration) -- so this only adds the same
       redaction, not a change in what reaches Loki.

    Each stage's selector independently re-checks the INFO/WARN level
    marker and the olapps realm, rather than relying on another stage
    having already scoped the pipeline, so this is correct regardless of
    stage ordering.
    """
    return r"""
stage.match {
  selector = "{namespace=\"keycloak\", container=\"keycloak\"} |= \"INFO  [org.keycloak.events]\" |= \"realmId=\\\"olapps\\\"\" |~ \"type=\\\"(LOGIN|IDENTITY_PROVIDER_LOGIN)\\\"\" |= \"identity_provider=\\\"\""
  pipeline_name = "keycloak_olapps_login_success_redact"

  // expression's capture group is what gets replaced -- the surrounding
  // username="..." / identity_provider_identity="..." text outside the
  // parens is left as-is and doesn't need to be repeated in `replace`.
  stage.replace {
    expression = `username="([^"]+)"`
    replace    = `[REDACTED]`
  }

  stage.replace {
    expression = `identity_provider_identity="([^"]+)"`
    replace    = `[REDACTED]`
  }
}

stage.match {
  selector = "{namespace=\"keycloak\", container=\"keycloak\"} |= \"INFO  [org.keycloak.events]\" != \"identity_provider=\\\"\""
  action = "drop"
  drop_counter_reason = "keycloak_info_event"
}

stage.match {
  selector = "{namespace=\"keycloak\", container=\"keycloak\"} |= \"WARN  [org.keycloak.events]\" |= \"realmId=\\\"olapps\\\"\" |~ \"type=\\\"(LOGIN_ERROR|IDENTITY_PROVIDER_LOGIN_ERROR)\\\"\" |= \"identity_provider=\\\"\""
  pipeline_name = "keycloak_olapps_login_failure_redact"

  // expression's capture group is what gets replaced -- the surrounding
  // username="..." / identity_provider_identity="..." text outside the
  // parens is left as-is and doesn't need to be repeated in `replace`.
  stage.replace {
    expression = `username="([^"]+)"`
    replace    = `[REDACTED]`
  }

  stage.replace {
    expression = `identity_provider_identity="([^"]+)"`
    replace    = `[REDACTED]`
  }
}
"""


def _apisix_low_value_log_drop_alloy_config() -> str:
    """
    Alloy River stages that drop APISIX log lines nobody reads, measured on
    applications-production over 24h to 2026-10-22 (7.57 GB total):

    - POST /event tracking beacons, ~740 MB/day, almost all
      courses.learn.mit.edu and courses.xpro.mit.edu.
    - CORS OPTIONS preflights, ~420 MB/day, answered by APISIX itself
      (upstream_addr=-).
    - nginx's "Using opentelemetry collector.address with no TLS is a
      security risk" warn, ~30 MB/day, logged on every timer tick and
      admin-API config push.

    Only status < 400 is dropped so failing requests stay visible. Request
    counts per host and status are still in Prometheus via apisix_http_status.

    The selector is namespace/container rather than service: the pipeline has
    no service label, which is also why the apisix_cookie_metrics stage above
    never matches.

    Each regex is anchored at the start of the line and only spans fields the
    server writes. A plain substring match would also hit the client-supplied
    http_user_agent/http_referer later in the line, letting anyone hide a
    request (5xx included) by putting "request_method=OPTIONS status=200" in
    their User-Agent. Field order follows the access log format in
    infrastructure/aws/eks/apisix_official.py.
    """
    access_prefix = (
        r"^time_local=\\\"[^\\\"]*\\\" body_bytes_sent=[0-9]+ bytes_sent=[0-9]+"
        r" client=[^ ]+ host=[^ ]+ remote_addr=[^ ]+ request_id=[^ ]+"
        r" request_length=[0-9]+ "
    )
    return (
        r"""
stage.match {
  selector = "{namespace=\"operations\", container=\"apisix\", stream=\"stdout\"} |~ \""""
        + access_prefix
        + r"""request_method=POST request_time=[^ ]+ request_uri=\\\"/event\\\" status=[1-3][0-9][0-9] \""
  action = "drop"
  drop_counter_reason = "apisix_event_beacon"
}

stage.match {
  selector = "{namespace=\"operations\", container=\"apisix\", stream=\"stdout\"} |~ \""""
        + access_prefix
        + r"""request_method=OPTIONS request_time=[^ ]+ request_uri=\\\"[^\\\"]*\\\" status=[1-3][0-9][0-9] \""
  action = "drop"
  drop_counter_reason = "apisix_cors_preflight"
}

stage.match {
  selector = "{namespace=\"operations\", container=\"apisix\", stream=\"stderr\"} |~ \"^[0-9/]+ [0-9:]+ .warn. [0-9#]+: [*][0-9]+ .lua. utils.lua:[0-9]+: find_and_log..: Using opentelemetry collector.address with no TLS is a security risk, (context: ngx.timer|client: [0-9.]+, server: , request: \\\"PUT /apisix/admin/configs HTTP/1.1\\\", host: \\\"[0-9.:]+\\\", request_id: \\\"[0-9a-f]+\\\")$\""
  action = "drop"
  drop_counter_reason = "apisix_otel_no_tls_warn"
}
"""
    )


def _log_proxy_access_log_drop_alloy_config() -> str:
    """
    Alloy River stage that drops Traefik's 2xx access-log lines for
    log-proxy.odl.mit.edu.

    Fastly and Heroku deliver their logs to vector-log-proxy through the
    operations cluster's Traefik, and every delivery produced a ~1.5 KB JSON
    access-log line -- ~1.9 GB/day on 2026-10-22, most of that Traefik
    stream's volume -- so we were paying to log the delivery of logs we
    already pay to ingest. Only the POST deliveries are matched, so the GET
    Fastly domain-verification challenge on the same host stays logged, and
    non-2xx lines are kept: the 401s are how a Fastly service with a bad or
    rotated token shows up.

    Done here rather than with Traefik's accessLog.filters, which are global
    to the gateway and would drop 2xx lines for every route.
    """
    return r"""
stage.match {
  selector = "{container=\"traefik-gateway-controller\"} |= \"\\\"RequestHost\\\":\\\"log-proxy.odl.mit.edu\\\"\" |= \"\\\"RequestMethod\\\":\\\"POST\\\"\" |~ \"\\\"DownstreamStatus\\\":2[0-9]{2},\""
  action = "drop"
  drop_counter_reason = "log_proxy_2xx_access_log"
}
"""


def _edxapp_waffle_no_request_drop_alloy_config() -> str:
    """
    Alloy River stage that drops edx_toggles' "Flag '...' accessed without a
    request" warning, which edxapp celery workers emit on every waffle flag
    check. On 2026-10-21 it was ~74 GB/day, roughly 40% of all logs Grafana
    Cloud received, and carries no signal.
    """
    return r"""
stage.match {
  selector = "{container=~\"lms-edxapp|cms-edxapp\"} |= \"accessed without a request, which is likely in the context of a celery task\""
  action = "drop"
  drop_counter_reason = "edx_waffle_flag_no_request"
}
"""


def _stdio_mcp_jsonrpc_drop_alloy_config() -> str:
    """
    Alloy River stage that drops the JSON-RPC traffic of ToolHive's stdio MCP
    servers (sentry, aws, context7 in toolhive-swe).

    A stdio server's stdout is the protocol channel, so the kubelet logs every
    message it sends, every tools/call result included. Calls stay visible
    as the ToolHive proxy's audit_event lines. On 2026-12-09 sentry alone
    wrote ~9 MB/h, mostly a ~289 KB tools/list reply every ~30s, over the
    archive Loki's 256 KB line limit.

    Only stdout lines carrying "jsonrpc":"2.0" match. On 2026-12-09 that was
    every stdout line of the stdio servers and none of the streamable-http
    servers (fetch, grafana) in the same namespace.

    "mcp" is the name ToolHive gives every backend container, which
    _backend_resources in applications/toolhive_swe/mcp_servers.py also has
    to match. If that name changes, this drop silently stops matching.
    """
    return r"""
stage.match {
  selector = "{namespace=\"toolhive-swe\", container=\"mcp\", stream=\"stdout\"} |= \"\\\"jsonrpc\\\":\\\"2.0\\\"\""
  action = "drop"
  drop_counter_reason = "stdio_mcp_jsonrpc"
}
"""


def setup_grafana(
    cluster_name: str,
    stack_info: StackInfo,
    k8s_provider: kubernetes.Provider,
    k8s_global_labels: dict[str, str],
    grafana_k8s_monitoring_version: str = GRAFANA_K8S_MONITORING_CHART_VERSION,
):
    """
    Set up Grafana k8s-monitoring resources including Helm chart installation.

    Skips installation for CI tier clusters.

    Args:
        cluster_name: The name of the EKS cluster.
        stack_info: The StackInfo object containing environment information.
        k8s_provider: The Pulumi Kubernetes provider instance.
        k8s_global_labels: The program's shared label dict, merged into each
            workload's routing labels.
        grafana_k8s_monitoring_version: The version of the Grafana k8s-monitoring chart.
    """
    if stack_info.env_suffix.lower() == "ci":
        return

    grafana_vault_secrets = read_yaml_secrets(
        Path(f"vector/grafana.{stack_info.env_suffix}.yaml")
    )
    # Wrapped so the Release's values hold ciphertext in state, not the key.
    grafana_cloud_api_key = Output.secret(
        grafana_vault_secrets["k8s_monitoring_api_key"]
    )
    # The self-hosted telemetry archive (ADR-0014). Logs and OTLP metrics are
    # dual-shipped to it over an OTLP destination of its own, scraped metrics
    # over a second remote write; environments without an archive ship to
    # Grafana Cloud alone.
    archive = push_target(stack_info.env_suffix)

    # Every feature names its destinations (plan D11). Left implicit, the chart
    # fans each feature out to every destination in its ecosystem, so adding a
    # destination would change what every feature ships without a diff here.
    metrics_destinations = ["grafana-cloud-metrics"]
    logs_destinations = ["grafana-cloud-logs"]
    otlp_destinations = ["gc-otlp-endpoint"]
    if archive:
        metrics_destinations.append("archive-metrics")
        logs_destinations.append("archive-otlp")
        otlp_destinations.append("archive-otlp")

    def _labels(component: Component, alert_tier: AlertTier) -> dict[str, str]:
        return cluster_addon_labels(
            base_labels=k8s_global_labels,
            stack_info=stack_info,
            service=Services.grafana_k8s_monitoring,
            component=component,
            alert_tier=alert_tier,
        )

    # The collectors and kube-state-metrics are what every alert rule reads
    # from. Losing one blinds alerting for the cluster without taking anything
    # user-facing down.
    collector_labels = _labels(Component.agent, AlertTier.notify)
    kube_state_metrics_labels = _labels(Component.exporter, AlertTier.notify)
    alloy_operator_labels = _labels(Component.controller, AlertTier.notify)
    # Cost and energy telemetry. A gap in it is a reporting problem.
    cost_exporter_labels = _labels(Component.exporter, AlertTier.ticket)

    kubernetes.helm.v3.Release(
        f"{cluster_name}-grafana-k8s-monitoring-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            name=_RELEASE_NAME,
            chart="k8s-monitoring",
            version=grafana_k8s_monitoring_version,
            namespace=_GRAFANA_NAMESPACE,
            create_namespace=True,
            # Cleaning up after a failed upgrade deletes what that upgrade added.
            # That can include the Role in extraObjects after the operator has
            # already narrowed the Alloy ClusterRoles, leaving restarted
            # collectors unable to read their credentials.
            cleanup_on_fail=False,
            max_history=10,
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://grafana.github.io/helm-charts",
            ),
            values={
                "cluster": {
                    "name": cluster_name,
                },
                # v4: destinations is now a map (keyed by name) instead of an array
                "destinations": {
                    "grafana-cloud-metrics": {
                        "type": "prometheus",
                        "url": "https://prometheus-prod-10-prod-us-central-0.grafana.net./api/prom/push",
                        "auth": {
                            "type": "basic",
                            "username": grafana_vault_secrets[
                                "k8s_monitoring_metrics_username"
                            ],
                            "password": grafana_cloud_api_key,
                        },
                    },
                    "grafana-cloud-logs": {
                        "type": "loki",
                        "url": "https://logs-prod-us-central1.grafana.net./loki/api/v1/push",
                        "auth": {
                            "type": "basic",
                            "username": grafana_vault_secrets[
                                "k8s_monitoring_logs_username"
                            ],
                            "password": grafana_cloud_api_key,
                        },
                    },
                    "gc-otlp-endpoint": {
                        "type": "otlp",
                        "url": "https://otlp-gateway-prod-us-central-0.grafana.net./otlp",
                        "protocol": "http",
                        "auth": {
                            "type": "basic",
                            "username": grafana_vault_secrets[
                                "k8s_monitoring_tracing_username"
                            ],
                            "password": grafana_cloud_api_key,
                        },
                        "metrics": {
                            "enabled": True,
                        },
                        "logs": {
                            "enabled": True,
                        },
                        "traces": {
                            "enabled": True,
                        },
                        "processors": {
                            "tailSampling": {
                                "enabled": True,
                                # The sampler holds every in-flight trace in memory
                                # until decisionWait elapses, then decides.  These
                                # numbers must be sized against real trace volume:
                                # APISIX alone fronts ~280 req/s, and each of those
                                # is a distinct trace.  The previous values (100 /
                                # 10) buffered ~0.4s of traffic, so traces were
                                # evicted before their decision was ever made and
                                # ~98% of them -- including nearly every APISIX root
                                # span -- never reached Tempo.
                                #
                                # decisionWait also has to outlast the slowest
                                # exporter feeding a trace.  APISIX batches spans on
                                # a 2s timeout and the Django BatchSpanProcessor on
                                # 5s, so a 5s window routinely closed before the
                                # gateway's root span arrived, orphaning the trace.
                                "decisionWait": "15s",
                                "numTraces": 50000,
                                "expectedNewTracesPerSec": 1000,
                                # Keep decisions for trace IDs far longer than the
                                # span data itself, so spans that arrive after a
                                # trace has been released from memory inherit the
                                # original decision instead of being re-judged.
                                #
                                # Do NOT raise either of these to 1_000_000 or
                                # above: the chart renders them through Go's %v on a
                                # float64, which switches to scientific notation at
                                # 1e6 and emits `non_sampled_cache_size = 1e+06`
                                # into the Alloy config.  Verified against chart
                                # 4.3.2 with `helm template`; 999_999 renders as an
                                # integer, 1_000_000 does not.
                                "decisionCache": {
                                    "sampledCacheSize": 500000,
                                    "nonSampledCacheSize": 900000,
                                },
                                "policies": [
                                    {
                                        # UNSET is the status of virtually every
                                        # successful span, so including it here made
                                        # this policy match all traffic and silently
                                        # neutered the probabilistic policy below.
                                        "name": "keep-errors",
                                        "type": "status_code",
                                        "status_codes": ["ERROR"],
                                    },
                                    {
                                        "name": "sample-slow-traces",
                                        "type": "latency",
                                        "threshold_ms": 5000,
                                    },
                                    {
                                        # Keep every trace that touches one of
                                        # these low-volume first-party services.
                                        # At 15% they sample into invisibility:
                                        # ol-analytics-api sees ~10 requests a
                                        # day, so "broken" and "quiet" look the
                                        # same in Tempo.
                                        #
                                        # Non-inverted on purpose.  The
                                        # processor ORs a non-inverted match
                                        # across every resource in the trace
                                        # (hasResourceOrSpanWithCondition), so a
                                        # trace through APISIX into one of these
                                        # is kept.  invert_match ANDs instead,
                                        # and since APISIX fronts nearly every
                                        # request an inverted exclusion list
                                        # almost never fires.
                                        #
                                        # The cost is that a new low-volume
                                        # service is sampled at 15% until it is
                                        # added here.  Keeping these whole adds
                                        # ~1% to exported spans (spanmetrics, 7d
                                        # to 2026-09-28: ~1.7M kept at 15% vs
                                        # ~1.5B exported in total).
                                        #
                                        # Regexes are unanchored in the
                                        # processor, hence ^...$.
                                        "name": "keep-low-volume-services",
                                        "type": "string_attribute",
                                        "key": "service.name",
                                        "enabled_regex_matching": True,
                                        "values": [
                                            "^ol-analytics-api$",
                                            "^learn-ai-webapp$",
                                            "^ocw-studio-webapp$",
                                            "^ovs-webapp$",
                                            f"^{stack_info.env_suffix}-witan$",
                                            f"^{stack_info.env_suffix}-toolhive-.+$",
                                        ],
                                    },
                                    {
                                        "name": "sample-15pct-traces",
                                        "type": "probabilistic",
                                        "sampling_percentage": 15,
                                    },
                                ],
                                "collector": {
                                    # The chart ships the sampler with no requests
                                    # or limits, which left it BestEffort -- first
                                    # in line for eviction under node pressure.
                                    # That is untenable now that numTraces buffers
                                    # ~50k traces (order 1GiB) instead of 100.  No
                                    # CPU limit: throttling the sampler stalls the
                                    # trace pipeline for the whole cluster.  CPU
                                    # peaks at ~175m on applications-production
                                    # and under 35m everywhere else (30d, 1m).
                                    "alloy": {
                                        "resources": {
                                            "requests": {
                                                "cpu": "200m",
                                                "memory": "1Gi",
                                            },
                                            "limits": {"memory": "2Gi"},
                                        },
                                    },
                                },
                            },
                            # APISIX 3.18's access phase (verify_https_client
                            # in apisix/init.lua) re-runs the SNI router with
                            # the Host header, and radixtree_sni.lua marks the
                            # sni_radixtree_match span ERROR on a miss even
                            # though its own comment calls that miss expected.
                            # Behind Fastly the lookup misses: the ApisixTls
                            # certs cover the backend_* origin names Fastly
                            # sends as SNI, not the public Host. That put an
                            # ERROR span in nearly every APISIX trace, so
                            # keep-errors sampled 86-87% of residential-production
                            # traces and 20-24% of applications-production's
                            # (count_traces_sampled, 2026-09-28).
                            #
                            # The miss is harmless there: verify_https_client
                            # returns true and the request proceeds. It is also
                            # the only source of this span in Tempo, because the
                            # TLS handshake's own lookup (ssl_client_hello_phase)
                            # calls tracer.release() and is never exported, and
                            # nothing here uses the stream proxy. So resetting
                            # it hides no failure. This runs on the receiver,
                            # ahead of the loadbalancing hop to the sampler.
                            "transform": {
                                "metrics": {
                                    "metric": _OTLP_DESTINATION_METRIC_TRANSFORMS,
                                },
                                "traces": {
                                    "span": [
                                        'set(span.status.code, STATUS_CODE_UNSET) where resource.attributes["service.name"] == "apisix" and span.name == "sni_radixtree_match" and span.status.message == "failed match SNI"',
                                        'set(span.status.message, "") where resource.attributes["service.name"] == "apisix" and span.name == "sni_radixtree_match" and span.status.code == STATUS_CODE_UNSET',
                                    ],
                                },
                            },
                            "filters": _OTLP_DESTINATION_FILTERS,
                        },
                    },
                    **(
                        {
                            # Logs and OTLP metrics; traces stay off for good
                            # (the plan's "Not planned"). An OTLP destination
                            # rather than a second loki one (plan D10): the
                            # chart renders an otelcol.receiver.loki bridge in
                            # front of otelcol.exporter.otlphttp for Loki-sourced
                            # logs, and that exporter's sending_queue is a real
                            # non-blocking queue. loki.write's wal and
                            # queue_config are experimental in Alloy, so a loki
                            # destination could only be made non-blocking by
                            # running the production collectors at the
                            # experimental stability level.
                            #
                            # block_on_overflow is not set because its default is
                            # false and the chart only renders it when true; the
                            # rendered config carries no block_on_overflow line.
                            # queue_size is in batches of up to 8192 records, so
                            # 200 bounds the queue at ~1.6M records per collector.
                            # OTLP logs go to <url>/v1/logs and metrics to
                            # <url>/v1/metrics, Loki's and Mimir's native OTLP
                            # paths; the destination's logToResource and
                            # datapointToResource defaults promote service_name,
                            # namespace, pod and container to resource
                            # attributes, which Loki indexes and Mimir promotes
                            # back to labels (observability_archive/mimir.py).
                            "archive-otlp": {
                                "type": "otlp",
                                "protocol": "http",
                                "url": archive.otlp_url,
                                "auth": {
                                    "type": "basic",
                                    "username": archive.username,
                                    # Marked secret so the value is masked in
                                    # previews and encrypted in state.
                                    "password": Output.secret(archive.password),
                                },
                                "metrics": {"enabled": True},
                                "logs": {"enabled": True},
                                "traces": {"enabled": False},
                                "retryOnFailure": {
                                    "enabled": True,
                                    "initialInterval": "5s",
                                    "maxInterval": "30s",
                                    "maxElapsedTime": "1m",
                                },
                                "sendingQueue": {
                                    "enabled": True,
                                    "queueSize": 200,
                                },
                                # The same collapse and drop as the Cloud
                                # destination, so the archive holds one valid
                                # series where Cloud does.
                                "processors": {
                                    "transform": {
                                        "metrics": {
                                            "metric": _OTLP_DESTINATION_METRIC_TRANSFORMS,
                                        },
                                    },
                                    "filters": _OTLP_DESTINATION_FILTERS,
                                },
                            },
                            # Scraped metrics' second remote write (plan D10).
                            # Each prometheus.remote_write has its own WAL and
                            # shard queue on the alloy-metrics StatefulSet, so a
                            # stalled archive fills this one and never Cloud's.
                            # sampleAgeLimit drops what is older than an hour
                            # instead of replaying a long outage into Mimir
                            # when it returns; maxShards caps the catch-up
                            # burst; no 429 retries because the archive's rate
                            # limit is the archive's problem, not the
                            # collector's. The WAL keeps two hours, not the
                            # chart's eight: an hour past the age limit is
                            # all a replay can ever use.
                            "archive-metrics": {
                                "type": "prometheus",
                                "url": archive.remote_write_url,
                                "auth": {
                                    "type": "basic",
                                    "username": archive.username,
                                    "password": Output.secret(archive.password),
                                },
                                "queueConfig": {
                                    "sampleAgeLimit": "1h",
                                    "maxShards": 10,
                                    "retryOnHttp429": False,
                                },
                                "writeAheadLog": {"maxKeepaliveTime": "2h"},
                                **(
                                    {
                                        # The archive's recording rules are
                                        # PrometheusRule objects in its own
                                        # namespace, synced into Mimir's ruler
                                        # by this cluster's alloy-metrics
                                        # (mimir.rules.kubernetes). Only the
                                        # cluster that hosts the archive runs
                                        # the sync: two syncers against one
                                        # tenant would each delete the other's
                                        # rule groups. The ruler is reached by
                                        # its in-cluster Service because the
                                        # archive ingress routes push paths
                                        # only; the chart reuses the push
                                        # credential, which the ruler ignores.
                                        "rules": {
                                            "enabled": True,
                                            "collector": "alloy-metrics",
                                            "address": MIMIR_RULER_URL,
                                            "namespaces": [ARCHIVE_NAMESPACE],
                                            "labelSelectors": MIMIR_RULES_LABEL,
                                            "mimirNamespacePrefix": "ol-infrastructure",
                                        },
                                    }
                                    if stack_info.env_prefix == "operations"
                                    else {}
                                ),
                            },
                        }
                        if archive
                        else {}
                    ),
                },
                "clusterMetrics": {
                    "enabled": True,
                    "collector": "alloy-metrics",
                    "destinations": metrics_destinations,
                    # The chart's default kube-state-metrics allowlist keeps
                    # kube_job.*, kube_statefulset.* and kube_daemonset.* whole
                    # but names deployment and pod metrics one by one, and
                    # neither kube_deployment_labels nor kube_pod_labels is
                    # among them. Without this, the deployments and pods
                    # entries in metricLabelsAllowlist below are emitted by KSM
                    # and then dropped by Alloy before remote write.
                    "kube-state-metrics": {
                        "metricsTuning": {
                            "includeMetrics": [
                                "kube_deployment_labels",
                                "kube_pod_labels",
                                # What each HPA last read for each of its
                                # metrics, which is the only place a KEDA
                                # trigger's value is visible: the KEDA operator
                                # is not scraped. The grafana_alerting rule
                                # KedaPrometheusTriggerReadsZero reads it. About
                                # 70 series on the largest cluster.
                                "kube_horizontalpodautoscaler_status_target_metric",
                            ],
                            # The default allowlist keeps kube_replicaset.*,
                            # and every Deployment's revision history leaves
                            # old 0-replica ReplicaSets behind (~2.1k per
                            # environment), so each metric costs ~2.1k series.
                            # The Asserts and Kubernetes Monitoring recording
                            # rules only join on kube_replicaset_owner; the
                            # replica counts stay for ad hoc rollout checks.
                            "excludeMetrics": [
                                "kube_replicaset_created",
                                "kube_replicaset_metadata_generation",
                                "kube_replicaset_status_observed_generation",
                                "kube_replicaset_status_fully_labeled_replicas",
                                "kube_replicaset_status_ready_replicas",
                                "kube_replicaset_status_terminating_replicas",
                            ],
                        },
                    },
                },
                # v4: opencost moved from clusterMetrics to costMetrics feature
                "costMetrics": {
                    "enabled": True,
                    "collector": "alloy-metrics",
                    "destinations": metrics_destinations,
                },
                "annotationAutodiscovery": {
                    "enabled": True,
                    "collector": "alloy-metrics",
                    "destinations": metrics_destinations,
                },
                "prometheusOperatorObjects": {
                    "enabled": True,
                    "collector": "alloy-metrics",
                    "destinations": metrics_destinations,
                },
                "clusterEvents": {
                    "enabled": True,
                    "collector": "alloy-singleton",
                    "destinations": logs_destinations,
                },
                # v4: podLogs renamed to podLogsViaLoki
                "podLogsViaLoki": {
                    "enabled": True,
                    "collector": "alloy-logs",
                    # The archive gets the same stream after the same stages
                    # below (redactions and drops included), so the two
                    # backends hold the same lines.
                    "destinations": logs_destinations,
                    # The chart default (True) renders `tail_from_end = true`
                    # on loki.source.file, which seeks to EOF for any file with
                    # no stored position -- including every newly created
                    # container log. Whatever a container writes before
                    # local.file_match notices its log file (sync_period
                    # defaults to 10s) is then dropped, so startup output
                    # survives or vanishes depending on where the container
                    # lands in that window. The superset web pods lost their
                    # first 4.2s on 2026-09-21, gunicorn's arbiter block
                    # included, and kept it on 2026-09-18.
                    # Safe to disable only alongside the host-storage preset
                    # below, which is what makes positions survive a collector
                    # restart.
                    "onlyGatherNewLogLines": False,
                    "extraLogProcessingStages": _apisix_cookie_metrics_alloy_config()
                    + _keycloak_olapps_idp_login_redact_alloy_config()
                    + _apisix_low_value_log_drop_alloy_config()
                    + _log_proxy_access_log_drop_alloy_config()
                    + _edxapp_waffle_no_request_drop_alloy_config()
                    + _stdio_mcp_jsonrpc_drop_alloy_config(),
                },
                "applicationObservability": {
                    "enabled": True,
                    "collector": "alloy-receiver",
                    # archive-otlp accepts logs only, so the chart routes just
                    # this feature's logs to it; metrics and traces keep going
                    # to Cloud alone.
                    "destinations": otlp_destinations,
                    "receivers": {
                        "otlp": {
                            "grpc": {
                                "enabled": True,
                                "port": 4317,
                            },
                            "http": {
                                "enabled": True,
                                "port": 4318,
                            },
                        },
                        "zipkin": {
                            "enabled": True,
                            "port": 9411,
                        },
                    },
                    # Dagster is the only stack with OTEL_METRICS_EXPORTER on
                    # (dagster/__main__.py's dagster_otel_env). Turning it on
                    # enables every installed instrumentation's metrics, not
                    # just db.client.connection.count -- requests/urllib3
                    # also emit http.client.* duration histograms, one series
                    # per distinct host an instrumented client hits. QA's
                    # fixed set of internal calls (Vault, Airbyte,
                    # telemetry.dagster.io) bounded that at ~540 series;
                    # Production's canvas run workers make per-partition
                    # S3/GCS calls against many more hosts, an untested and
                    # likely far larger cardinality regime. There is no stock
                    # OTEL_* env var to disable one instrumentation's metrics
                    # without also silencing its traces (OTEL_PYTHON_DISABLED_
                    # INSTRUMENTATIONS takes both), so the metric is dropped
                    # here instead via otelcol.processor.filter, scoped to
                    # dagster so nothing else that later turns on OTel metrics
                    # loses this series by surprise.
                    "metrics": {
                        "filters": {
                            # Bracket classes, not backslash escapes: this
                            # string crosses Helm's Sprig `quote` and Alloy's
                            # River string-unescaping before OTTL parses it,
                            # and each hop consumes one level of backslash.
                            # `\.` doesn't survive that round trip as a valid
                            # OTTL escape; `[.]` needs no escaping at all.
                            "metric": [
                                'IsMatch(name, "^http[.]client[.]") and '
                                'resource.attributes["service.namespace"] '
                                '== "dagster"',
                            ],
                        },
                        # When no Django route matches, the OTel wsgi/asgi
                        # instrumentation records the raw request path as
                        # http.target, so every path a vulnerability scanner
                        # probes (/wp-login.php, /nagiosxi/login.php, ...)
                        # mints a new histogram series per pod. On learn-ai
                        # that was ~85k Grafana series across QA and
                        # Production (2026-10-22), nearly all 404s and 405s.
                        #
                        # Route patterns never start with "/" (`^api/...`,
                        # `api/v0/users/me`, `<drf_format_suffix:format>`);
                        # raw paths always do. So keying on the leading slash
                        # catches exactly the unmatched requests, whatever
                        # their status, without touching a 405 on a real
                        # route. http.status_code is untouched, so the 4xx
                        # rate still shows. The destination transform on
                        # gc-otlp-endpoint merges the collapsed datapoints.
                        #
                        # The leading-slash test only holds for Django. A
                        # Starlette/FastAPI app's route templates (/items/{id})
                        # also start with "/" and would all collapse. As of
                        # 2026-10-23 the only emitters of http.server.* are the
                        # Django webapps (learn, learn-ai, mitxonline,
                        # ocw-studio, ovs); scope this by service before
                        # turning metrics on for anything else.
                        "transforms": {
                            "datapoint": [
                                'set(attributes["http.target"], "unmatched") '
                                'where IsMatch(metric.name, "^http[.]server[.]") '
                                'and IsMatch(attributes["http.target"], "^/")',
                            ],
                        },
                    },
                },
                "integrations": {
                    # Without this, collectors.getCollectorForFeature falls
                    # back to "use the only enabled collector" -- which is
                    # ambiguous here (4 named collectors), so it resolves to
                    # an empty collector name and the *entire* integrations
                    # feature (this alloy integration AND the pre-existing
                    # dcgm-exporter one) is silently dropped from every
                    # collector's rendered config. Confirmed live: neither
                    # integration appeared in any of the 4 collector
                    # ConfigMaps in applications-production despite the Helm
                    # release values matching desired state.
                    "collector": "alloy-metrics",
                    "destinations": metrics_destinations,
                    "dcgm-exporter": {
                        "instances": [
                            {
                                "name": "dcgm-exporter",
                                "labelSelectors": {
                                    "app.kubernetes.io/name": "dcgm-exporter",
                                },
                            }
                        ],
                    },
                    # Chart-native self-monitoring for the Alloy collectors
                    # themselves (feature-integrations' integrations.alloy).
                    # Discovers every collector Deployment/StatefulSet the
                    # chart creates (alloy-logs, alloy-metrics,
                    # alloy-receiver, alloy-singleton, and the tail-sampling
                    # collector, which the alloy-operator names plain
                    # "alloy") on their shared http-metrics/12345 port --
                    # verified against the live applications-production
                    # Service objects and this chart version's default
                    # port_name (also http-metrics).
                    #
                    # useDefaultAllowList (on by default) keeps this to the
                    # chart's curated ~90-series set instead of scraping
                    # every alloy_component_* and go runtime metric
                    # unfiltered. includeMetrics extends that allowlist with
                    # the tail-sampling processor's own counters, which
                    # aren't in the default set: these are what would have
                    # surfaced the tail-sampler sizing bug (traces evicted
                    # before a decision was made, buffer occupancy far past
                    # the old 100-trace cap) instead of it going unnoticed.
                    #
                    # The _total suffixes are load-bearing. includeMetrics
                    # lands in prometheus.relabel's keep_metrics, which Alloy
                    # anchors as ^(?:...)$, and the collector's internal
                    # Prometheus rendering appends _total to every monotonic
                    # counter. Written without the suffix, four of the five
                    # entries below matched nothing: from #5381 on 2026-08-12
                    # to 2026-09-04 the only tail-sampling series that ever
                    # reached Grafana Cloud was sampling_traces_on_memory,
                    # which is the one Gauge in the set. The same mismatch
                    # cannot bite the chart's own defaults because they spell
                    # counters out (otelcol_receiver_accepted_spans_total,
                    # otelcol_processor_batch_timeout_trigger_send_total) --
                    # and those do arrive, from these same collectors, which
                    # is what pins the cause on the suffix rather than on the
                    # scrape. Instrument types per the tailsamplingprocessor
                    # documentation.md.
                    #
                    # count_traces_sampled is the one carrying `policy` and
                    # `sampled`, so until it lands there is no direct view of
                    # which policy is deciding what; retention can only be
                    # inferred from receiver-vs-exporter span ratios.
                    #
                    # Its span-weighted counterpart count_spans_sampled is
                    # deliberately NOT listed, and listing it would do
                    # nothing. Alloy v1.18.1 vendors tailsamplingprocessor
                    # v0.153.0, where the only site that records it
                    # (processor.go:519) sits behind the alpha, off-by-default
                    # gate processor.tailsamplingprocessor.metricstatcount
                    # spanssampled -- and Alloy's SetupOtelFeatureGates
                    # (internal/util/otel_feature_gate.go) enables a hardcoded
                    # list of exactly one gate, filelog.allowFileDeletion,
                    # with no config or flag to add another. So the series is
                    # not emitted and includeMetrics can only retain what is
                    # already emitted. The line above it, count_traces_sampled
                    # (processor.go:518), is ungated, as are
                    # new_trace_id_received, sampling_trace_dropped_too_early
                    # and sampling_policy_evaluation_error.
                    "alloy": {
                        "instances": [
                            {
                                "name": "alloy-collectors",
                                "labelSelectors": {
                                    "app.kubernetes.io/name": [
                                        "alloy",
                                        "alloy-logs",
                                        "alloy-metrics",
                                        "alloy-receiver",
                                        "alloy-singleton",
                                    ],
                                },
                                "namespaces": ["grafana"],
                                "metrics": {
                                    "tuning": {
                                        "includeMetrics": [
                                            # Counters -- _total suffix required.
                                            "otelcol_processor_tail_sampling_count_traces_sampled_total",
                                            "otelcol_processor_tail_sampling_sampling_trace_dropped_too_early_total",
                                            "otelcol_processor_tail_sampling_new_trace_id_received_total",
                                            "otelcol_processor_tail_sampling_sampling_policy_evaluation_error_total",
                                            # Gauge -- no suffix. Already arriving.
                                            "otelcol_processor_tail_sampling_sampling_traces_on_memory",
                                            # The archive exporter's drops
                                            # (metric_rules/telemetry_archive.py).
                                            # send_failed is in the default list;
                                            # enqueue_failed, which is what a full
                                            # non-blocking queue increments, is not.
                                            "otelcol_exporter_enqueue_failed_log_records_total",
                                            "otelcol_exporter_enqueue_failed_metric_points_total",
                                            # alloy-logs' APISix cookie histograms, from
                                            # the stage.metrics above. The default list
                                            # keeps only loki_process_dropped_lines_total.
                                            "loki_process_custom_apisix_cookie_header_bytes_bucket",
                                            "loki_process_custom_apisix_cookie_header_bytes_sum",
                                            "loki_process_custom_apisix_cookie_header_bytes_count",
                                            "loki_process_custom_apisix_cookie_count_bucket",
                                            "loki_process_custom_apisix_cookie_count_sum",
                                            "loki_process_custom_apisix_cookie_count_count",
                                            "loki_process_custom_apisix_oidc_session_cookie_bytes_bucket",
                                            "loki_process_custom_apisix_oidc_session_cookie_bytes_sum",
                                            "loki_process_custom_apisix_oidc_session_cookie_bytes_count",
                                        ],
                                        # Per-component histograms from the default
                                        # list: ~13.7k prod / ~4k QA series on
                                        # 2026-10-22, read only by the upstream mixin's
                                        # Controller dashboards. _count/_sum stay.
                                        "excludeMetrics": [
                                            "alloy_component_evaluation_seconds_bucket",
                                            "alloy_component_dependencies_wait_seconds_bucket",
                                        ],
                                    },
                                },
                            },
                        ],
                    },
                },
                # The operator's chart has no value that labels its Deployment
                # object, only the pod.
                "alloy-operator": {
                    "podLabels": alloy_operator_labels,
                    # Roles in this namespace instead of ClusterRoles. The
                    # collectors' own ClusterRole is in extraObjects.
                    "ownNamespaceOnly": True,
                    "rbac": {"createClusterRoles": False},
                },
                # v4: kepler and kube-state-metrics moved to telemetryServices;
                #     opencost moved here from clusterMetrics
                "telemetryServices": {
                    "kube-state-metrics": {
                        "deploy": True,
                        # Lands on every object the subchart renders (the
                        # Deployment, its pod template, the Service and the
                        # RBAC objects) and in no selector.
                        "customLabels": kube_state_metrics_labels,
                        # Listing Secrets returns their contents, and nothing
                        # reads the kube_secret_* metrics this gives up.
                        "collectorsExclude": ["secrets"],
                        # kube-state-metrics only emits kube_<resource>_labels for
                        # resources named here, so without this every kube_job_*
                        # series is anonymous -- on data-production that is ~2000
                        # series where run-worker successes and failures can be
                        # counted but not attributed to anything.
                        #
                        # Dagster's K8sRunLauncher already puts dagster/job,
                        # dagster/code-location and dagster/run-id on every run
                        # Job, so allowlisting the first two turns kube_job_status_*
                        # into a per-code-location, per-job breakdown for free.
                        # dagster/run-id is deliberately excluded: it is unique per
                        # run at ~53k runs/day, which is a cardinality bomb.
                        #
                        # This is a list, so Helm replaces rather than merges it --
                        # the nodes entry is the chart's own default, repeated here
                        # verbatim so adding jobs does not silently drop the node
                        # labels that the Grafana Cloud Kubernetes app relies on.
                        # Harmless on clusters with no Dagster: they just get a
                        # kube_job_labels series per Job with no dagster_* labels.
                        #
                        # deployments: OLApplicationK8s puts
                        # ol.mit.edu/otel-service-name on each webapp Deployment
                        # it knows the OTel service.name for, and the
                        # TempoServiceNeverSeen rule joins it against Tempo's span
                        # metrics. Allowlisting a resource makes KSM emit one
                        # kube_deployment_labels series per Deployment whether or
                        # not it carries the label, so the cost is one series per
                        # Deployment (245 across the production stack on
                        # 2026-09-30, going by kube_deployment_spec_replicas).
                        #
                        # pods, deployments, statefulsets, daemonsets and jobs
                        # carry the routing labels so alert rules can join a
                        # workload's tier and component onto its alerts
                        # (docs/plans/rootly-label-routing-implementation-spec.md
                        # section 4.1). A workload without the labels still gets
                        # a series, with no label_ol_mit_edu_* columns, so a
                        # join against it leaves the alert untiered and does
                        # not drop it.
                        #
                        # kube_pod_labels is one series per pod, the same
                        # cardinality and churn as kube_pod_info. Dagster run
                        # pods are deliberately not dropped from it: they were
                        # 1,077 of the 13,862 distinct production pods seen in
                        # 24h on 2026-10-06, and a pod with no kube_pod_labels
                        # series is the one case where a join silences its
                        # alert.
                        "metricLabelsAllowlist": [
                            "nodes=[agentpool,alpha.eksctl.io/cluster-name,"
                            "alpha.eksctl.io/nodegroup-name,"
                            "beta.kubernetes.io/instance-type,"
                            "cloud.google.com/gke-nodepool,cluster-name,"
                            "ec2.amazonaws.com/Name,"
                            "ec2.amazonaws.com/aws-autoscaling-groupName,"
                            "ec2.amazonaws.com/aws-autoscaling-group-name,"
                            "ec2.amazonaws.com/name,eks.amazonaws.com/nodegroup,"
                            "k8s.io/cloud-provider-aws,karpenter.sh/nodepool,"
                            "kubernetes.azure.com/cluster,kubernetes.io/arch,"
                            "kubernetes.io/hostname,kubernetes.io/os,"
                            "node.kubernetes.io/instance-type,"
                            "topology.kubernetes.io/region,"
                            "topology.kubernetes.io/zone]",
                            f"jobs=[dagster/code-location,dagster/job,{_OL_ROUTING_LABEL_KEYS}]",
                            f"deployments=[ol.mit.edu/otel-service-name,{_OL_ROUTING_LABEL_KEYS}]",
                            f"pods=[{_OL_ROUTING_LABEL_KEYS}]",
                            f"statefulsets=[{_OL_ROUTING_LABEL_KEYS}]",
                            f"daemonsets=[{_OL_ROUTING_LABEL_KEYS}]",
                        ],
                    },
                    # Pod only: the chart has no value for the DaemonSet's own
                    # labels.
                    "kepler": {"deploy": True, "podLabels": cost_exporter_labels},
                    "opencost": {
                        "deploy": True,
                        "commonLabels": cost_exporter_labels,
                        "podLabels": cost_exporter_labels,
                        "metricsSource": "grafana-cloud-metrics",
                        "opencost": {
                            "exporter": {
                                "defaultClusterId": cluster_name,
                            },
                            "prometheus": {
                                "existingSecretName": "grafana-cloud-metrics-grafana-k8s-monitoring",  # pragma: allowlist secret
                                "external": {
                                    "url": "https://prometheus-prod-10-prod-us-central-0.grafana.net./api/prom"
                                },
                            },
                        },
                    },
                },
                # v4: named alloy instances replaced by collectors map with presets.
                # No remoteConfig: we define no Fleet Management pipelines, and
                # the Grafana-managed self_monitoring ones re-scraped every
                # Alloy self-metric without a cluster label or our drop_metrics
                # (~8.4k duplicate series in prod).
                "collectorCommon": {
                    "alloy": {
                        # Reaches all five Alloy instances, the tail-sampling
                        # collector included. extraLabels is the workload
                        # object and podLabels the pod template; neither is in
                        # the selector.
                        "controller": {
                            "extraLabels": collector_labels,
                            "podLabels": collector_labels,
                        },
                        "rbac": {"create": False},
                    },
                },
                # In the release, not separate Pulumi resources, so that Helm
                # creates the grants before the operator drops its own.
                "extraObjects": [
                    *_collector_cluster_access(),
                    *_destination_secret_access(
                        metrics_destinations + logs_destinations + otlp_destinations
                    ),
                ],
                "collectors": {
                    "alloy-metrics": {
                        "presets": ["clustered", "statefulset"],
                        # See alloy-singleton below for why a request and no
                        # limit. The second remote write (archive-metrics)
                        # is a second WAL and shard queue over the same
                        # series; measured in the QA soak.
                        "alloy": {"resources": {"requests": {"memory": "1Gi"}}},
                    },
                    "alloy-singleton": {
                        "presets": ["singleton"],
                        # Requests only, no limits: the chart ships none, and a
                        # limit guessed here would be the first thing to OOM a
                        # collector that has run unbounded so far. The second
                        # exporter queue (archive-otlp) is what the request
                        # now has to cover; measured in the QA soak.
                        "alloy": {"resources": {"requests": {"memory": "256Mi"}}},
                    },
                    "alloy-logs": {
                        # host-storage moves Alloy's storage path off the
                        # container filesystem (/tmp/alloy, discarded on every
                        # pod restart) onto a /var/lib/alloy hostPath, so the
                        # read positions outlive a collector restart. Without
                        # it, onlyGatherNewLogLines=False above would re-read
                        # every retained pod log on the node from byte 0 on each
                        # restart (~60MB/node measured).
                        "presets": [
                            "filesystem-log-reader",
                            "daemonset",
                            "host-storage",
                        ],
                        # See alloy-singleton above. The pod-log collector
                        # carries the larger archive queue of the two.
                        "alloy": {"resources": {"requests": {"memory": "512Mi"}}},
                    },
                    "alloy-receiver": {
                        "presets": ["deployment"],
                        "alloy": {
                            "extraPorts": [
                                {
                                    "name": "otlp-grpc",
                                    "port": 4317,
                                    "targetPort": 4317,
                                    "protocol": "TCP",
                                },
                                {
                                    "name": "otlp-http",
                                    "port": 4318,
                                    "targetPort": 4318,
                                    "protocol": "TCP",
                                },
                                {
                                    "name": "zipkin",
                                    "port": 9411,
                                    "targetPort": 9411,
                                    "protocol": "TCP",
                                },
                            ],
                        },
                    },
                },
            },
        ),
        # values carries the Grafana Cloud key. Marking the output secret
        # re-encrypts a plaintext copy already in state; preview still shows
        # which keys change and their new values, masking only the old ones.
        opts=ResourceOptions(
            provider=k8s_provider,
            delete_before_replace=True,
            additional_secret_outputs=["values"],
        ),
    )
