"""Alert when a pod looks up a request-capture, paste or tunnel service.

The December 2026 attacker sent stolen credentials to ``*.requestcatcher.com``
and fetched payload stages from ``paste.rs``, both from pods in data-production.
CoreDNS logs lookups of names outside the cluster (``QUERY_LOGGING_COREFILE`` in
infrastructure/aws/eks/core_dns.py), which ties a lookup to a pod address. VPC
flow logs can't: traffic leaving the VPC carries the node's address.

These rules see only what CoreDNS logs:

- Clusters where ``eks:coredns_query_logging`` is on. As of 2026-12-22 that is
  data-qa alone, so the Production rule returns nothing until it is turned on
  there.
- Lookups that go through CoreDNS. A payload that connects to an IP address,
  or asks another resolver (the VPC's, a public one, DNS over HTTPS), makes
  none. Neither does a host-network pod with the default ``dnsPolicy``.

The Production alert has its own rule in saas/rootly's Grafana Production
Catch-All Route. Without it, an alert from data-production would wait for
business hours.

One lookup fires. In the first 12 hours of data-qa's log nothing looked up any
of these domains. That log includes Dagster, whose podcast loads reach many
third-party hosts, but no learner notebooks: they run in the applications
clusters, where a learner can reach a paste site for ordinary reasons.
"""

import re
from collections.abc import Callable

from pulumi import Input, ResourceOptions
from pulumiverse_grafana import alerting

# Registered domains; each also matches its subdomains. Add an incident's
# exfiltration and staging domains here.
EXFILTRATION_DOMAINS = (
    # Request capture
    "beeceptor.com",
    "pipedream.net",
    "requestbin.com",
    "requestbin.net",
    "requestcatcher.com",
    "requestrepo.com",
    "webhook.site",
    # Out-of-band interaction servers (interactsh, Burp Collaborator, dnslog)
    "burpcollaborator.net",
    "dnslog.cn",
    "interact.sh",
    "oast.fun",
    "oast.live",
    "oast.me",
    "oast.online",
    "oast.pro",
    "oast.site",
    "oastify.com",
    # Paste and anonymous file drops
    "0x0.st",
    "catbox.moe",
    "dpaste.com",
    "file.io",
    "gofile.io",
    "ix.io",
    "paste.ee",
    "paste.rs",
    "pastebin.com",
    "rentry.co",
    "temp.sh",
    "termbin.com",
    "tmpfiles.org",
    "transfer.sh",
    # Tunnels
    "bore.pub",
    "devtunnels.ms",
    "lhr.life",
    "localhost.run",
    "loca.lt",
    "ngrok-free.app",
    "ngrok-free.dev",
    "ngrok.app",
    "ngrok.dev",
    "ngrok.io",
    "pinggy.link",
    "serveo.net",
    "serveousercontent.com",
    "trycloudflare.com",
)

_NON_PROD_CLUSTERS = ".*-(ci|qa)"
_PROD_CLUSTERS = ".*-(production)"

_SUMMARY = (
    "A pod in {{ $labels.cluster }} looked up {{ $labels.domain }}"
    " ({{ $values.B.Value }} lookups in 10 minutes)"
)

_DESCRIPTION = (
    "{{ $labels.domain }} is a request-capture, paste or tunnel service. The"
    " December 2026 attacker used two like it to take credentials out and bring"
    " payloads in. Treat this as a possible compromise until the pod is"
    " identified."
    " Find the pod: search Loki for"
    ' {cluster="{{ $labels.cluster }}", container="coredns"}'
    ' |= "{{ $labels.domain }}". The address after [INFO] is the pod\'s. Then'
    ' query kube_pod_info{cluster="{{ $labels.cluster }}", pod_ip="<address>"}'
    " over the same time. An address that belongs to a node is a pod on the host"
    " network. Other pods may have looked up the same domain since this alert"
    " fired, so list every address. Save the pod's spec and logs"
    " first, because Kubernetes deletes finished job pods."
)


def lookup_expr(cluster_filter: str) -> str:
    """Count lookups of the listed domains per cluster and domain.

    The domain is a label, not the full name looked up, because an attacker can
    put data or a random string in the subdomain.

    :param cluster_filter: Regular expression for the ``cluster`` label.
    :returns: A LogQL expression that returns a row per domain looked up.
    :rtype: str
    """
    domains = "|".join(re.escape(domain) for domain in EXFILTRATION_DOMAINS)
    # CoreDNS logs `"<type> IN <name>. <protocol> ...`, with the name in lower
    # case. A space inside a label is logged as `\ `, so the subdomain part has
    # to accept escaped characters or a client could hide a lookup with one.
    lookup = rf" IN (?:(?:[^ \\]|\\.)*\.)?(?P<domain>{domains})\. "
    return (
        "sum by (cluster, domain) (count_over_time("
        f'{{namespace="kube-system", container="coredns", cluster=~"{cluster_filter}"}}'
        f" |~ `{lookup}` | regexp `{lookup}` [10m])) > 0"
    )


def create(
    folder_uid: Input[str],
    rd: Callable[[str], list[alerting.RuleGroupRuleDataArgs]],
    resource_opts: ResourceOptions,
) -> None:
    """Create the exfiltration-service lookup alert rule group."""
    annotations = {"summary": _SUMMARY, "description": _DESCRIPTION}
    alerting.RuleGroup(
        "loki-exfiltration-dns",
        name="exfiltration-dns",
        folder_uid=folder_uid,
        interval_seconds=60,
        rules=[
            alerting.RuleGroupRuleArgs(
                name="PodLookedUpExfiltrationServiceWarning",
                condition="C",
                for_="0m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", "environment": "non-production"},
                annotations=annotations,
                datas=rd(lookup_expr(_NON_PROD_CLUSTERS)),
            ),
            alerting.RuleGroupRuleArgs(
                # saas/rootly matches this name to page at any hour.
                name="PodLookedUpExfiltrationServiceCritical",
                condition="C",
                for_="0m",
                no_data_state="OK",
                exec_err_state="KeepLast",
                labels={"severity": "critical", "environment": "production"},
                annotations=annotations,
                datas=rd(lookup_expr(_PROD_CLUSTERS)),
            ),
        ],
        opts=resource_opts,
    )
