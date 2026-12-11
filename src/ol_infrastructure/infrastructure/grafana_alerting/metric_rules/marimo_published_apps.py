"""Alert rules for published marimo notebook apps on the data EKS cluster.

What these watch
----------------
The notebook publisher (ol-data-platform services/notebook-publisher) turns a
hub user's notebook into a MarimoNotebook CR in the ``marimo`` namespace
(applications/marimo_data). marimo-operator v0.3.0 runs each CR as a bare Pod
named after the notebook, with no Deployment or ReplicaSet above it. Each app
is author code that one person owns, so its failures are that author's
problem first and the platform's only in aggregate.

Per-app rules
-------------
Every per-app rule joins ``kube_pod_owner{owner_kind="MarimoNotebook"}``, so
it only matches pods the operator created for a CR, and carries the CR's name
as ``notebook``. The owner's hub username is an annotation on the CR
(``ol.mit.edu/owner``) and never reaches the pod or any metric, so the
description says how to read it rather than naming the owner.

- ``MarimoNotebookCrashLooping``: a container or init container seen in
  CrashLoopBackOff in more than one scrape within 10m. A window rather than
  the raw series, because a ``marimo run --sandbox`` container installs the
  notebook's dependencies before serving and can run for minutes between
  crashes, which drops it out of CrashLoopBackOff and would reset ``for_``
  (the same problem PodCrashLoopingWarning in eks_general.py documents for
  slow init containers). More than one sample, so a single crash followed
  by a clean recovery does not fire. A pod that also matches
  MarimoNotebookOOMKilled is left to that rule, so an OOM loop notifies
  once, with the more specific cause.
- ``MarimoNotebookOOMKilled``: a container whose last termination was
  OOMKilled and that restarted at least 3 times in the past hour, the same
  condition and threshold as PodOOMKilledCritical in eks_general.py. It covers
  OOM loops that never reach the crash-loop rule: the kubelet resets a
  container's restart back-off once it has run for 10 minutes, so an app
  killed every 12 minutes restarts at once each time and is almost never seen
  in CrashLoopBackOff, yet restarts five times an hour.
- ``MarimoNotebookFailed``: the pod phase is Failed. With the default
  ``restartPolicy: Always`` this is an eviction (the app exceeded its
  ephemeral-storage limit, or the node went away). The operator does not
  replace it: ``reconcilePod`` recreates a pod only when its spec hash changes
  (internal/controller/marimonotebook_controller.go:228 in v0.3.0), so a
  Failed app stays down until it is republished or deleted.
- ``MarimoNotebookPending``: Pending for 15 minutes. Pending covers scheduling,
  image pull and the copy-content and setup-venv init containers; dependency
  install happens later, in the Running marimo container. On data-qa the one
  live app went from created to Ready in about a second (2026-12-03, warm node
  with the image cached). A cold start that needs a new node and an image
  pull has not been measured; 15 minutes is a guess with room for it, and
  still fires while the author remembers publishing. A quota refusal never gets
  this far: admission rejects the operator's pod create, so the app has no
  pod for any rule here to see, and the quota rule below is the warning for
  that case. A pod stuck in Init:CrashLoopBackOff is also Pending, so this
  rule leaves those to MarimoNotebookCrashLooping.

The generic PodCrashLooping* and PodOOMKilled* rules in eks_general.py
exclude the ``marimo`` namespace so a crash-looping app raises one
notification, not two.

Every selector is scoped to ``cluster=~"data-.*"``, the data cluster in each
environment, so a ``marimo`` namespace on another cluster cannot fire these
rules (and the quota rule cannot reach Rootly from one). The ci/qa vs.
production split the sibling modules use does not apply: it exists to pick a
Warning or Critical tier per environment, and every rule here has one tier.

Platform-wide rules
-------------------
``MarimoPublishedAppsQuotaNearlyFull``: any resource on the namespace's
ResourceQuota above 90% used. At the publisher's defaults every resource the
quota bounds runs out at the same 40 apps, so 90% leaves about four publishes.
A full quota blocks new publishes, not running apps.

The marimo-operator Deployment itself is not given a rule here: it is a
one-replica Deployment that DeploymentUnavailable* in eks_general.py already
matches (``marimo-operator-controller-manager`` in ``marimo-operator-system``),
and routes the way every other data-cluster Deployment is routed. While it is
down, running apps keep serving; publishes, republishes and deletes stop
taking effect.

Routing
-------
Per-app rules carry ``channel=devops-warnings`` and go straight to Slack,
never Rootly: one author's broken notebook is not a platform incident. The
design routes these to the owner through a publisher Slack integration, which
does not exist yet.

The quota rule is a plain ``severity=warning`` and goes to Rootly, like the
other data-cluster platform rules. In production Rootly matches
``cluster="data-production"`` to the Data Platform Escalation Policy, whose
Low path posts to #devops-warnings during business hours and pages nobody.
"""

from collections.abc import Callable

from pulumi import Input, ResourceOptions
from pulumiverse_grafana import alerting

_NAMESPACE = "marimo"
_SCOPE = f'cluster=~"data-.*", namespace="{_NAMESPACE}"'
_APP_ROUTING = {"channel": "devops-warnings"}

_OWNER_LOOKUP = (
    "The owner is the CR's ol.mit.edu/owner annotation: "
    "`kubectl -n {{ $labels.namespace }} get marimo {{ $labels.notebook }} "
    "-o jsonpath='{.metadata.annotations.ol\\.mit\\.edu/owner}'`."
)

_QUOTA_THRESHOLD = 0.9


def _per_notebook(expr: str) -> str:
    """Keep only operator-managed notebook pods and label them with the CR name.

    :param expr: A PromQL vector carrying cluster, namespace and pod labels.
    :returns: The same series, restricted to MarimoNotebook pods and carrying a
        ``notebook`` label.
    :rtype: str
    """
    return (
        f"({expr})\n"
        "* on (cluster, namespace, pod) group_left (notebook)\n"
        "max by (cluster, namespace, pod, notebook) (label_replace("
        f'kube_pod_owner{{{_SCOPE}, owner_kind="MarimoNotebook"}}, '
        '"notebook", "$1", "owner_name", "(.+)"))'
    )


_OOM_LOOP = (
    "sum by (cluster, namespace, pod, container) (\n"
    f'  (kube_pod_container_status_last_terminated_reason{{{_SCOPE}, reason="OOMKilled"}} == 1)\n'
    "  * on (cluster, namespace, pod, container) group_left()\n"
    f"  (increase(kube_pod_container_status_restarts_total{{{_SCOPE}}}[1h]) >= 3)\n"
    ")"
)

_OOM_EXPR = _per_notebook(_OOM_LOOP)

_CRASH_LOOP_EXPR = _per_notebook(
    "(max by (cluster, namespace, pod) (count_over_time("
    f'kube_pod_container_status_waiting_reason{{{_SCOPE}, reason="CrashLoopBackOff"}}[10m]) > 1)\n'
    "or max by (cluster, namespace, pod) (count_over_time("
    f'kube_pod_init_container_status_waiting_reason{{{_SCOPE}, reason="CrashLoopBackOff"}}[10m]) > 1))\n'
    f"unless on (cluster, namespace, pod) ({_OOM_LOOP})"
)

_FAILED_EXPR = _per_notebook(
    "max by (cluster, namespace, pod) "
    f'(kube_pod_status_phase{{{_SCOPE}, phase="Failed"}} == 1)'
)

_PENDING_EXPR = _per_notebook(
    "max by (cluster, namespace, pod) "
    f'(kube_pod_status_phase{{{_SCOPE}, phase="Pending"}} == 1)\n'
    "unless on (cluster, namespace, pod) max by (cluster, namespace, pod) (max_over_time("
    f'kube_pod_init_container_status_waiting_reason{{{_SCOPE}, reason="CrashLoopBackOff"}}[10m]))'
)

_QUOTA_EXPR = (
    "max by (cluster, namespace, resourcequota, resource) "
    f'(kube_resourcequota{{{_SCOPE}, type="used"}})\n'
    "/ max by (cluster, namespace, resourcequota, resource) "
    f'(kube_resourcequota{{{_SCOPE}, type="hard"}} > 0)\n'
    f"> {_QUOTA_THRESHOLD}"
)


def create(
    folder_uid: Input[str],
    rd: Callable[[str], list[alerting.RuleGroupRuleDataArgs]],
    resource_opts: ResourceOptions,
) -> None:
    """Create the alert rules for published marimo notebook apps."""
    alerting.RuleGroup(
        "marimo-published-apps",
        name="marimo-published-apps",
        folder_uid=folder_uid,
        interval_seconds=60,
        rules=[
            alerting.RuleGroupRuleArgs(
                name="MarimoNotebookCrashLooping",
                condition="C",
                for_="5m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", **_APP_ROUTING},
                annotations={
                    "summary": "Published notebook {{ $labels.notebook }} on {{ $labels.cluster }} is crash-looping",
                    "description": "A container in published notebook {{ $labels.notebook }} ({{ $labels.namespace }}/{{ $labels.pod }} on {{ $labels.cluster }}) has been seen in CrashLoopBackOff more than once in every 10-minute window for 5 minutes. The app is crash-looping and is likely down. Usually the notebook itself fails (a dependency that will not install, or an import error; an OOM loop alerts as MarimoNotebookOOMKilled instead): `kubectl -n {{ $labels.namespace }} logs {{ $labels.pod }} -c marimo --previous` and `kubectl -n {{ $labels.namespace }} describe pod {{ $labels.pod }}`. "
                    + _OWNER_LOOKUP,
                },
                datas=rd(_CRASH_LOOP_EXPR),
            ),
            alerting.RuleGroupRuleArgs(
                name="MarimoNotebookOOMKilled",
                condition="C",
                for_="5m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", **_APP_ROUTING},
                annotations={
                    "summary": "Published notebook {{ $labels.notebook }} on {{ $labels.cluster }} is repeatedly OOMKilled",
                    "description": "Container {{ $labels.container }} in published notebook {{ $labels.notebook }} ({{ $labels.namespace }}/{{ $labels.pod }} on {{ $labels.cluster }}) was last terminated OOMKilled and has restarted 3 or more times in the past hour, whether or not it is in CrashLoopBackOff. The notebook needs more memory than its limit, usually because of the data it loads; `kubectl -n {{ $labels.namespace }} describe pod {{ $labels.pod }}` shows the limit. "
                    + _OWNER_LOOKUP,
                },
                datas=rd(_OOM_EXPR),
            ),
            alerting.RuleGroupRuleArgs(
                name="MarimoNotebookFailed",
                condition="C",
                for_="5m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", **_APP_ROUTING},
                annotations={
                    "summary": "Published notebook {{ $labels.notebook }} on {{ $labels.cluster }} has failed",
                    "description": "The pod for published notebook {{ $labels.notebook }} ({{ $labels.namespace }}/{{ $labels.pod }} on {{ $labels.cluster }}) is in phase Failed, most likely evicted for exceeding its ephemeral-storage limit or lost with its node. marimo-operator v0.3.0 does not replace a Failed pod, so the app stays down until the owner republishes it or the pod is deleted (the operator then recreates it). `kubectl -n {{ $labels.namespace }} describe pod {{ $labels.pod }}` shows the reason. "
                    + _OWNER_LOOKUP,
                },
                datas=rd(_FAILED_EXPR),
            ),
            alerting.RuleGroupRuleArgs(
                name="MarimoNotebookPending",
                condition="C",
                for_="15m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning", **_APP_ROUTING},
                annotations={
                    "summary": "Published notebook {{ $labels.notebook }} on {{ $labels.cluster }} has been Pending for 15 minutes",
                    "description": "The pod for published notebook {{ $labels.notebook }} ({{ $labels.namespace }}/{{ $labels.pod }} on {{ $labels.cluster }}) has been Pending for 15 minutes: unschedulable, stuck pulling its image, or stuck in an init container. `kubectl -n {{ $labels.namespace }} describe pod {{ $labels.pod }}` shows which. "
                    + _OWNER_LOOKUP,
                },
                datas=rd(_PENDING_EXPR),
            ),
            alerting.RuleGroupRuleArgs(
                name="MarimoPublishedAppsQuotaNearlyFull",
                condition="C",
                for_="15m",
                no_data_state="OK",
                exec_err_state="OK",
                labels={"severity": "warning"},
                annotations={
                    "summary": "Published-apps quota {{ $labels.resource }} above 90% on {{ $labels.cluster }}",
                    "description": "ResourceQuota {{ $labels.namespace }}/{{ $labels.resourcequota }} on {{ $labels.cluster }} has used more than 90% of {{ $labels.resource }} for 15 minutes. Once it is full, new publishes are refused at admission; running apps are unaffected. Either raise the quota in applications/marimo_data/__main__.py or unpublish idle apps (`kubectl -n {{ $labels.namespace }} get marimos`).",
                },
                datas=rd(_QUOTA_EXPR),
            ),
        ],
        opts=resource_opts,
    )
