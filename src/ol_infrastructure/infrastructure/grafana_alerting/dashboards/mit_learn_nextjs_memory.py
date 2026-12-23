"""Where the MIT Learn Next.js server's memory goes, for telling leaks apart.

The `mit-learn-nextjs` pods' working set climbs for hours and never plateaus
(see the heap-sizing notes in applications/mit_learn_nextjs/__main__.py).
Working set alone cannot say whether that is JavaScript objects someone still
references or native memory a library allocated. The app's runtime metrics
(`frontends/main/src/runtime-metrics.ts` in mitodl/learn-frontend) split it up, and
this dashboard reads them in the order a triage goes:

  1. Is the JS heap floor rising? `ol_v8js_memory_heap_used_after_gc_bytes` is
     heap used right after each major GC, i.e. what is still reachable. A
     floor that ratchets up is a JavaScript leak, ours or a library's; the
     per-space panel then says what kind of object (old_space for ordinary
     objects, large_object_space for big strings and arrays, code_space for
     generated code).
  2. If the floor is flat, is V8-tracked memory outside the heap growing?
     `ol_nodejs_memory_external_bytes` covers Buffers, ArrayBuffers and memory
     native addons report to V8.
  3. If not, the remainder is native memory V8 never sees: RSS minus the
     heap's committed size, external, and V8's own malloc. Growth there with a flat heap floor
     is a native leak (sharp/libvips, another addon) or allocator
     fragmentation, not a JS one.
  4. V8 internals that libraries leak without growing the heap much: native
     and detached contexts (every jsdom window or `vm` context is one) and
     global handle memory.

Metrics only localize a leak to one of those buckets. Saying which library
holds the objects in a JS heap leak still takes a heap snapshot diff.

NAMES. The app exports OTLP through the alloy-receiver, and Grafana Cloud
applies the Prometheus name conversion: dots become underscores, `By` becomes
`_bytes`, `s` becomes `_seconds`, and an annotation unit like `{context}` adds
no suffix (as Dagster's `db_client_connection_count` shows). Resource attributes
are promoted to labels the same way they are for the Django services
(`service_name`, and `instance` from `service.instance.id`, which the app sets
to the pod name). cAdvisor's container series name that same pod `pod`, which
is why the container panel filters on `pod` and every other panel on
`instance`.

Every panel reads "No data" until a mit-learn release with the runtime metrics
reaches the stack, except the cAdvisor container panel.
"""

from collections.abc import Callable
from typing import Any

from pulumi import Input, ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting.dashboards.datasources import (
    MIMIR_DATASOURCE_REF,
)

SERVICE_SELECTOR = 'service_name="learn-nextjs", instance=~"$pod"'
CONTAINER_SELECTOR = 'namespace="mitlearn", container="nextjs-app", pod=~"$pod"'

# RSS minus everything V8 accounts for: the heap's committed pages,
# external memory, and V8's own malloc (compiler and parser zones), which is
# in neither of the other two. What is left is memory V8 never sees.
# `on(instance)` because the per-space sum carries only `instance`. A one-to-one
# match keeps only the `on()` labels, so the result has `instance` and nothing
# else; the legend must not use any other label.
NATIVE_RESIDUAL_EXPR = (
    f"process_memory_usage_bytes{{{SERVICE_SELECTOR}}}"
    " - on(instance) sum by (instance) ("
    f"v8js_memory_heap_space_physical_size_bytes{{{SERVICE_SELECTOR}}})"
    f" - on(instance) ol_nodejs_memory_external_bytes{{{SERVICE_SELECTOR}}}"
    f" - on(instance) ol_v8js_memory_malloced_bytes{{{SERVICE_SELECTOR}}}"
)


def _dashboard_json(
    timeseries_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    return {
        "uid": "mit-learn-nextjs-memory",
        "title": "MIT Learn Next.js - Memory & Leak Triage",
        "description": (
            "Where the Next.js server's memory lives (JS heap, V8-tracked "
            "external memory, native memory outside V8, V8 contexts and "
            "handles) and how much time it spends in GC, per pod, to tell a "
            "JavaScript heap leak from a native or V8-internal one."
        ),
        "tags": ["mit-learn", "nextjs", "nodejs", "memory"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        # A leak shows as a trend across hours, and pods roll on each
        # release, so the default window covers several pod lifetimes.
        "time": {"from": "now-24h", "to": "now"},
        "refresh": "1m",
        "templating": {
            "list": [
                {
                    "name": "pod",
                    "label": "Pod",
                    "type": "query",
                    "datasource": MIMIR_DATASOURCE_REF,
                    "query": (
                        "label_values(process_memory_usage_bytes"
                        '{service_name="learn-nextjs"},instance)'
                    ),
                    "multi": True,
                    "includeAll": True,
                    # Without this, "All" expands to the listed pods, and
                    # before the runtime metrics exist that list is empty,
                    # which would blank the cAdvisor panel too.
                    "allValue": ".*",
                    "current": {"text": "All", "value": "$__all"},
                    "refresh": 2,
                },
            ]
        },
        "panels": [
            row_panel(title="Is it the JavaScript heap?", y=0),
            timeseries_panel(
                title="JS heap floor after major GC",
                queries=[
                    {
                        "expr": (
                            "ol_v8js_memory_heap_used_after_gc_bytes"
                            f"{{{SERVICE_SELECTOR}}}"
                        ),
                        "legend_format": "{{instance}}",
                    },
                    {
                        "expr": (
                            "max(ol_v8js_memory_heap_limit_bytes"
                            f"{{{SERVICE_SELECTOR}}})"
                        ),
                        "legend_format": "heap limit",
                    },
                ],
                grid_pos={"h": 9, "w": 12, "x": 0, "y": 1},
                unit="bytes",
                legend_calc="max",
                description=(
                    "Heap used right after the most recent major (mark-compact) "
                    "GC: what is still reachable. A floor that keeps rising "
                    "across GCs within one pod's lifetime is a JavaScript leak, "
                    "in our code or a library's. A sawtooth with a flat floor "
                    "is normal. A new pod after a rollout starts again at the "
                    "bottom."
                ),
            ),
            timeseries_panel(
                title="Heap used by V8 space",
                expr=(
                    "sum by (v8js_heap_space_name) (v8js_memory_heap_used_bytes"
                    f"{{{SERVICE_SELECTOR}}})"
                ),
                legend_format="{{v8js_heap_space_name}}",
                grid_pos={"h": 9, "w": 12, "x": 12, "y": 1},
                unit="bytes",
                legend_calc="max",
                description=(
                    "Which space the heap grows in, summed over the selected "
                    "pods (pick one pod to see it alone). old_space: ordinary "
                    "long-lived objects. large_object_space: single objects "
                    "over ~128KiB, such as big strings or arrays (cached HTML "
                    "or JSON). code_space: compiled code, which keeps growing "
                    "when code is generated at runtime (new Function, template "
                    "compilers). new_space churns by design."
                ),
            ),
            row_panel(title="Or memory outside the JavaScript heap?", y=10),
            timeseries_panel(
                title="Container working set vs limit",
                queries=[
                    {
                        "expr": (
                            "container_memory_working_set_bytes"
                            f"{{{CONTAINER_SELECTOR}}}"
                        ),
                        "legend_format": "{{pod}}",
                    },
                    {
                        "expr": (
                            "max(kube_pod_container_resource_limits"
                            f'{{{CONTAINER_SELECTOR}, resource="memory"}})'
                        ),
                        "legend_format": "limit",
                    },
                    {
                        "expr": f"process_memory_usage_bytes{{{SERVICE_SELECTOR}}}",
                        "legend_format": "{{instance}} process RSS",
                    },
                ],
                grid_pos={"h": 9, "w": 8, "x": 0, "y": 11},
                unit="bytes",
                legend_calc="max",
                description=(
                    "Working set is what the kubelet sees and OOM-kills on. "
                    "Process RSS is the Node process alone, and it is what the "
                    "panels to the right split into heap, external and native "
                    "memory. If working set grows while RSS stays flat, the "
                    "growth is outside the process (page cache from files "
                    "written to the container filesystem, kernel memory) and "
                    "none of the split panels will show it."
                ),
            ),
            timeseries_panel(
                title="V8-tracked memory outside the heap",
                queries=[
                    {
                        "expr": f"ol_nodejs_memory_external_bytes{{{SERVICE_SELECTOR}}}",
                        "legend_format": "{{instance}} external",
                    },
                    {
                        "expr": (
                            f"ol_nodejs_memory_array_buffers_bytes{{{SERVICE_SELECTOR}}}"
                        ),
                        "legend_format": "{{instance}} array buffers",
                    },
                ],
                grid_pos={"h": 9, "w": 8, "x": 8, "y": 11},
                unit="bytes",
                legend_calc="max",
                description=(
                    "external: Buffer and ArrayBuffer backing stores plus "
                    "memory native addons report to V8. array buffers is the "
                    "ArrayBuffer/Buffer part of it. Growth here with a flat "
                    "heap floor usually means response bodies or Buffers kept "
                    "past their request."
                ),
            ),
            timeseries_panel(
                title="Native memory V8 does not track",
                expr=NATIVE_RESIDUAL_EXPR,
                legend_format="{{instance}}",
                grid_pos={"h": 9, "w": 8, "x": 16, "y": 11},
                unit="bytes",
                legend_calc="max",
                description=(
                    "RSS minus the heap's committed size, external and V8's "
                    "own malloc (the panel below): memory libraries allocate "
                    "themselves (sharp/libvips for "
                    "image optimization, other native addons), plus the Node "
                    "binary, thread stacks and allocator fragmentation. The "
                    "baseline is not zero; the trend is the signal. Rising "
                    "here while the heap floor stays flat is a native leak, "
                    "not a JS one."
                ),
            ),
            row_panel(title="V8 internals libraries leak", y=20),
            timeseries_panel(
                title="V8 contexts",
                expr=f"ol_v8js_contexts{{{SERVICE_SELECTOR}}}",
                legend_format="{{instance}} {{v8js_context_state}}",
                grid_pos={"h": 8, "w": 8, "x": 0, "y": 21},
                legend_calc="max",
                description=(
                    "native: live V8 contexts. The main realm is one, and "
                    "every jsdom window (isomorphic-dompurify builds one when "
                    "first imported) or vm.createContext() adds one, so a "
                    "count that climbs means windows or contexts are created "
                    "and never released. detached: contexts that were disposed "
                    "but are still referenced; a count that stays above zero "
                    "is a leak."
                ),
            ),
            timeseries_panel(
                title="V8 global handle memory",
                expr=f"ol_v8js_global_handles_used_bytes{{{SERVICE_SELECTOR}}}",
                legend_format="{{instance}}",
                grid_pos={"h": 8, "w": 8, "x": 8, "y": 21},
                unit="bytes",
                legend_calc="max",
                description=(
                    "Memory for V8 global (persistent) handles, which native "
                    "code uses to hold JS objects alive. Steady growth means "
                    "an addon or the runtime keeps handles it never frees, "
                    "which also pins the objects they point to."
                ),
            ),
            timeseries_panel(
                title="V8 malloc'd memory",
                expr=f"ol_v8js_memory_malloced_bytes{{{SERVICE_SELECTOR}}}",
                legend_format="{{instance}}",
                grid_pos={"h": 8, "w": 8, "x": 16, "y": 21},
                unit="bytes",
                legend_calc="max",
                description=(
                    "Memory V8 itself allocated with malloc, outside the heap "
                    "(compiler and parser zones, internal tables)."
                ),
            ),
            row_panel(title="Garbage collection", y=29),
            timeseries_panel(
                title="Share of time spent in GC",
                expr=(
                    "sum by (instance) (rate(v8js_gc_duration_seconds_sum"
                    f"{{{SERVICE_SELECTOR}}}[$__rate_interval]))"
                ),
                legend_format="{{instance}}",
                grid_pos={"h": 8, "w": 8, "x": 0, "y": 30},
                unit="percentunit",
                description=(
                    "GC seconds per wall-clock second, all GC types. A heap "
                    "pinned at its limit shows here as a climb toward "
                    "continuous collection, alongside probe timeouts."
                ),
            ),
            timeseries_panel(
                title="Major GC pause (p99)",
                expr=(
                    "histogram_quantile(0.99, sum by (le, instance) ("
                    "rate(v8js_gc_duration_seconds_bucket"
                    f'{{{SERVICE_SELECTOR}, v8js_gc_type="major"}}'
                    "[$__rate_interval])))"
                ),
                legend_format="{{instance}}",
                grid_pos={"h": 8, "w": 8, "x": 8, "y": 30},
                unit="s",
                description=(
                    "Mark-compact pauses. Each one stops every request on the "
                    "pod for its duration; seconds-long pauses are what time "
                    "out the kubelet and synthetic probes."
                ),
            ),
            timeseries_panel(
                title="GCs per minute by type",
                expr=(
                    "sum by (v8js_gc_type) (rate(v8js_gc_duration_seconds_count"
                    f"{{{SERVICE_SELECTOR}}}[$__rate_interval])) * 60"
                ),
                legend_format="{{v8js_gc_type}}",
                grid_pos={"h": 8, "w": 8, "x": 16, "y": 30},
                legend_calc="mean",
                description=(
                    "Summed over the selected pods. minor (scavenge) is "
                    "routine; a rising rate of major collections means the old "
                    "generation keeps filling up."
                ),
            ),
        ],
    }


def create(
    folder_uid: Input[str],
    timeseries_panel: Callable[..., dict[str, Any]],
    row_panel: Callable[..., dict[str, Any]],
    create_dashboard: Callable[
        [str, Input[str], dict[str, Any], ResourceOptions], None
    ],
    resource_opts: ResourceOptions,
) -> None:
    """Create the MIT Learn Next.js memory and leak-triage dashboard."""
    create_dashboard(
        "mit-learn-nextjs-memory-dashboard",
        folder_uid,
        _dashboard_json(timeseries_panel, row_panel),
        resource_opts,
    )
