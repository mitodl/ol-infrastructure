"""Alerting on the MIT Learn Next.js JS heap floor nearing its limit.

What it measures
----------------
`ol_v8js_memory_heap_used_after_gc_bytes` is heap used right after the most
recent major GC, i.e. what is still reachable
(`frontends/main/src/runtime-metrics.ts` in mitodl/mit-learn). Divided by
`ol_v8js_memory_heap_limit_bytes` it is the share of the heap a leak has
already used up. The sawtooth between GCs does not matter here; only the floor
does, and a floor that keeps rising will reach the limit.

Why 0.7
-------
Production pods ran for 20+ hours with the heap pinned at its old 800MiB cap,
and V8 answered with near-continuous mark-compact: seconds-long pauses, origin
probes timing out, kubelet probes failing (see the heap-sizing notes in
applications/mit_learn_nextjs/__main__.py). A floor at 70% of the limit leaves
each major GC under a third of the heap to reclaim, so the pod is heading into
that state rather than already in it, which leaves time to take a heap
snapshot from it before it starts failing probes. The threshold is a starting
point: the metric shipped with mitodl/mit-learn#4424, so it has no history to
calibrate against yet.

Shape
-----
Both sides are `max by (instance)` before the one-to-one match. `instance` is
the pod name (the app's `service.instance.id`), and it survives a container
restart inside the same pod, so for a moment both containers' series can be
present. Taking the max keeps the match from failing with duplicate series on
either side. The floor only exists after a pod's first major GC; until then the
rule reads no data, which is OK.

Routing
-------
`channel=devops-warnings`: a rising floor is a leak to diagnose within the day,
not an outage. The kubelet's OOM kill and the synthetic-monitoring origin rules
cover the outage. Triage on the "MIT Learn Next.js - Memory & Leak Triage"
dashboard (dashboards/mit_learn_nextjs_memory.py).
"""

from collections.abc import Callable

from pulumi import Input, ResourceOptions
from pulumiverse_grafana import alerting

_ROUTING = {"channel": "devops-warnings"}

SERVICE_SELECTOR = 'service_name="learn-nextjs"'
FLOOR_METRIC = "ol_v8js_memory_heap_used_after_gc_bytes"
LIMIT_METRIC = "ol_v8js_memory_heap_limit_bytes"
FLOOR_RATIO_THRESHOLD = 0.7

FLOOR_RATIO_EXPR = (
    f"max by (instance) ({FLOOR_METRIC}{{{SERVICE_SELECTOR}}})"
    f" / on(instance) max by (instance) ({LIMIT_METRIC}{{{SERVICE_SELECTOR}}})"
    f" > {FLOOR_RATIO_THRESHOLD}"
)


def create(
    folder_uid: Input[str],
    rd: Callable[[str], list[alerting.RuleGroupRuleDataArgs]],
    resource_opts: ResourceOptions,
) -> None:
    """Create the alert rule for the Next.js heap floor nearing its limit."""
    alerting.RuleGroup(
        "mit-learn-nextjs-memory",
        name="mit-learn-nextjs-memory",
        folder_uid=folder_uid,
        interval_seconds=300,
        rules=[
            alerting.RuleGroupRuleArgs(
                name="MitLearnNextjsHeapFloorHigh",
                condition="C",
                for_="15m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", **_ROUTING},
                annotations={
                    "summary": "MIT Learn Next.js pod {{ $labels.instance }} has a JS heap floor above 70% of its limit",
                    "description": "The JS heap used after major GC on {{ $labels.instance }} has stayed above 70% of the V8 heap limit for 15 minutes ({{ $values.B.Value | humanizePercentage }}). What survives GC is retained memory, so this pod is leaking toward GC storms and an out-of-memory crash. Take a heap snapshot from it before it restarts, and use the MIT Learn Next.js - Memory & Leak Triage dashboard to see which V8 space is growing.",
                },
                datas=rd(FLOOR_RATIO_EXPR),
            ),
        ],
        opts=resource_opts,
    )
