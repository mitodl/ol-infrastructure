# ruff: noqa: ERA001, E501
"""K8s application deployment components."""

import hashlib
import json
import re
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

import pulumi_kubernetes as kubernetes
from kubernetes.utils.quantity import parse_quantity
from pulumi import (
    Alias,
    ComponentResource,
    CustomTimeouts,
    Output,
    Resource,
    ResourceOptions,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

from bridge.lib.magic_numbers import (
    DEFAULT_NGINX_PORT,
    DEFAULT_REDIS_PORT,
    DEFAULT_WSGI_BACKPRESSURE,
    DEFAULT_WSGI_BLOCKING_THREADS,
    DEFAULT_WSGI_PORT,
    MAXIMUM_K8S_NAME_LENGTH,
)
from bridge.lib.versions import NGINX_VERSION
from ol_infrastructure.lib.aws.eks_helper import cached_image_uri, ecr_image_uri
from ol_infrastructure.lib.k8s_vpa import make_vpa
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Component,
    KubernetesServiceAppProtocol,
)
from ol_infrastructure.lib.pulumi_helper import parse_stack

# Kubernetes' default terminationGracePeriodSeconds.
DEFAULT_TERMINATION_GRACE_PERIOD_SECONDS = 30

ALERT_TIER_LABEL = "ol.mit.edu/alert_tier"

# The release (calver) a pod runs. Release-workflow apps deploy by image
# digest, so the image reference no longer says which release that is.
RELEASE_VERSION_LABEL = "ol.mit.edu/version"
# A Kubernetes label value: at most 63 characters, alphanumeric at both ends.
_LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")


def truncate_k8s_metanames(name: str) -> str:
    return name[:MAXIMUM_K8S_NAME_LENGTH].rstrip("-_.")


def webapp_deployment_name(application_name: str) -> str:
    """Name of the webapp Deployment OLApplicationK8s creates."""
    return truncate_k8s_metanames(f"{application_name}-app")


def celery_worker_deployment_name(application_name: str, worker_name: str) -> str:
    """Name of a celery worker Deployment OLApplicationK8s creates."""
    return truncate_k8s_metanames(
        f"{application_name}-{worker_name}-celery-worker".replace("_", "-")
    )


def celery_beat_deployment_name(application_name: str) -> str:
    """Name of the celery beat Deployment OLApplicationK8s creates."""
    return truncate_k8s_metanames(f"{application_name}-celery-beat".replace("_", "-"))


def scheduled_job_name(application_name: str, job_name: str) -> str:
    """Name of a CronJob OLApplicationK8s creates."""
    return truncate_k8s_metanames(f"{application_name}-{job_name}".replace("_", "-"))


def dev_shell_deployment_name(application_name: str) -> str:
    """Name of the developer shell Deployment OLApplicationK8s creates."""
    return truncate_k8s_metanames(f"{application_name}-dev-shell".replace("_", "-"))


def application_deployment_names(
    application_name: str,
    celery_worker_configs: "list[OLApplicationK8sCeleryWorkerConfig] | None" = None,
    celery_beat_config: "OLApplicationK8sCeleryBeatConfig | None" = None,
    dev_shell_config: "OLApplicationK8sDevShellConfig | None" = None,
) -> list[str]:
    """Deployment names OLApplicationK8s will create, without constructing it.

    Same list as the ``all_deployment_names`` property, but computable *before*
    the component exists, because the names depend only on the arguments here.

    This exists to break an ordering cycle. Secrets consumed via
    ``env_from_secret_names`` are mounted with ``envFrom``, so their values
    become pod environment variables that are fixed at pod start -- updating the
    Kubernetes Secret does not touch a running pod. The fix is
    ``restart_targets`` on the ``OLVaultK8SSecret``, which needs the deployment
    names; but those secrets must be created *before* the component, because the
    component takes their names as input. Calling this first resolves it::

        targets = [
            OLVaultRestartTarget(kind="Deployment", name=name)
            for name in application_deployment_names(
                application_name=Services.xpro,
                celery_worker_configs=worker_configs,
                celery_beat_config=beat_config,
            )
        ]
        secret_names, _ = create_secrets(..., restart_targets=targets)
        app = OLApplicationK8s(OLApplicationK8sConfig(
            env_from_secret_names=secret_names, ...
        ))

    Deliberately does NOT take the full ``OLApplicationK8sConfig``: that config
    needs ``env_from_secret_names``, which is what the caller is still trying to
    build. Pass only the three fields the names actually derive from.
    """
    names = [webapp_deployment_name(application_name)]
    for worker_config in celery_worker_configs or []:
        names.append(  # noqa: PERF401
            celery_worker_deployment_name(
                application_name, worker_config.worker_name or ""
            )
        )
    if celery_beat_config is not None:
        names.append(celery_beat_deployment_name(application_name))
    if dev_shell_config is not None:
        names.append(dev_shell_deployment_name(application_name))
    return names


def default_probe_configs(port: int) -> dict[str, kubernetes.core.v1.ProbeArgs]:
    """Probes against the django-health-check endpoints on ``port``.

    Built per-instance rather than held as a class default so the port tracks
    whatever the application container actually listens on. Apps with the nginx
    sidecar are probed at the sidecar; apps without it are probed at Granian.

    Liveness is a TCP connect, not an HTTP GET, while readiness and startup stay
    on HTTP. An HTTP liveness request has to be served by the same bounded pool
    of Granian blocking threads that is serving user traffic, so a pod that is
    merely saturated fails liveness and gets restarted -- which removes capacity
    from an already-overloaded service and makes the saturation worse. Granian's
    maintainer reports exactly this pod-churn spiral in emmett-framework/granian
    discussion #663. A TCP connect is answered by the listener rather than by a
    worker thread, so it distinguishes "the process is gone" from "the process
    is busy".

    Readiness is the harder half, because there is nowhere else to put it.
    Granian serves one application listener; its metrics listener answers from
    the Rust runtime and knows nothing about whether Django can reach its
    dependencies, so it cannot stand in for a readiness check. Readiness
    therefore shares the port -- and the ``--backpressure`` connection budget --
    with user traffic, and a probe that competes for the resource it is meant to
    report on will report on it wrongly under exactly the conditions that matter.

    Two things follow, and both are load-bearing:

    1. ``backpressure`` must be sized from the connection population, not from
       ``blocking_threads`` (see ``GranianConfig.backpressure``). When the budget
       was ``2 * blocking_threads``, idle APISix keepalives consumed all of it and
       readiness timed out on ~80% of attempts against pods whose worker threads
       were 1-2% busy.
    2. The failure budget here is deliberately wide -- 6 failures at a 15s period,
       ~90s of sustained failure before eviction, against a 5s timeout. Readiness
       failure from connection-level contention is correlated across replicas
       because every replica shares the cause, so eviction does not shed load onto
       healthy pods, it empties the EndpointSlice. Kubernetes has no
       minimum-available floor for readiness the way PodDisruptionBudgets bound
       voluntary disruption, so an empty EndpointSlice is a reachable state, and
       APISix answers it with an instant "no valid upstream node" 503 rather than
       a slow 200. Serving slowly from a saturated pod beats serving nothing.

    An earlier version of this docstring called the liveness trade-off benign --
    "the pod is pulled from the Service endpoints and stops receiving traffic, it
    just is not killed automatically". The xpro outage of 2026-08-31 falsified
    that: with liveness on TCP there is no restart to break the loop, readiness
    never recovers on its own because the keepalive connections do not go away,
    and the condition persisted from the rollout until it was diagnosed by hand
    the next morning. TCP liveness is still right; what was wrong was treating
    endpoint removal as the safe failure mode.
    """
    return {
        # Liveness probe to check that the process is still there at all. See the
        # docstring for why this is TCP while the other two probes are HTTP.
        "liveness_probe": kubernetes.core.v1.ProbeArgs(
            tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(port=port),
            initial_delay_seconds=30,  # Wait 30 seconds before first probe
            period_seconds=30,
            failure_threshold=3,  # Consider failed after 3 attempts
            timeout_seconds=3,
        ),
        # Readiness probe to check if the application is ready to serve traffic
        "readiness_probe": kubernetes.core.v1.ProbeArgs(
            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                path="/health/readiness/",
                port=port,
            ),
            initial_delay_seconds=15,  # Wait 15 seconds before first probe
            period_seconds=15,
            # ~90s of sustained failure before the pod leaves the EndpointSlice.
            # See the docstring: this failure is correlated across replicas, so
            # evicting fast empties the endpoints rather than shedding load.
            failure_threshold=6,
            timeout_seconds=5,
        ),
        # Startup probe to ensure the application is fully initialized before other probes start
        "startup_probe": kubernetes.core.v1.ProbeArgs(
            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                path="/health/startup/",
                port=port,
            ),
            initial_delay_seconds=10,  # Wait 10 seconds before first probe
            period_seconds=10,  # Probe every 10 seconds
            failure_threshold=12,  # Allow up to 2 minutes (12 x 10s) for startup
            success_threshold=1,
            timeout_seconds=5,
        ),
    }


class OLApplicationK8sCeleryRedisConfig(BaseModel):
    """The celery broker's Redis, as the workers' KEDA ScaledObjects reach it.

    One per application: every worker of an app consumes from the same broker.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    host: Output[str]
    password: str | Output[str]
    port: int = DEFAULT_REDIS_PORT
    database_index: str = "1"


class OLApplicationK8sCeleryWorkerConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    application_name: str = "main.celery:app"
    queue_name: str | None = None
    worker_name: str | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "FATAL"] = (
        "INFO"
    )
    queues: list[str] = ["default"]
    resource_requests: dict[str, str] = Field(default={"cpu": "250m", "memory": "2Gi"})
    resource_limits: dict[str, str] = Field(
        default={"memory": "2Gi"},
    )
    min_replicas: NonNegativeInt = 1
    max_replicas: NonNegativeInt = 10
    autoscale_queue_depth: NonNegativeInt = 10
    # Resident set size, in KiB, above which celery retires a pool child. Checked
    # after each task returns, so it bounds what a child *carries into the next
    # task* -- it cannot stop a single task that blows the cgroup limit on its own.
    # Without it the only recycle trigger is --max-tasks-per-child (100), so a
    # child that balloons on task 1 stays resident for 99 more and the kernel
    # OOM-kills the whole container, taking unrelated in-flight tasks with it.
    # Size it so master + concurrency * (cap + one task's growth) clears the
    # *smallest* limit the pod can run under, which under a VPA is the floor-
    # derived limit, not the declared one.
    max_memory_per_child_kib: PositiveInt | None = None
    # Stop Pulumi from blocking the update until every replica is available.
    # Pulumi's Deployment await wants *all* KEDA-set replicas up at once, and
    # it re-runs that await on every later `up` once it has failed, even with
    # no diff. A worker KEDA pins near max_replicas on spot capacity may never
    # clear that bar: mit-learn's embeddings worker (30 x 1 CPU) failed two
    # production deploys in a row on 2026-09-29, while the cluster took 29 spot
    # interruptions in 41 minutes. Workers have no readiness probe, so the await
    # only proves pods were scheduled and their container started. The webapp
    # Deployment (and pre-deploy Job, if configured) still gate the same image.
    skip_rollout_await: bool = False
    run_beat: bool = (
        False  # Deprecated: use celery_beat_config on OLApplicationK8sConfig instead
    )

    @field_validator("queue_name", "worker_name")
    @classmethod
    def validate_non_empty(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            msg = "must be None or a non-empty, non-whitespace string"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def resolve_worker_name(self) -> "OLApplicationK8sCeleryWorkerConfig":
        """Derive worker_name from queue_name if not explicitly set.

        worker_name drives K8s resource names, pod labels, and the KEDA Redis
        listName.  queue_name drives the -Q CLI flag passed to the celery worker.
        Keeping them separate allows a worker to consume from all queues (no -Q)
        while still scaling on a specific Redis list.
        """
        if self.worker_name is None:
            if self.queue_name is None:
                msg = "At least one of 'queue_name' or 'worker_name' must be set"
                raise ValueError(msg)
            self.worker_name = self.queue_name
        return self


class OLApplicationK8sCeleryBeatConfig(BaseModel):
    """Configuration for a standalone celery beat scheduler deployment.

    Use this instead of run_beat=True on a worker. A dedicated beat deployment
    runs exactly one replica and is never autoscaled, ensuring only one scheduler
    writes to the RedBeat Redis keys at any time.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    application_name: str = "main.celery:app"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "FATAL"] = (
        "INFO"
    )
    resource_requests: dict[str, str] = Field(
        default={"cpu": "100m", "memory": "512Mi"}
    )
    resource_limits: dict[str, str] = Field(default={"memory": "512Mi"})
    scheduler: str = "celery.beat.PersistentScheduler"


class OLApplicationK8sScheduledJobConfig(BaseModel):
    """Configuration for a CronJob running a command in the application image.

    For recurring maintenance that belongs to the application but does not belong
    in celery: reindex sweeps, cache warms, reconciliation passes. Each entry
    becomes one CronJob whose pod carries the application's image, env, volumes
    and security group, so the command sees exactly what the webapp sees.

    Not a substitute for celery beat. Use ``celery_beat_config`` for work the
    application already schedules internally; use this when the work is a
    management command that should run on a wall-clock schedule regardless of
    whether the app's own scheduler is healthy.

    Deliberately NOT run via ``pre_deploy_commands``: those block the rollout and
    fire on every deploy, which is wrong for anything slow or periodic.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    name: str = Field(
        description=(
            "Short name for this job, unique within the application. Becomes part "
            "of the CronJob name and its pod labels."
        )
    )
    schedule: str = Field(description="Cron schedule, e.g. '30 4 * * 0'.")
    command: list[str] = Field(description="Command array to run in the app image.")
    resource_requests: dict[str, str] = Field(
        default={"cpu": "100m", "memory": "512Mi"}
    )
    resource_limits: dict[str, str] = Field(default={"memory": "512Mi"})
    # Forbid rather than Replace: these jobs are expected to be idempotent but not
    # necessarily safe to run twice at once, and a long run overlapping itself is a
    # signal worth seeing rather than papering over by killing the in-flight one.
    concurrency_policy: Literal["Allow", "Forbid", "Replace"] = "Forbid"
    # A missed schedule (node pressure, controller restart) should be picked up if
    # it can still start promptly, and otherwise skipped rather than stampeding.
    starting_deadline_seconds: PositiveInt = 600
    successful_jobs_history_limit: NonNegativeInt = 1
    # Keep more failures than successes: on a weekly schedule a failure can
    # otherwise age out before anyone looks at it.
    failed_jobs_history_limit: NonNegativeInt = 3
    backoff_limit: NonNegativeInt = 1
    active_deadline_seconds: PositiveInt | None = Field(
        default=None,
        description=(
            "Hard timeout for one run. Leave unset for jobs whose duration scales "
            "with data volume, where a wrong guess turns a slow run into a failure."
        ),
    )
    suspend: bool = Field(
        default=False,
        description="Create the CronJob but do not schedule it. Useful for landing a job ahead of the environment being ready for it.",
    )


class OLApplicationK8sDevShellConfig(BaseModel):
    """Configuration for a long-lived developer shell Deployment.

    A Deployment of the application image with the webapp's env, secrets,
    volumes, service account and security group, whose pod does nothing until
    a developer ``kubectl exec``s into it to run ``manage.py`` commands, a
    Django shell, or ad-hoc scripts. It exists because none of the other pods
    are a safe place for that work: the webapp is autoscaled and VPA-evicted,
    celery workers are KEDA-scaled to zero and sized for their task mix, and a
    pre-deploy Job is gated on the rollout. A session in any of them can be
    OOMKilled or scaled away mid-command.

    It is launch-on-request. The Deployment is created with zero replicas and
    Pulumi ignores ``spec.replicas`` from then on, so a developer scales it up,
    works, and scales it back down, and a deploy in between rolls the image
    without resetting the count::

        kubectl -n <ns> scale deploy/<app>-dev-shell --replicas=1
        kubectl -n <ns> exec -it deploy/<app>-dev-shell -- bash
        kubectl -n <ns> scale deploy/<app>-dev-shell --replicas=0

    Nothing scales it down automatically. A forgotten shell holds its memory
    request until someone notices, which is the accepted cost of not having a
    reaper with RBAC over the Deployment.

    What keeps a session alive once it is up:

    * Labels that match no other Deployment's selector, so no HPA, KEDA
      ScaledObject or VPA counts or resizes this pod. Do not create a VPA for
      it; its whole point is a fixed, generous memory limit.
    * No Service routes to it and it exposes no ports.
    * ``karpenter.sh/do-not-disrupt`` on the pod, so node consolidation does
      not evict it under someone.
    * ``Recreate`` strategy, so a rollout never runs two shells or waits on
      surge capacity.

    What does NOT keep a session alive, deliberately: the pod runs the same
    image as the webapp, so every application deploy rolls it. That is the
    right trade -- a shell running last week's code against a freshly migrated
    database is worse than an interrupted session -- but it means long-running
    commands should be started with the deploy schedule in mind. The rollout
    sends SIGTERM to PID 1 (``sleep``), which ignores it, so an exec'd command
    gets the pod's full termination grace period before SIGKILL.

    The pod is included in ``all_deployment_names`` and so in Vault secret
    ``restart_targets``: credential rotation restarts it, because a shell whose
    database password has expired is not useful either.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    command: list[str] = Field(
        default=["sleep", "infinity"],
        description="Container entrypoint. Must block forever without using resources.",
    )
    resource_requests: dict[str, str] = Field(default={"cpu": "250m", "memory": "4Gi"})
    resource_limits: dict[str, str] = Field(default={"memory": "4Gi"})
    termination_grace_period_seconds: PositiveInt = Field(
        default=60,
        description=(
            "How long an exec'd command gets to finish when a deploy rolls the pod. "
            "With the Recreate strategy the deploy's rollout waits this long, so "
            "keep it short enough not to stall a release."
        ),
    )


class OLApplicationK8sWebappIngressConfig(BaseModel):
    """Restrict which pods can open connections to the webapp pods.

    The component creates a NetworkPolicy on the webapp pods that admits the
    application port only from the gateway pods, and the granian metrics port
    (when the component creates a PodMonitor for it) only from the metrics
    scraper's namespace. Apps that sign
    users in from the ``X-Userinfo`` header APISIX sets cannot tell a header
    APISIX wrote from one any other client wrote, so only APISIX should be
    able to reach them.

    Every other source is refused, including the app's own celery, dev shell
    and deploy Job pods. Kubelet probes are not affected: the VPC CNI policy
    agent admits the node's own address. Egress is not restricted.
    """

    gateway_namespace: str = "operations"
    gateway_pod_labels: dict[str, str] = Field(
        default={
            "app.kubernetes.io/name": "apache-apisix",
            "app.kubernetes.io/component": "gateway",
        }
    )
    metrics_scraper_namespace: str = "grafana"


class GranianConfig(BaseModel):
    """Configuration for running applications with the Granian ASGI/WSGI server.

    When set on OLApplicationK8sConfig, the component will generate the granian
    command/args, select the appropriate nginx config, expose a metrics port, and
    create a PodMonitor — replacing the manual if/else blocks in each caller.

    The supported subset of granian CLI options is: interface, host, port, workers,
    runtime_mode, runtime_threads, blocking_threads, backpressure, no_ws,
    workers_max_rss, blocking_threads_idle_timeout, respawn_failed_workers,
    respawn_interval, backlog, log_level, application_module, reload,
    reload_ignore_dirs, workers_kill_timeout, and metrics-related flags.

    **Concurrency defaults:** ``workers``, ``runtime_threads`` and ``runtime_mode`` track
    Granian's own CLI defaults (1 / 1 / auto); scale horizontally with replicas rather
    than with workers per pod.  ``blocking_threads`` and ``backpressure`` are resolved
    explicitly for WSGI apps instead of being left to Granian's
    ``backpressure = backlog // workers`` / ``blocking_threads = backpressure // 2``
    derivation, which yielded 32 GIL-competing threads per worker at the old defaults.
    The two are resolved independently: ``blocking_threads`` bounds concurrent Python
    work, ``backpressure`` bounds accepted connections, and connections here are mostly
    idle gateway keepalives rather than requests. See the ``backpressure`` field for
    what deriving one from the other cost in production.

    **Port/nginx coupling:** when ``import_nginx_config=True`` on
    ``OLApplicationK8sConfig``, the nginx config proxies to a fixed upstream address
    (typically ``127.0.0.1:{DEFAULT_WSGI_PORT}``). Overriding ``port`` without also
    supplying a custom ``nginx_config_filename`` whose content matches the new port
    will silently misdirect traffic. A cross-model validator on
    ``OLApplicationK8sConfig`` enforces this constraint at stack evaluation time.
    """

    interface: Literal["wsgi", "asgi", "asginl"] = "wsgi"
    host: str = "0.0.0.0"  # noqa: S104
    port: Annotated[int, Field(ge=1, le=65535)] = DEFAULT_WSGI_PORT
    workers: PositiveInt = 1
    runtime_mode: str | None = None
    runtime_threads: PositiveInt = 1
    blocking_threads: PositiveInt | None = None
    """Size of the Python thread pool that executes WSGI request handlers (granian
    ``--blocking-threads``). These threads compete for the GIL, so this is a concurrency
    knob, not a throughput knob -- keep it within a small multiple of the container's CPU
    allocation. Only meaningful for ``interface='wsgi'``; Granian forces it to 1 for
    asgi/asginl. When ``None`` on a WSGI app, resolves to
    ``DEFAULT_WSGI_BLOCKING_THREADS`` rather than letting Granian derive it from
    ``backpressure // 2``."""
    backpressure: PositiveInt | None = None
    """Maximum *connections* a single worker will accept before it stops draining the
    accept queue (granian ``--backpressure``). Not requests: a connection consumes this
    budget for as long as it is open, whether or not it is carrying a request. Excess
    connections wait in the kernel backlog. When ``None`` on a WSGI app, resolves to
    ``DEFAULT_WSGI_BACKPRESSURE``.

    This used to resolve to ``2 * blocking_threads``, which assumed one connection
    implies one request in flight. That assumption held only while an nginx sidecar
    absorbed the connection fan-in. With the sidecar gone, APISix keeps upstream
    keepalive connections open directly against Granian, and idle keepalives alone
    exhausted the budget: xpro sat pinned at exactly 16 active connections per pod with
    its blocking threads 1-2% busy, which starved the readiness probe (same port, same
    budget) and emptied the EndpointSlice, and ~26% of xpro requests were answered with
    an instant APISix 503 on 2026-08-31. Size this from the plausible connection
    population, never from ``blocking_threads``; ``blocking_threads`` is what limits
    concurrent Python work."""
    no_ws: bool = True
    limit_workers_max_rss: bool = True
    """When ``True`` (default), derive ``--workers-max-rss`` from the container memory
    limit; see ``resolve_workers_max_rss``.  Set to ``False`` to disable the flag
    entirely (e.g. for ASGI apps without a fixed memory budget or when the limit is
    managed externally)."""
    workers_max_rss: PositiveInt | None = None
    """Explicit per-worker RSS cap in MiB.  When ``None`` and ``limit_workers_max_rss``
    is ``True``, the value is derived from the container ``resource_limits["memory"]``
    by ``resolve_workers_max_rss``.  Set explicitly only to override the computed
    value."""
    worker_startup_rss: PositiveInt | None = None
    """RSS in MiB of a newly spawned worker shortly after it has imported the app,
    measured per app. Subtracted from the memory budget before it is split into a
    per-worker cap.

    A planned respawn (RSS cap, lifetime) starts the replacement worker before stopping
    the old one and keeps both for ``respawn_interval`` (granian/server/common.py
    ``_respawn_workers``, v2.7.4 and v2.8.2). So the moment a cap trips, the container
    holds every worker at up to the cap plus a new worker. Without this term, one worker
    at 90% of the limit plus an app import exceeds the limit, and the graceful respawn
    becomes the OOMKill the cap exists to prevent. ``None`` leaves it out of the
    derivation, which is only safe where the cap never trips."""
    blocking_threads_idle_timeout: PositiveInt | None = None
    """Seconds before an idle blocking thread is retired (granian ``--blocking-threads-idle-timeout``). Omitted when ``None``."""
    respawn_failed_workers: bool = True
    respawn_interval: PositiveFloat | None = None
    """Seconds Granian keeps the old worker running after starting its replacement
    during a planned respawn (granian ``--respawn-interval``, default 3.5). ``None``
    takes Granian's default.

    Granian 2.8.x has no listener in the main process: each worker binds its own
    SO_REUSEPORT socket only after importing the app, and the old worker is stopped
    once this interval elapses whether or not the new one is listening. At workers=1 an
    interval shorter than the app's import time leaves the pod refusing connections for
    the difference. Size it above the measured worker cold start. On 2.7.x the main
    process holds the listener, so connections queue instead and this only sets how
    long two workers overlap. Crash respawns do not wait for it either way."""
    backlog: PositiveInt | None = 128
    """Kernel listen backlog (granian ``--backlog``). Now that ``backpressure`` and
    ``blocking_threads`` are resolved explicitly this no longer feeds Granian's own
    derivations, so it means only what it says: how many connections queue outside the
    workers."""
    reload: bool = False
    """Restart the workers when a file under the working directory changes (granian
    ``--reload``). For development clusters, where source is synced into the running
    container. The image needs the ``granian[reload]`` extra; without it Granian logs
    an error and exits at startup.

    Granian turns off the RSS monitor, worker lifetime and the metrics exporter while
    the reloader runs (granian/server/common.py, verified at v2.7.4), so
    ``--workers-max-rss`` and ``--metrics`` are accepted and ignored."""
    reload_ignore_dirs: list[str] = Field(default_factory=list)
    """Directory names whose changes do not trigger a reload (granian
    ``--reload-ignore-dirs``, one flag per entry). Added to the watchfiles defaults."""
    workers_kill_timeout: Annotated[int, Field(ge=1, le=1800)] | None = None
    """Seconds to wait before killing a worker that did not stop gracefully (granian
    ``--workers-kill-timeout``, 1 to 1800). Omitted when ``None``, which leaves Granian
    waiting indefinitely. Every reload waits this long for a worker whose application
    threads keep it alive."""
    log_level: str = "warning"
    application_module: str = "main.wsgi:application"
    enable_metrics: bool = True
    metrics_port: Annotated[int, Field(ge=1, le=65535)] = 9090
    metrics_scrape_interval: PositiveInt = 30
    nginx_config_filename: str = "web.conf_granian"
    static_path_mounts: list[str] = Field(
        default_factory=list,
        description=(
            "Paths to mount as Granian static file directories. Each entry produces a "
            "'--static-path-mount <path>' argument pair. Granian supports multiple "
            "static path mounts simultaneously."
        ),
    )
    static_path_routes: list[str] = Field(
        default_factory=list,
        description=(
            "Route to serve each static_path_mounts entry under, paired positionally "
            "(index N here maps to index N there) into '--static-path-route <route>' "
            "flags. Leave empty for a single mount to take Granian's default of "
            "'/static'. Required -- and validated below -- as soon as "
            "static_path_mounts has more than one entry: Granian pairs mounts to "
            "routes positionally and refuses to start rather than falling back to a "
            "shared route (granian/server/common.py::_init_static_mounts, verified "
            "at v2.7.4). There is also no cross-mount fallthrough on a miss within a "
            "route -- src/files.rs::match_static_file returns on the first matching "
            "mount's NotFound rather than trying a second one -- so two mounts can "
            "only serve two genuinely distinct routes, never one route with a "
            "priority-ordered fallback the way nginx's try_files could."
        ),
    )
    static_path_expires: NonNegativeInt | None = Field(
        default=None,
        description=(
            "Seconds to advertise in the 'Cache-Control: max-age' header Granian "
            "attaches to statically served files ('--static-path-expires'). Granian's "
            "own default is 86400, an order of magnitude shorter than the 'expires "
            "max' the nginx sidecars used, so apps migrating off the sidecar should "
            "set this explicitly rather than inherit the regression. Zero is a "
            "meaningful value upstream -- it disables the header entirely -- so this "
            "is NonNegativeInt; use None to leave the flag off and take Granian's "
            "default."
        ),
    )

    @field_validator("nginx_config_filename")
    @classmethod
    def validate_nginx_config_filename(cls, v: str) -> str:
        """Ensure nginx_config_filename is a simple filename with no path traversal."""
        p = Path(v)
        if p.name != v or ".." in p.parts:
            msg = (
                "granian_config.nginx_config_filename must be a plain filename "
                "with no path separators or '..' components"
            )
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def validate_static_path_routes(self) -> "GranianConfig":
        """Fail at synth time, not container startup, on a mount/route mismatch.

        Mirrors granian's own check (``_init_static_mounts``) so a misconfiguration
        shows up in ``pulumi preview`` instead of a CrashLoopBackOff.
        """
        mounts, routes = len(self.static_path_mounts), len(self.static_path_routes)
        if routes and routes != mounts:
            msg = (
                f"granian_config.static_path_routes has {routes} entries but "
                f"static_path_mounts has {mounts}; Granian pairs them positionally "
                "and requires equal lengths whenever static_path_routes is set."
            )
            raise ValueError(msg)
        if mounts > 1 and not routes:
            msg = (
                f"granian_config.static_path_mounts has {mounts} entries but "
                "static_path_routes is empty. Granian requires one explicit "
                "--static-path-route per mount as soon as there is more than one; "
                "with none given it raises ConfigurationError('static_path') at "
                "startup rather than sharing a default route across them."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_reload_ignore_dirs(self) -> "GranianConfig":
        """Reject ignore dirs that no reloader would read."""
        if self.reload_ignore_dirs and not self.reload:
            msg = (
                "granian_config.reload_ignore_dirs is set but reload is False, so "
                "nothing watches for changes. Set reload=True or remove it."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def resolve_concurrency(self) -> "GranianConfig":
        """Resolve blocking_threads/backpressure at config time, not at build_args time.

        Doing this here rather than inside ``build_args()`` keeps the effective values
        inspectable from the model, which is what makes them testable and greppable in a
        stack's Pulumi state.

        Granian hard-codes ``blocking_threads=1`` for the async interfaces, so an explicit
        value there would be silently ignored. A config that reads as tuned but isn't is
        worse than a synth-time failure, hence the ValueError.
        """
        if self.interface == "wsgi":
            if self.blocking_threads is None:
                self.blocking_threads = DEFAULT_WSGI_BLOCKING_THREADS
            if self.backpressure is None:
                self.backpressure = DEFAULT_WSGI_BACKPRESSURE
        elif self.blocking_threads is not None and self.blocking_threads > 1:
            msg = (
                f"granian_config.blocking_threads={self.blocking_threads} was set with "
                f"interface='{self.interface}', but Granian forces blocking_threads=1 "
                "for the asgi/asginl interfaces and ignores the flag. Remove the setting "
                "or switch to interface='wsgi'."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_worker_startup_rss(self) -> "GranianConfig":
        """Reject a startup RSS that the cap derivation would never read."""
        if self.worker_startup_rss is not None and (
            self.workers_max_rss is not None or not self.limit_workers_max_rss
        ):
            msg = (
                "granian_config.worker_startup_rss only feeds the derived "
                "--workers-max-rss, but workers_max_rss is set explicitly or "
                "limit_workers_max_rss is False. Remove it, or fold the headroom into "
                "the explicit cap."
            )
            raise ValueError(msg)
        return self

    def resolve_workers_max_rss(self, memory_limit: str) -> "GranianConfig":
        """Return a copy with ``workers_max_rss`` derived from a container memory limit.

        ``floor((0.9 * limit_mib - worker_startup_rss) / workers)``: during a planned
        respawn every worker can sit at the cap while the replacement imports, so that
        total has to fit. The remaining 10% covers the Granian main process and growth
        between RSS samples (``--rss-sample-interval``, 30s).

        The limit is the one declared in the manifest. The kernel enforces the pod's
        admitted limit, which a VPA can set lower, so size the declared limit as the
        lowest one a pod can be admitted with.
        """
        if not self.limit_workers_max_rss or self.workers_max_rss is not None:
            return self
        budget_mib = int(parse_quantity(memory_limit)) * 0.9 / (1024 * 1024)
        startup_rss = self.worker_startup_rss or 0
        cap = int((budget_mib - startup_rss) // self.workers)
        if cap <= startup_rss:
            msg = (
                f"A {memory_limit} memory limit leaves a {cap}MiB --workers-max-rss for "
                f"{self.workers} worker(s) after reserving worker_startup_rss="
                f"{startup_rss}MiB for a respawn. A cap at or below a fresh worker's RSS "
                "respawns continuously. Raise the memory limit or lower workers."
            )
            raise ValueError(msg)
        return self.model_copy(update={"workers_max_rss": cap})

    def _reload_args(self) -> list[str]:
        if not self.reload:
            return []
        args = ["--reload"]
        for directory in self.reload_ignore_dirs:
            args += ["--reload-ignore-dirs", directory]
        return args

    def build_args(self) -> list[str]:
        """Build the granian CLI argument list from this configuration."""
        args = [
            "--interface",
            self.interface,
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--workers",
            str(self.workers),
        ]
        if self.no_ws:
            args.append("--no-ws")
        for flag, value in (
            ("--runtime-mode", self.runtime_mode),
            ("--runtime-threads", self.runtime_threads),
            ("--blocking-threads", self.blocking_threads),
            ("--backpressure", self.backpressure),
            ("--workers-max-rss", self.workers_max_rss),
            ("--blocking-threads-idle-timeout", self.blocking_threads_idle_timeout),
            ("--respawn-interval", self.respawn_interval),
            ("--workers-kill-timeout", self.workers_kill_timeout),
        ):
            if value is not None:
                args += [flag, str(value)]
        # Emitted after the loop rather than inside it so the relative order of
        # --respawn-failed-workers and --backlog matches what deployed stacks
        # already have, keeping the pulumi diff to the genuinely new flags.
        if self.respawn_failed_workers:
            args.append("--respawn-failed-workers")
        if self.backlog is not None:
            args += ["--backlog", str(self.backlog)]
        if self.enable_metrics:
            args += [
                "--metrics",
                "--metrics-scrape-interval",
                str(self.metrics_scrape_interval),
                "--metrics-address",
                "0.0.0.0",  # noqa: S104
                "--metrics-port",
                str(self.metrics_port),
            ]
        for route in self.static_path_routes:
            args += ["--static-path-route", route]
        for path in self.static_path_mounts:
            args += ["--static-path-mount", path]
        if self.static_path_expires is not None:
            args += ["--static-path-expires", str(self.static_path_expires)]
        args += self._reload_args()
        args += ["--log-level", self.log_level, self.application_module]
        return args


class OLApplicationK8sKedaWebappScalingConfig(BaseModel):
    """KEDA-based webapp scaling configuration.

    When set on ``OLApplicationK8sConfig.webapp_keda_config``, the component
    creates a KEDA ``ScaledObject`` targeting the webapp deployment instead of a
    native ``HorizontalPodAutoscaler``.  This enables more sophisticated scaling
    triggers (Prometheus metrics, external queues) beyond what HPA natively
    supports.

    The caller is responsible for creating any ``TriggerAuthentication`` resource
    referenced by ``trigger_authentication_name``.  The component passes the name
    through to each trigger's ``authenticationRef`` automatically when provided.

    ``min_replicas`` and ``max_replicas`` are inherited from
    ``OLApplicationK8sConfig.application_min_replicas`` / ``application_max_replicas``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    polling_interval: int = Field(
        default=60, description="Seconds between trigger evaluations."
    )
    cooldown_period: int = Field(
        default=300,
        description="Seconds to wait before scaling down after last trigger.",
    )
    scale_up_stabilization_seconds: int = Field(
        default=60, description="Stabilization window before scaling up (seconds)."
    )
    scale_up_percent: int = Field(
        default=50, description="Maximum scale-up percent per period."
    )
    scale_up_period_seconds: int = Field(
        default=60, description="Period for scale-up policy evaluation (seconds)."
    )
    scale_down_stabilization_seconds: int = Field(
        default=300, description="Stabilization window before scaling down (seconds)."
    )
    scale_down_percent: int = Field(
        default=10, description="Maximum scale-down percent per period."
    )
    scale_down_period_seconds: int = Field(
        default=300, description="Period for scale-down policy evaluation (seconds)."
    )
    triggers: list[dict[str, Any]] = Field(
        description=(
            "List of KEDA trigger specifications. Each entry is a dict that matches the "
            "KEDA trigger schema (type, metadata, …). When "
            "``trigger_authentication_name`` is set, an ``authenticationRef`` block is "
            "automatically injected into any trigger that does not already define one."
        )
    )
    trigger_authentication_name: str | None = Field(
        default=None,
        description=(
            "Name of an existing KEDA ``TriggerAuthentication`` resource in the same "
            "namespace. When set, an ``authenticationRef`` block is automatically "
            "injected into every trigger that does not already define one."
        ),
    )


# Pod identity from the downward API. These are the names
# mitol-django-observability already reads in _get_resource() to set the
# k8s.pod.name / k8s.namespace.name / k8s.node.name resource attributes, and the
# same three witan's observability module uses.
POD_IDENTITY_FIELD_REFS: tuple[tuple[str, str], ...] = (
    ("KUBERNETES_POD_NAME", "metadata.name"),
    ("KUBERNETES_NAMESPACE", "metadata.namespace"),
    ("KUBERNETES_NODE_NAME", "spec.nodeName"),
)


def build_application_env_vars(
    application_config: dict[str, Any],
) -> list[kubernetes.core.v1.EnvVarArgs]:
    """Assemble the non-sensitive container env for an application deployment.

    Ordering carries meaning and is the reason this is a separate function
    rather than inline: the kubelet resolves a ``$(VAR)`` reference only against
    entries defined EARLIER in the same container's env list, and
    OTEL_RESOURCE_ATTRIBUTES refers to ``$(KUBERNETES_POD_NAME)`` for
    service.instance.id. Emit the downward-API entries after the application
    config and that reference silently ships as the literal seven characters --
    which is exactly the bug this replaced.
    """
    env_vars = [
        kubernetes.core.v1.EnvVarArgs(
            name=env_var_name,
            value_from=kubernetes.core.v1.EnvVarSourceArgs(
                field_ref=kubernetes.core.v1.ObjectFieldSelectorArgs(
                    field_path=field_path,
                ),
            ),
        )
        for env_var_name, field_path in POD_IDENTITY_FIELD_REFS
    ]
    env_vars.extend(
        kubernetes.core.v1.EnvVarArgs(name=k, value=v)
        for k, v in application_config.items()
    )
    env_vars.append(
        kubernetes.core.v1.EnvVarArgs(name="PORT", value=str(DEFAULT_WSGI_PORT))
    )
    return env_vars


def otel_service_name_label(application_config: dict[str, Any]) -> dict[str, str]:
    """Label a webapp Deployment with the OTel service.name its spans carry.

    TempoServiceNeverSeen (grafana_alerting/metric_rules/otel_trace_pipeline.py)
    joins this label, exported by kube-state-metrics, against Tempo's span
    metrics. Same precedence as mitol-django-observability's telemetry.py: the
    SDK's OTEL_SERVICE_NAME wins over the Django OPENTELEMETRY_SERVICE_NAME
    setting. Neither being set as a plain string (unset, or still an Output)
    yields no label, which leaves the Deployment out of the check.

    :param application_config: The webapp container's non-sensitive env.
    :returns: The ``ol.mit.edu/otel-service-name`` label, or an empty dict.
    :rtype: dict[str, str]
    """
    service_name = application_config.get(
        "OTEL_SERVICE_NAME"
    ) or application_config.get("OPENTELEMETRY_SERVICE_NAME")
    if isinstance(service_name, str):
        return {"ol.mit.edu/otel-service-name": service_name}
    return {}


class OLApplicationK8sConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    project_root: Path
    application_config: dict[str, Any]
    application_name: str
    application_namespace: str
    application_lb_service_name: str
    application_lb_service_port_name: str
    application_lb_service_app_protocol: KubernetesServiceAppProtocol | None = (
        None  # Optional hint for gateway controllers (e.g., WSS for WebSocket over TLS)
    )
    application_min_replicas: NonNegativeInt = 2
    application_max_replicas: NonNegativeInt = 10
    application_deployment_use_anti_affinity: bool = True
    k8s_global_labels: dict[str, str]
    webapp_alert_tier: AlertTier = Field(
        default=AlertTier.page,
        description=(
            "ol.mit.edu/alert_tier for the webapp pods: how far an alert about "
            "them may escalate."
        ),
    )
    celery_alert_tier: AlertTier = Field(
        default=AlertTier.notify,
        description=(
            "ol.mit.edu/alert_tier for the celery worker and beat pods. A stuck "
            "or restarting worker delays tasks and does not take the site down, "
            "so the default does not page."
        ),
    )
    env_from_secret_names: list[str]
    optional_env_from_secret_names: list[str] = Field(
        default_factory=list,
        description=(
            "Secrets mounted with envFrom like env_from_secret_names, but marked "
            "optional, so pods start before the secret exists (e.g. one written "
            "by another stack that may not have applied yet) and read it the "
            "next time they start."
        ),
    )
    application_security_group_id: Output[str] | None = Field(
        default=None,
        description=(
            "AWS security group attached to the application pods through a "
            "SecurityGroupPolicy. Set together with application_security_group_name. "
            "Leave both unset on a cluster without the AWS VPC CNI (e.g. k3d), where "
            "the SecurityGroupPolicy CRD does not exist: the policy and the "
            "ol.mit.edu/pod-security-group pod label are then omitted."
        ),
    )
    application_security_group_name: Output[str] | None = None
    application_service_account_name: str | Output[str] | None = None
    application_image_repository: str
    application_image_repository_suffix: str | None = None
    application_docker_tag: str | None = None
    application_image_digest: str | None = None
    application_version: str | None = Field(
        default=None,
        description=(
            "The release version the image was built for, e.g. 2026.10.28.1. "
            f"Set as the {RELEASE_VERSION_LABEL} label on every pod built from "
            "the application image, never on a selector."
        ),
    )
    application_cmd_array: list[str] | None = None
    application_arg_array: list[str] | None = None
    command_prefix: list[str] = Field(
        default_factory=list,
        description=(
            "Argv prepended to the resolved application command -- the granian "
            "invocation when granian_config is set, or application_cmd_array "
            "otherwise. Empty by default, so existing callers are unaffected. "
            "For wrapping the process with the opentelemetry-instrument "
            "auto-instrumentation agent: command_prefix=['opentelemetry-instrument']. "
            "The image must actually have that console script installed "
            "(e.g. via the opentelemetry-distro package) or the container "
            "will crash-loop on a missing executable."
        ),
    )
    # Sets the ol.mit.edu/slack-channel label, which the kubewatch webhook
    # handler reads to route that workload's notifications to a specific
    # channel instead of the default one.
    slack_channel: str | None = None
    # Not read by the component. Optional so a stack that does not source its
    # secrets from Vault has nothing to invent here.
    vault_k8s_resource_auth_name: str | None = None
    registry: Literal["dockerhub", "ecr", "direct"] = Field(
        default="ecr",
        description=(
            "Where images are pulled from. 'ecr' prefixes the application image with "
            "the ECR registry, 'dockerhub' with the ECR pull-through cache of "
            "DockerHub. Both also pull the nginx sidecar through that cache. "
            "'direct' uses application_image_repository exactly as given and pulls "
            "nginx from DockerHub, for clusters with no access to ECR."
        ),
    )
    image_pull_policy: str = "IfNotPresent"
    # CPU-only by default. Memory is handled vertically by the webapp VPA (see
    # manage_webapp_memory_vpa below), NOT horizontally here.
    #
    # HPA `type: Resource` metrics are a *mean across all pods*. A single pod
    # ramping toward its own limit is OOMKilled while the fleet average stays
    # under target, so a memory HPA never reacts to the failure it is nominally
    # there to prevent. Observed on mitxonline production 2026-07: pods OOMKilled
    # at ~85% of their limit while replicas sat pinned at minReplicas for a week.
    # Adding more replicas also does not shrink the working set of the pod that is
    # actually about to die. Memory is a vertical problem; use the VPA.
    hpa_scaling_metrics: list[kubernetes.autoscaling.v2.MetricSpecArgs] = [
        kubernetes.autoscaling.v2.MetricSpecArgs(
            type="Resource",
            resource=kubernetes.autoscaling.v2.ResourceMetricSourceArgs(
                name="cpu",
                target=kubernetes.autoscaling.v2.MetricTargetArgs(
                    type="Utilization",
                    average_utilization=60,  # Target CPU utilization (60%)
                ),
            ),
        ),
    ]
    manage_webapp_autoscaler: bool = Field(
        default=True,
        description=(
            "Create the webapp's horizontal autoscaler: a KEDA ScaledObject when "
            "webapp_keda_config is set, a HorizontalPodAutoscaler otherwise. Set "
            "False on a cluster without metrics-server or KEDA; the webapp "
            "Deployment then runs a fixed application_min_replicas."
        ),
    )
    manage_celery_autoscalers: bool = Field(
        default=True,
        description=(
            "Create a KEDA ScaledObject per celery worker. Set False on a cluster "
            "without KEDA; each worker Deployment then runs a fixed min_replicas "
            "from its worker config, so a worker with min_replicas=0 does not run."
        ),
    )
    manage_pod_monitor: bool = Field(
        default=True,
        description=(
            "Create the PodMonitor for the granian metrics port when "
            "granian_config.enable_metrics is set. Set False on a cluster without "
            "the Prometheus operator CRDs. The metrics port itself stays on the "
            "container. With webapp_ingress_config set, the NetworkPolicy admits "
            "it from the metrics scraper's namespace only while this is True, "
            "and from no pod otherwise."
        ),
    )
    manage_webapp_memory_vpa: bool = Field(
        default=True,
        description=(
            "Create a VerticalPodAutoscaler that manages memory requests/limits for "
            "the webapp container. Memory-only, so it cannot distort the CPU "
            "utilization signal the HPA (or a KEDA cpu trigger) divides by. Set False "
            "only when the caller builds its own webapp VPA, otherwise two VPAs would "
            "target the same Deployment."
        ),
    )
    webapp_vpa_min_allowed_memory: str | None = Field(
        default=None,
        description=(
            "Floor for the webapp memory VPA. Defaults to resource_requests['memory'] "
            "(falling back to resource_limits['memory']), which preserves the pod's "
            "current scheduling footprint as the floor. Deliberately NOT the memory "
            "*limit*: for a burstable pod whose request is below its limit, a "
            "limit-derived floor would silently inflate the cluster-wide reservation "
            "the moment the VPA is introduced."
        ),
    )
    webapp_vpa_max_allowed_memory: str | None = Field(
        default=None,
        description=(
            "Ceiling for the webapp memory VPA. Defaults to 2x "
            "resource_limits['memory']. When granian_config is set with "
            "limit_workers_max_rss, --workers-max-rss is resolved at synth time from "
            "resource_limits and deliberately does NOT track this ceiling: the RSS cap "
            "has to fire before the kernel OOM killer does, and the OOM killer enforces "
            "the pod's CURRENT declared limit, not the ceiling the VPA is allowed to "
            "grow to. Pinning GranianConfig.workers_max_rss to this ceiling is an "
            "anti-pattern -- it disables the RSS safety net until the VPA has already "
            "grown the pod near its ceiling. "
            "WHAT AN ACTIVE VPA ADMISSION CONTROLLER DOES AND DOES NOT CHANGE, because "
            "it is easy to talk yourself into a carve-out here that does not exist. It "
            "does mean the manifest value is not what most pods run with: requests and "
            "limits are mutated at admission, so resource_limits is a synth-time input, "
            "not an observed runtime limit. It does NOT mean pods are admitted AT the "
            "ceiling. maxAllowed bounds the recommendation; it does not pin it. A pod "
            "admitted while the recommendation is low starts low, so the admitted limit "
            "varies across pods and over time, and it is lowest for the newest pods -- "
            "precisely when a scale-up is adding them. "
            "Measured on mitxonline in production: over 14d the admitted limit ranged "
            "2838-3072MiB, which looks like it is pinned at the 3Gi ceiling; over 30d it "
            "ranged 1200-3072MiB, spending ~13 days' worth of samples below 2816MiB and "
            "sitting at exactly the 1200Mi VPA floor for ~30 hours. The 14d view is a "
            "non-representative slice. "
            "So the rule stands as written: size the cap below the LOWEST limit a pod can "
            "be admitted with, which is minAllowed (defaulted from resource_requests), "
            "not maxAllowed. A ceiling-derived cap is above the real cgroup limit for "
            "every freshly-admitted pod, which is exactly the disabled-safety-net case. "
            "Sizing it for the floor instead is usually not viable either -- mitxonline's "
            "p95 working set is ~2645MiB against a 1080MiB floor-derived cap -- so an app "
            "in this position has a genuine gap until the cap tracks the cgroup at "
            "runtime, tracked in "
            "tk-evaluate-runtime-cgroup-derived-workers-max-rss--1cd258. "
            "Raising minAllowed toward the ceiling is the other way to close it, at the "
            "cost of a guaranteed reservation per pod."
        ),
    )
    import_nginx_config: bool = Field(default=True)
    import_nginx_config_path: str = "files/web.conf"
    import_uwsgi_config: bool = Field(default=False)
    application_port: int | None = (
        None  # Override container/service port (default: 8073 with nginx, else 8040)
    )
    resource_requests: dict[str, str] = Field(default={"cpu": "250m", "memory": "1Gi"})
    resource_limits: dict[str, str] = Field(default={"memory": "1Gi"})
    deployment_timeout_minutes: PositiveInt = Field(
        default=15,
        description=(
            "Minutes Pulumi will wait for the webapp Deployment and its Service to "
            "become ready before marking the update as failed. Does not affect celery "
            "worker or beat Deployments. Increase for applications with known slow "
            "rollouts. Pulumi's built-in default is 10 minutes."
        ),
    )
    init_migrations: bool = Field(default=True)
    init_collectstatic: bool = Field(default=True)
    celery_worker_configs: list[OLApplicationK8sCeleryWorkerConfig] = []
    celery_redis_config: OLApplicationK8sCeleryRedisConfig | None = Field(
        default=None,
        description=(
            "The celery broker's Redis. Read only by the workers' KEDA "
            "ScaledObjects, so required when manage_celery_autoscalers is True and "
            "celery_worker_configs is not empty."
        ),
    )
    celery_beat_config: OLApplicationK8sCeleryBeatConfig | None = None

    @model_validator(mode="after")
    def validate_beat_config(self) -> "OLApplicationK8sConfig":
        beat_workers = [w for w in self.celery_worker_configs if w.run_beat]
        if self.celery_beat_config is not None and beat_workers:
            names = ", ".join(w.worker_name or "" for w in beat_workers)
            msg = (
                f"celery_beat_config is set but worker(s) '{names}' also have "
                "run_beat=True. Use celery_beat_config exclusively."
            )
            raise ValueError(msg)
        if len(beat_workers) > 1:
            names = ", ".join(w.worker_name or "" for w in beat_workers)
            msg = (
                f"Only one worker may have run_beat=True, but found: '{names}'. "
                "Multiple beat schedulers will corrupt the RedBeat schedule in Redis."
            )
            raise ValueError(msg)
        return self

    scheduled_jobs: list[OLApplicationK8sScheduledJobConfig] = Field(
        default_factory=list,
        description="CronJobs to run in the application image on a wall-clock schedule.",
    )
    dev_shell_config: OLApplicationK8sDevShellConfig | None = Field(
        default=None,
        description=(
            "Create a long-lived, unrouted developer shell Deployment in the "
            "application image. None (the default) creates nothing."
        ),
    )
    webapp_ingress_config: OLApplicationK8sWebappIngressConfig | None = Field(
        default=None,
        description=(
            "Create a NetworkPolicy that admits traffic to the webapp pods only "
            "from the gateway and the metrics scraper. None (the default) leaves "
            "ingress open."
        ),
    )

    @model_validator(mode="after")
    def check_scheduled_job_names_unique(self):
        """Reject duplicate scheduled job names, which would collide on CronJob name."""
        names = [job.name for job in self.scheduled_jobs]
        if len(names) != len(set(names)):
            duplicates = sorted({n for n in names if names.count(n) > 1})
            msg = (
                f"scheduled_jobs names must be unique, but found duplicates: "
                f"{', '.join(duplicates)}. Each job's name is part of its CronJob "
                "name and pod labels."
            )
            raise ValueError(msg)
        return self

    pre_deploy_commands: list[tuple[str, list[str]]] | None = Field(
        default=None,
        description="A tuple of <job_name>, <job_command_array> for executing prior to the deployment updating",
    )
    pre_deploy_resource_requests: dict[str, str] | None = Field(
        default=None,
        description=(
            "Resource requests for the pre-deploy Job's containers, defaulting to "
            "resource_requests when unset ({} means none). Set it when a migration "
            "needs more memory than a serving pod, so sizing the webapp down cannot "
            "OOMKill the Job that gates the rollout."
        ),
    )
    pre_deploy_resource_limits: dict[str, str] | None = Field(
        default=None,
        description=(
            "Resource limits for the pre-deploy Job's containers, defaulting to "
            "resource_limits when unset ({} means none)."
        ),
    )
    post_deploy_commands: list[tuple[str, list[str]]] | None = Field(
        default=None,
        description="A tuple of <job_name>, <job_command_array> for executing upon completion of the deployment updating",
    )
    probe_configs: dict[str, kubernetes.core.v1.ProbeArgs] | None = Field(
        default=None,
        description=(
            "Probes for the application container. When omitted the component "
            "generates django-health-check probes against the resolved application "
            "port, so dropping the nginx sidecar moves them from the sidecar to "
            "Granian without the caller restating them. Callers that supply this "
            "own the port they name."
        ),
    )
    app_pdb_maximum_unavailable: NonNegativeInt | str = 1
    webapp_prestop_sleep_seconds: NonNegativeInt = Field(
        default=10,
        description=(
            "Seconds the webapp pod's containers sleep in a preStop hook before "
            "receiving SIGTERM. Applies to the app container, the nginx sidecar when "
            "present, and every extra_sidecar_containers entry that does not set its "
            "own lifecycle (one that does keeps it unchanged), so a sidecar that "
            "consumes the app's output keeps running while the pod still serves. "
            "Celery worker and beat pods are not affected. Endpoint "
            "removal reaches kube-proxy and APISIX concurrently with SIGTERM, so "
            "without the sleep the server stops accepting while traffic is still "
            "routed to the pod and those requests get connection refused. The pod's "
            "terminationGracePeriodSeconds is raised by the same amount so the "
            "drain budget after SIGTERM stays at the 30s default. 0 disables the hook."
        ),
    )
    extra_container_ports: list[kubernetes.core.v1.ContainerPortArgs] = Field(
        default_factory=list,
        description="Additional named ports to expose on the application container (e.g. a metrics port).",
    )
    granian_config: GranianConfig | None = Field(
        default=None,
        description=(
            "When set, the component generates granian cmd/args, selects the granian "
            "nginx config, and (if enable_metrics=True) exposes a metrics port and "
            "creates a PodMonitor. application_cmd_array/application_arg_array serve "
            "as the fallback command when granian_config is None."
        ),
    )
    webapp_keda_config: OLApplicationK8sKedaWebappScalingConfig | None = Field(
        default=None,
        description=(
            "When set, the component creates a KEDA ScaledObject for the webapp "
            "deployment instead of a native HorizontalPodAutoscaler. The caller is "
            "responsible for creating any TriggerAuthentication resource referenced "
            "by webapp_keda_config.trigger_authentication_name."
        ),
    )
    extra_sidecar_containers: list[kubernetes.core.v1.ContainerArgs] = Field(
        default_factory=list,
        description=(
            "Additional sidecar containers appended to the webapp pod's container list "
            "after the main application container (and after nginx, if enabled). "
            "Also applied to celery worker and beat pods."
        ),
    )
    extra_init_containers: list[kubernetes.core.v1.ContainerArgs] = Field(
        default_factory=list,
        description=(
            "Additional init containers prepended before the component-managed init "
            "containers (migrations, collectstatic) in the webapp pod. "
            "Also applied to celery worker and beat pods."
        ),
    )
    pod_security_context: kubernetes.core.v1.PodSecurityContextArgs | None = Field(
        default=None,
        description=(
            "Pod-level security context applied to all pod specs (webapp, celery "
            "workers, celery beat, and pre/post-deploy jobs). When None, no "
            "securityContext is set on pods."
        ),
    )
    container_security_context: kubernetes.core.v1.SecurityContextArgs | None = Field(
        default=None,
        description=(
            "Container-level security context applied to every container this "
            "component builds from the application image: the webapp container, the "
            "migrate/collectstatic init containers, the celery worker and beat "
            "containers, and the pre/post-deploy job containers. NOT applied to the "
            "nginx sidecar (an upstream image that needs a writable /var/cache/nginx "
            "and /var/run, so read_only_root_filesystem there would crash-loop it), "
            "nor to extra_init_containers/extra_sidecar_containers, which the caller "
            "constructs in full and can set this on directly. When None, no "
            "securityContext is set on containers."
        ),
    )
    extra_volumes: list[kubernetes.core.v1.VolumeArgs] = Field(
        default_factory=list,
        description=(
            "Additional volumes added to all pod specs: webapp deployment, celery "
            "worker deployments, celery beat deployment, and pre/post-deploy jobs."
        ),
    )
    extra_volume_mounts: list[kubernetes.core.v1.VolumeMountArgs] = Field(
        default_factory=list,
        description=(
            "Additional volume mounts added to the main application container, all "
            "init containers (both component-managed and extra_init_containers), "
            "pre/post-deploy job containers, and celery worker/beat containers."
        ),
    )
    extra_init_volume_mounts: list[kubernetes.core.v1.VolumeMountArgs] = Field(
        default_factory=list,
        description=(
            "Additional volume mounts added only to init containers "
            "(both component-managed and extra_init_containers). "
            "Not added to main application or celery containers."
        ),
    )
    config_hash_inputs: dict[str, str | Output[str]] = Field(
        default_factory=dict,
        description=(
            "Named strings/Outputs folded into a config-hash annotation applied to "
            "the webapp, celery worker, and celery beat pod templates. Kubernetes "
            "only rolls pods when their pod template changes, so ConfigMaps/Secrets "
            "referenced by name elsewhere (e.g. via env_from_secret_names, or a "
            "volume in extra_volumes) don't trigger a restart when their contents "
            "change out-of-band. Pass a value here (e.g. a Secret's resourceVersion, "
            "or a hash of externally-managed config) for anything whose changes "
            "should trigger a rolling restart. The content of the nginx/uwsgi "
            "ConfigMaps this component manages is folded in automatically."
        ),
    )
    webapp_deployment_aliases: list[Any] = Field(
        default_factory=list,
        description=(
            "Pulumi Aliases applied to the webapp Deployment. Use when migrating from "
            "hand-rolled resources to this component to prevent delete-and-recreate of "
            "the existing Deployment. Typically: [Alias(name=<old-pulumi-name>, parent=pulumi.ROOT_STACK_RESOURCE)]."
        ),
    )
    webapp_service_aliases: list[Any] = Field(
        default_factory=list,
        description=(
            "Pulumi Aliases applied to the webapp Service. Use when migrating from "
            "hand-rolled resources to this component. "
            "Typically: [Alias(name=<old-pulumi-name>, parent=pulumi.ROOT_STACK_RESOURCE)]."
        ),
    )
    webapp_keda_aliases: list[Any] = Field(
        default_factory=list,
        description=(
            "Pulumi Aliases applied to the KEDA ScaledObject for the webapp. Use when "
            "migrating from hand-rolled resources to this component. "
            "Typically: [Alias(name=<old-pulumi-name>, parent=pulumi.ROOT_STACK_RESOURCE)]."
        ),
    )

    # See https://www.pulumi.com/docs/reference/pkg/python/pulumi/#pulumi.Output.from_input
    # for docs. This unwraps the value so Pydantic can store it in the config class.
    @field_validator("application_security_group_id")
    @classmethod
    def validate_sec_group_id(cls, application_security_group_id: Output[str] | None):
        """Ensure that the security group ID is unwrapped from the Pulumi Output."""
        if application_security_group_id is None:
            return None
        return Output.from_input(application_security_group_id)

    @field_validator("application_security_group_name")
    @classmethod
    def validate_sec_group_name(
        cls, application_security_group_name: Output[str] | None
    ):
        """Ensure that the security group name is unwrapped from the Pulumi Output."""
        if application_security_group_name is None:
            return None
        return Output.from_input(application_security_group_name)

    @model_validator(mode="after")
    def validate_security_group_is_complete(self) -> "OLApplicationK8sConfig":
        """Require the security group ID and name together, or neither."""
        if (self.application_security_group_id is None) != (
            self.application_security_group_name is None
        ):
            msg = (
                "application_security_group_id and application_security_group_name "
                "must be set together. The SecurityGroupPolicy needs the ID and "
                "selects pods by a label derived from the name."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_application_version(self) -> "OLApplicationK8sConfig":
        """Reject a version Kubernetes would refuse as a label value."""
        if self.application_version is not None and not _LABEL_VALUE_RE.fullmatch(
            self.application_version
        ):
            msg = (
                f"application_version {self.application_version!r} is not a "
                f"valid value for the {RELEASE_VERSION_LABEL} label: at most 63 "
                "characters of [A-Za-z0-9._-], starting and ending alphanumeric."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_version_is_not_a_selector_label(self) -> "OLApplicationK8sConfig":
        """Keep the release version out of the immutable Deployment selectors."""
        if RELEASE_VERSION_LABEL in self.k8s_global_labels:
            msg = (
                f"k8s_global_labels must not carry {RELEASE_VERSION_LABEL}. Every "
                "Deployment this component creates selects on k8s_global_labels, "
                "and a selector is immutable, so a new version there deletes and "
                "recreates the Deployment. Set application_version, which stays "
                "off the selectors."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_alert_tier_is_not_a_selector_label(self) -> "OLApplicationK8sConfig":
        """Keep the alert tier out of the immutable Deployment selectors."""
        if ALERT_TIER_LABEL in self.k8s_global_labels:
            msg = (
                f"k8s_global_labels must not carry {ALERT_TIER_LABEL}. Every "
                "Deployment this component creates selects on k8s_global_labels, "
                "and a selector is immutable, so adding or changing the tier there "
                "deletes and recreates the Deployment. Set webapp_alert_tier and "
                "celery_alert_tier, which stay off the selectors."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_webapp_autoscaler_has_a_cluster(self) -> "OLApplicationK8sConfig":
        """Reject KEDA webapp scaling on a config that creates no autoscaler."""
        if not self.manage_webapp_autoscaler and self.webapp_keda_config is not None:
            msg = (
                "webapp_keda_config is set but manage_webapp_autoscaler is False, so "
                "the ScaledObject it describes would never be created. Remove "
                "webapp_keda_config or set manage_webapp_autoscaler=True."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_celery_autoscalers_have_redis(self) -> "OLApplicationK8sConfig":
        """Require the broker's Redis when a worker ScaledObject will read it."""
        if (
            self.manage_celery_autoscalers
            and self.celery_worker_configs
            and self.celery_redis_config is None
        ):
            msg = (
                "manage_celery_autoscalers is True, so each celery worker's KEDA "
                "ScaledObject needs the broker's Redis. Set celery_redis_config."
            )
            raise ValueError(msg)
        return self

    @field_validator("application_config")
    @classmethod
    def validate_application_config(cls, application_config: dict[str, Any]):
        """Ensure that all application config values are strings."""
        # Convert all values to strings because that is what k8s expects.
        return {
            key: value if isinstance(value, Output) else str(value)
            for key, value in application_config.items()
        }

    @model_validator(mode="after")
    def validate_image_tag_or_digest(self):
        """Ensure that exactly one of application_docker_tag or application_image_digest is provided."""
        if self.application_docker_tag and self.application_image_digest:
            msg = "Cannot specify both application_docker_tag and application_image_digest"
            raise ValueError(msg)
        if not self.application_docker_tag and not self.application_image_digest:
            msg = (
                "Must specify either application_docker_tag or application_image_digest"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_granian_port_nginx_coupling(self) -> "OLApplicationK8sConfig":
        """Catch mismatched granian port / nginx config at evaluation time.

        When import_nginx_config=True the nginx sidecar proxies to a fixed upstream
        port baked into the config file. Overriding granian_config.port without also
        supplying a custom nginx_config_filename whose content matches the new port
        would silently misdirect all traffic at runtime.
        """
        gc = self.granian_config
        if (
            gc is not None
            and self.import_nginx_config
            and gc.port != DEFAULT_WSGI_PORT
            and gc.nginx_config_filename == "web.conf_granian"
        ):
            msg = (
                f"granian_config.port={gc.port} differs from DEFAULT_WSGI_PORT "
                f"({DEFAULT_WSGI_PORT}) but nginx_config_filename is still the "
                "default 'web.conf_granian'. The nginx config proxies to "
                f"127.0.0.1:{DEFAULT_WSGI_PORT}, so traffic will be misdirected. "
                "Either keep the default port or supply a custom nginx_config_filename "
                "whose upstream address matches the overridden port."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_worker_startup_rss_has_memory_limit(
        self,
    ) -> "OLApplicationK8sConfig":
        """Reject worker_startup_rss when there is no memory limit to derive a cap from."""
        gc = self.granian_config
        if (
            gc is not None
            and gc.worker_startup_rss is not None
            and "memory" not in self.resource_limits
        ):
            msg = (
                "granian_config.worker_startup_rss is set but resource_limits has no "
                "'memory' entry, so --workers-max-rss is never derived and the "
                "headroom is ignored. Set a memory limit or remove worker_startup_rss."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_memory_scaling_not_split(self) -> "OLApplicationK8sConfig":
        """Reject configs where memory is scaled both horizontally and vertically.

        A memory HPA metric and a memory VPA on the same Deployment actively fight:
        the VPA raises memory requests, which lowers the utilization percentage the
        HPA computes (usage / request), which makes the HPA scale *down*, which
        concentrates load onto fewer pods and drives usage back up. The two settle
        into oscillation rather than a stable size.

        Memory belongs to exactly one controller. The component default is the VPA;
        a caller that genuinely wants a memory HPA must opt out of the VPA by
        setting manage_webapp_memory_vpa=False.
        """
        if not self.manage_webapp_memory_vpa:
            return self
        for metric in self.hpa_scaling_metrics:
            resource = getattr(metric, "resource", None)
            if getattr(metric, "type", None) == "Resource" and (
                getattr(resource, "name", None) == "memory"
            ):
                msg = (
                    "hpa_scaling_metrics contains a memory Resource metric while "
                    "manage_webapp_memory_vpa is True. Memory would be controlled by "
                    "both the HPA and the VPA, which oscillate against each other. "
                    "Remove the memory metric from hpa_scaling_metrics (preferred -- "
                    "HPA memory metrics are a fleet average and cannot prevent a "
                    "single pod from being OOMKilled), or set "
                    "manage_webapp_memory_vpa=False to keep horizontal-only memory "
                    "scaling."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_no_duplicate_metrics_port(self) -> "OLApplicationK8sConfig":
        """Raise an error if any caller-supplied port configuration clashes with the
        auto-generated granian metrics port.

        When granian_config.enable_metrics=True the component automatically adds
        ContainerPortArgs(name='metrics', container_port=metrics_port) to the main
        application container. Three independent paths can produce a duplicate:

        1. extra_container_ports has an entry with name='metrics' or
           container_port==metrics_port — both entries land on the same container.
        2. extra_sidecar_containers has a container that declares a port with
           name='metrics' or container_port==metrics_port — the same port number
           (or name) then appears on two containers in the same pod.
        3. application_port==metrics_port — the unnamed application port and the
           named metrics port share the same number on the main container.

        In all three cases Kubernetes emits a duplicate-containerPort warning (or
        rejects the pod spec for name conflicts).
        """
        gc = self.granian_config
        if gc is None or not gc.enable_metrics:
            return self

        mport = gc.metrics_port

        # --- Gap 1: extra_container_ports (same container as metrics port) ---
        for port_arg in self.extra_container_ports:
            if getattr(port_arg, "name", None) == "metrics":
                msg = (
                    "extra_container_ports already contains a port named 'metrics'. "
                    "Remove it from extra_container_ports — the metrics port is "
                    "added automatically when granian_config.enable_metrics=True."
                )
                raise ValueError(msg)
            if getattr(port_arg, "container_port", None) == mport:
                msg = (
                    f"extra_container_ports contains a port with container_port={mport}, "
                    f"which conflicts with the auto-generated granian metrics port "
                    f"(granian_config.metrics_port={mport}). "
                    "Use a different port number or set granian_config.enable_metrics=False."
                )
                raise ValueError(msg)

        # --- Gap 2: extra_sidecar_containers (different container, same pod) ---
        for sidecar in self.extra_sidecar_containers:
            for port_arg in getattr(sidecar, "ports", None) or []:
                if getattr(port_arg, "name", None) == "metrics":
                    msg = (
                        f"Sidecar container '{getattr(sidecar, 'name', '<unknown>')}' "
                        "declares a port named 'metrics', which duplicates the "
                        "auto-generated granian metrics port name in the same pod. "
                        "Rename the sidecar port or set granian_config.enable_metrics=False."
                    )
                    raise ValueError(msg)
                if getattr(port_arg, "container_port", None) == mport:
                    msg = (
                        f"Sidecar container '{getattr(sidecar, 'name', '<unknown>')}' "
                        f"declares container_port={mport}, which duplicates the "
                        f"auto-generated granian metrics port (granian_config.metrics_port={mport}) "
                        "across containers in the same pod. "
                        "Use a different port number or set granian_config.enable_metrics=False."
                    )
                    raise ValueError(msg)

        # --- Gap 3: application_port==metrics_port (same container) ---
        if self.application_port is not None and self.application_port == mport:
            msg = (
                f"application_port={self.application_port} is the same as "
                f"granian_config.metrics_port={mport}. "
                "The component would declare two containerPorts with the same number "
                "on the main application container. "
                "Change application_port or granian_config.metrics_port so they differ."
            )
            raise ValueError(msg)

        return self


stack_info = parse_stack()


def _celery_redis_trigger(
    host: str, redis_config: OLApplicationK8sCeleryRedisConfig, auth_name: str
) -> dict[str, Any]:
    """KEDA redis trigger shared by an app's workers, less the per-worker list."""
    return {
        "type": "redis",
        "metadata": {
            "address": f"{host}:{redis_config.port}",
            "username": "default",
            "databaseIndex": redis_config.database_index,
            "enableTLS": "true",
        },
        "authenticationRef": {"name": auth_name},
    }


def _celery_worker_scaled_object_spec(
    trigger: dict[str, Any],
    worker: OLApplicationK8sCeleryWorkerConfig,
    deployment_name: str,
) -> dict[str, Any]:
    """ScaledObject spec scaling one worker Deployment on its queue's length."""
    return {
        "scaleTargetRef": {"kind": "Deployment", "name": deployment_name},
        "pollingInterval": 3,
        "cooldownPeriod": 10,
        "maxReplicaCount": worker.max_replicas,
        "minReplicaCount": worker.min_replicas,
        "advanced": {
            "horizontalPodAutoscalerConfig": {
                "behavior": {
                    "scaleUp": {
                        "stabilizationWindowSeconds": 300,
                    },
                }
            }
        },
        "triggers": [
            trigger
            | {
                "metadata": trigger["metadata"]
                | {
                    "listName": worker.worker_name,
                    "listLength": str(worker.autoscale_queue_depth),
                }
            },
        ],
    }


class OLApplicationK8s(ComponentResource):
    """
    Main K8s component resource class
    """

    def __init__(  # noqa: C901, PLR0912, PLR0915
        self,
        ol_app_k8s_config: OLApplicationK8sConfig,
        opts: ResourceOptions | None = None,
    ):
        """
        It's .. the constructor. Shaddap Ruff :)
        """
        # Use application_name as the Pulumi resource name so two components in the
        # same namespace (e.g. LMS + CMS) get distinct URNs.  Alias the old
        # application_namespace name so existing stacks don't see replacement.
        _component_aliases: list[Any] = (
            [Alias(name=ol_app_k8s_config.application_namespace)]
            if ol_app_k8s_config.application_namespace
            != ol_app_k8s_config.application_name
            else []
        )
        super().__init__(
            "ol:infrastructure:components:services:OLApplicationK8s",
            ol_app_k8s_config.application_name,
            None,
            opts=ResourceOptions.merge(
                opts, ResourceOptions(aliases=_component_aliases)
            ),
        )
        resource_options = ResourceOptions(parent=self)
        _deployment_timeout = CustomTimeouts(
            create=f"{ol_app_k8s_config.deployment_timeout_minutes}m",
            update=f"{ol_app_k8s_config.deployment_timeout_minutes}m",
        )
        deployment_options = ResourceOptions(
            parent=self,
            aliases=ol_app_k8s_config.webapp_deployment_aliases or None,
            custom_timeouts=_deployment_timeout,
        )

        extra_deployment_args: dict[str, int] = {}
        # KEDA ScaledObject manages replicas when webapp_keda_config is set.
        # When using native HPA with metrics, replicas are also omitted.
        # Only set a fixed replica count when neither HPA nor KEDA is active.
        if ol_app_k8s_config.manage_webapp_autoscaler and (
            ol_app_k8s_config.webapp_keda_config is not None
            or ol_app_k8s_config.hpa_scaling_metrics
        ):
            extra_deployment_args = {}
        else:
            extra_deployment_args = {
                "replicas": ol_app_k8s_config.application_min_replicas,
            }

        self.application_lb_service_name: str = (
            ol_app_k8s_config.application_lb_service_name
        )
        self.application_lb_service_port_name: str = (
            ol_app_k8s_config.application_lb_service_port_name
        )

        # Determine the application port to use
        # If not specified, use DEFAULT_NGINX_PORT (8071) if nginx is enabled, else DEFAULT_WSGI_PORT (8073)
        if ol_app_k8s_config.application_port is not None:
            application_port = ol_app_k8s_config.application_port
        elif ol_app_k8s_config.import_nginx_config:
            application_port = DEFAULT_NGINX_PORT
        else:
            application_port = DEFAULT_WSGI_PORT
        # Published so APISix route configs can name the numeric Service port
        # instead of the port name. OLApisixHTTPRoute has to hand Gateway API a
        # number and resolves the name "http" to DEFAULT_NGINX_PORT, which is
        # wrong the moment an app drops its sidecar.
        self.application_lb_service_port: int = application_port

        # Determine the full name of the container image
        if ol_app_k8s_config.application_image_digest:
            # Use digest format: repository@sha256:digest
            if ol_app_k8s_config.application_image_repository_suffix:
                app_image = f"{ol_app_k8s_config.application_image_repository}{ol_app_k8s_config.application_image_repository_suffix}@{ol_app_k8s_config.application_image_digest}"
            else:
                app_image = f"{ol_app_k8s_config.application_image_repository}@{ol_app_k8s_config.application_image_digest}"
        elif ol_app_k8s_config.application_image_repository_suffix:
            # Use tag format: repository:tag with suffix
            app_image = f"{ol_app_k8s_config.application_image_repository}{ol_app_k8s_config.application_image_repository_suffix}:{ol_app_k8s_config.application_docker_tag}"
        else:
            # Use tag format: repository:tag
            app_image = f"{ol_app_k8s_config.application_image_repository}:{ol_app_k8s_config.application_docker_tag}"
        nginx_image = f"nginx:{NGINX_VERSION}"
        if ol_app_k8s_config.registry == "dockerhub":
            app_image = cached_image_uri(app_image)
            nginx_image = cached_image_uri(nginx_image)
        elif ol_app_k8s_config.registry == "ecr":
            app_image = ecr_image_uri(app_image)
            nginx_image = cached_image_uri(nginx_image)

        # Selected by the SecurityGroupPolicy at the end of this constructor, so
        # it is on every pod the component creates or on none of them.
        # Pod labels only, like the alert tier: on a selector, every release
        # would delete and recreate the Deployment.
        version_label = (
            {RELEASE_VERSION_LABEL: ol_app_k8s_config.application_version}
            if ol_app_k8s_config.application_version
            else {}
        )
        security_group_labels: dict[str, Output[str]] = {}
        if ol_app_k8s_config.application_security_group_name is not None:
            security_group_labels["ol.mit.edu/pod-security-group"] = (
                ol_app_k8s_config.application_security_group_name.apply(
                    truncate_k8s_metanames
                )
            )

        volumes = [
            kubernetes.core.v1.VolumeArgs(
                name="staticfiles",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            *ol_app_k8s_config.extra_volumes,
        ]
        nginx_volume_mounts = [
            kubernetes.core.v1.VolumeMountArgs(
                name="staticfiles",
                mount_path="/src/staticfiles",
            )
        ]
        webapp_volume_mounts = nginx_volume_mounts.copy()
        # Apply extra volume mounts to the main application container
        webapp_volume_mounts.extend(ol_app_k8s_config.extra_volume_mounts)

        prestop_sleep_seconds = ol_app_k8s_config.webapp_prestop_sleep_seconds
        # The native sleep action needs no binary in the image (Kubernetes >= 1.34).
        webapp_lifecycle = (
            kubernetes.core.v1.LifecycleArgs(
                pre_stop=kubernetes.core.v1.LifecycleHandlerArgs(
                    sleep=kubernetes.core.v1.SleepActionArgs(
                        seconds=prestop_sleep_seconds
                    )
                )
            )
            if prestop_sleep_seconds
            else None
        )

        app_containers = []

        # Resolve granian vs. fallback application server configuration.
        # When granian_config is set the component builds cmd/args; otherwise
        # application_cmd_array / application_arg_array are used as-is.
        effective_extra_ports = list(ol_app_k8s_config.extra_container_ports)
        if ol_app_k8s_config.granian_config is not None:
            gc = ol_app_k8s_config.granian_config
            if memory_str := ol_app_k8s_config.resource_limits.get("memory"):
                gc = gc.resolve_workers_max_rss(memory_str)
            effective_nginx_config_path = f"files/{gc.nginx_config_filename}"
            effective_cmd_array: list[str] | None = ["granian"]
            effective_arg_array: list[str] | None = gc.build_args()
            if gc.enable_metrics:
                effective_extra_ports.append(
                    kubernetes.core.v1.ContainerPortArgs(
                        name="metrics",
                        container_port=gc.metrics_port,
                    )
                )
        else:
            effective_nginx_config_path = ol_app_k8s_config.import_nginx_config_path
            effective_cmd_array = ol_app_k8s_config.application_cmd_array
            effective_arg_array = ol_app_k8s_config.application_arg_array

        if ol_app_k8s_config.command_prefix and effective_cmd_array is not None:
            effective_cmd_array = [
                *ol_app_k8s_config.command_prefix,
                *effective_cmd_array,
            ]

        # Config/secret content folded into a rolling-restart annotation on the
        # webapp/celery/beat pod templates. Kubernetes only restarts pods when their
        # pod template changes, so this catches config that's referenced by name
        # (and therefore wouldn't otherwise show up in the pod spec diff).
        config_hash_sources: dict[str, str | Output[str]] = dict(
            ol_app_k8s_config.config_hash_inputs
        )

        # Import nginx configuration as a configmap
        if ol_app_k8s_config.import_nginx_config:
            _nginx_conf_text = ol_app_k8s_config.project_root.joinpath(
                effective_nginx_config_path
            ).read_text()
            config_hash_sources["nginx.conf"] = _nginx_conf_text
            application_nginx_configmap = kubernetes.core.v1.ConfigMap(
                f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-nginx-configmap",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name="nginx-config",
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                data={"web.conf": _nginx_conf_text},
                opts=resource_options,
            )
            volumes.append(
                kubernetes.core.v1.VolumeArgs(
                    name="nginx-config",
                    config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                        name=application_nginx_configmap.metadata.name,
                        items=[
                            kubernetes.core.v1.KeyToPathArgs(
                                key="web.conf",
                                path="web.conf",
                            ),
                        ],
                    ),
                )
            )
            nginx_volume_mounts.append(
                kubernetes.core.v1.VolumeMountArgs(
                    name="nginx-config",
                    mount_path="/etc/nginx/conf.d/web.conf",
                    sub_path="web.conf",
                    read_only=True,
                )
            )
            app_containers.append(  # nginx container infront of uwsgi
                kubernetes.core.v1.ContainerArgs(
                    name="nginx",
                    image=nginx_image,
                    ports=[
                        kubernetes.core.v1.ContainerPortArgs(
                            container_port=DEFAULT_NGINX_PORT
                        )
                    ],
                    image_pull_policy="IfNotPresent",
                    resources=kubernetes.core.v1.ResourceRequirementsArgs(
                        requests={"cpu": "50m", "memory": "50Mi"},
                        limits={"cpu": "50m", "memory": "50Mi"},
                    ),
                    volume_mounts=nginx_volume_mounts,
                    lifecycle=webapp_lifecycle,
                ),
            )

        # Import uwsgi configuration as a configmap
        if ol_app_k8s_config.import_uwsgi_config:
            _uwsgi_ini_text = ol_app_k8s_config.project_root.joinpath(
                "files/uwsgi.ini"
            ).read_text()
            config_hash_sources["uwsgi.ini"] = _uwsgi_ini_text
            application_uwsgi_configmap = kubernetes.core.v1.ConfigMap(
                f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-uwsgi-configmap",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name="uwsgi-config",
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                data={"uwsgi.ini": _uwsgi_ini_text},
                opts=resource_options,
            )
            volumes.append(
                kubernetes.core.v1.VolumeArgs(
                    name="uwsgi-config",
                    config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                        name=application_uwsgi_configmap.metadata.name,
                        items=[
                            kubernetes.core.v1.KeyToPathArgs(
                                key="uwsgi.ini",
                                path="uwsgi.ini",
                            ),
                        ],
                    ),
                )
            )
            webapp_volume_mounts.append(
                kubernetes.core.v1.VolumeMountArgs(
                    name="uwsgi-config",
                    mount_path="/tmp/uwsgi.ini",  # noqa: S108
                    sub_path="uwsgi.ini",
                    read_only=True,
                )
            )

        application_deployment_env_vars = build_application_env_vars(
            ol_app_k8s_config.application_config
        )
        # Build a list of sensitive env vars for the deployment config via envFrom
        application_deployment_envfrom = []
        for secret_name in ol_app_k8s_config.env_from_secret_names:
            application_deployment_envfrom.append(  # noqa: PERF401
                kubernetes.core.v1.EnvFromSourceArgs(
                    secret_ref=kubernetes.core.v1.SecretEnvSourceArgs(
                        name=secret_name,
                    ),
                )
            )
        for secret_name in ol_app_k8s_config.optional_env_from_secret_names:
            application_deployment_envfrom.append(  # noqa: PERF401
                kubernetes.core.v1.EnvFromSourceArgs(
                    secret_ref=kubernetes.core.v1.SecretEnvSourceArgs(
                        name=secret_name,
                        optional=True,
                    ),
                )
            )

        image_pull_policy = ol_app_k8s_config.image_pull_policy
        if (
            ol_app_k8s_config.application_docker_tag
            and ol_app_k8s_config.application_docker_tag.lower() == "latest"
        ):
            image_pull_policy = "Always"

        # Spread into every ContainerArgs built from the application image, so an
        # unset context stays absent from the manifest rather than serializing as an
        # empty securityContext block.
        app_container_security_context: dict[str, Any] = {}
        if ol_app_k8s_config.container_security_context is not None:
            app_container_security_context["security_context"] = (
                ol_app_k8s_config.container_security_context
            )

        init_containers = []
        # extra_init_containers run first, before component-managed ones
        for extra_init in ol_app_k8s_config.extra_init_containers:
            # Inject extra_volume_mounts and extra_init_volume_mounts onto each extra init container
            existing_mounts = list(getattr(extra_init, "volume_mounts", None) or [])
            extra_init = kubernetes.core.v1.ContainerArgs(  # noqa: PLW2901
                **{
                    k: v
                    for k, v in vars(extra_init).items()
                    if k != "volume_mounts" and v is not None
                },
                volume_mounts=[
                    *existing_mounts,
                    *ol_app_k8s_config.extra_volume_mounts,
                    *ol_app_k8s_config.extra_init_volume_mounts,
                ],
            )
            init_containers.append(extra_init)

        if ol_app_k8s_config.init_migrations:
            init_containers.append(
                # Run database migrations at startup
                kubernetes.core.v1.ContainerArgs(
                    name="migrate",
                    image=app_image,
                    command=["python3", "manage.py", "migrate", "--noinput"],
                    image_pull_policy=image_pull_policy,
                    env=application_deployment_env_vars,
                    env_from=application_deployment_envfrom,
                    volume_mounts=[
                        *ol_app_k8s_config.extra_volume_mounts,
                        *ol_app_k8s_config.extra_init_volume_mounts,
                    ],
                    **app_container_security_context,
                )
            )

        if ol_app_k8s_config.init_collectstatic:
            init_containers.append(
                kubernetes.core.v1.ContainerArgs(
                    name="collectstatic",
                    image=app_image,
                    command=["python3", "manage.py", "collectstatic", "--noinput"],
                    image_pull_policy=image_pull_policy,
                    env=application_deployment_env_vars,
                    env_from=application_deployment_envfrom,
                    volume_mounts=[
                        kubernetes.core.v1.VolumeMountArgs(
                            name="staticfiles",
                            mount_path="/src/staticfiles",
                        ),
                        *ol_app_k8s_config.extra_volume_mounts,
                        *ol_app_k8s_config.extra_init_volume_mounts,
                    ],
                    **app_container_security_context,
                )
            )

        # Create a deployment resource to manage the application pods
        application_labels = ol_app_k8s_config.k8s_global_labels | {
            "ol.mit.edu/component": "webapp",
            # Legacy label maintained to avoid downtime during transitions for Services
            # that still select pods using `ol.mit.edu/process`.
            "ol.mit.edu/process": "webapp",
            "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
            **security_group_labels,
        }

        # Add Slack channel label if specified
        if ol_app_k8s_config.slack_channel:
            application_labels["ol.mit.edu/slack-channel"] = (
                ol_app_k8s_config.slack_channel
            )

        # Deliberately NOT application_labels: those are the webapp Service's
        # selector, and a Job pod has no readiness probe, so one carrying them is a
        # Service endpoint from the moment its containers start. Nothing in it listens
        # on the app port, so the share of new connections kube-proxy sends it is
        # refused for as long as the Job runs. They are also the webapp Deployment's
        # selector, which is what its HPA/KEDA and PDB count pods by. The
        # pod-security-group label stays so the SecurityGroupPolicy below gives the
        # Job the same RDS/Redis reachability as the webapp.
        deploy_job_pod_labels = ol_app_k8s_config.k8s_global_labels | {
            "ol.mit.edu/component": "deploy-job",
            "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
            **security_group_labels,
            **version_label,
        }
        if ol_app_k8s_config.slack_channel:
            deploy_job_pod_labels["ol.mit.edu/slack-channel"] = (
                ol_app_k8s_config.slack_channel
            )

        # Never on the selector, which is immutable. kube_pod_labels reads the pod
        # template and kube_deployment_labels the Deployment's own metadata, and
        # alert rules join on both.
        webapp_alert_tier_label = {
            ALERT_TIER_LABEL: str(ol_app_k8s_config.webapp_alert_tier)
        }
        application_pod_labels = (
            application_labels | webapp_alert_tier_label | version_label
        )

        # The otel label is on the Deployment's own metadata only: on the selector
        # it would force a replacement, and on the pod template a rollout.
        deployment_labels = application_pod_labels | otel_service_name_label(
            ol_app_k8s_config.application_config
        )

        pod_spec_args: dict[str, Any] = {}
        if prestop_sleep_seconds:
            # The preStop hook runs inside the grace period, so extend it to keep
            # the default 30s for draining in-flight requests after SIGTERM.
            pod_spec_args["termination_grace_period_seconds"] = (
                DEFAULT_TERMINATION_GRACE_PERIOD_SECONDS + prestop_sleep_seconds
            )
        if ol_app_k8s_config.application_deployment_use_anti_affinity:
            pod_spec_args["affinity"] = kubernetes.core.v1.AffinityArgs(
                pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                    preferred_during_scheduling_ignored_during_execution=[
                        kubernetes.core.v1.WeightedPodAffinityTermArgs(
                            weight=100,
                            pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                    match_labels=application_labels,
                                ),
                                topology_key="kubernetes.io/hostname",
                            ),
                        ),
                    ],
                ),
            )
        if ol_app_k8s_config.pod_security_context is not None:
            pod_spec_args["security_context"] = ol_app_k8s_config.pod_security_context

        # Shared pod spec kwargs for worker/beat pods (no anti-affinity)
        worker_pod_spec_args: dict[str, Any] = {}
        if ol_app_k8s_config.pod_security_context is not None:
            worker_pod_spec_args["security_context"] = (
                ol_app_k8s_config.pod_security_context
            )

        # Annotation applied to every pod template so that changes to config/secret
        # content named in config_hash_sources (nginx/uwsgi config managed by this
        # component, plus anything the caller adds via config_hash_inputs) trigger a
        # rolling restart even though the pod spec itself is otherwise unchanged.
        pod_config_hash_annotations: dict[str, Output[str]] = {}
        if config_hash_sources:
            pod_config_hash_annotations["ol.mit.edu/config-hash"] = Output.all(
                **config_hash_sources
            ).apply(
                lambda values: hashlib.sha256(
                    json.dumps(values, sort_keys=True).encode()
                ).hexdigest()
            )

        _application_deployment_name = webapp_deployment_name(
            ol_app_k8s_config.application_name
        )

        # Expose deployment names as public attributes so callers can reference them
        # when configuring OLVaultK8SDynamicSecretConfig restart_targets.
        self.webapp_deployment_name: str = _application_deployment_name
        self.celery_deployment_names: list[str] = []
        self.celery_deployments: list[kubernetes.apps.v1.Deployment] = []
        self.beat_deployment_name: str | None = None
        self.beat_deployment: kubernetes.apps.v1.Deployment | None = None
        self.dev_shell_deployment_name: str | None = None
        self.dev_shell_deployment: kubernetes.apps.v1.Deployment | None = None
        self.pre_deploy_job: kubernetes.batch.v1.Job | None = None
        self.post_deploy_job: kubernetes.batch.v1.Job | None = None
        self.scheduled_job_names: list[str] = []
        self.scheduled_jobs: list[kubernetes.batch.v1.CronJob] = []
        self.webapp_pod_monitor: kubernetes.apiextensions.CustomResource | None = None
        self.webapp_autoscaler: (
            kubernetes.autoscaling.v2.HorizontalPodAutoscaler
            | kubernetes.apiextensions.CustomResource
            | None
        ) = None
        self.celery_scaled_objects: list[kubernetes.apiextensions.CustomResource] = []
        self.security_group_policy: kubernetes.apiextensions.CustomResource | None = (
            None
        )

        worker_deployment_options = resource_options
        # `is None`, not falsy: an explicit {} means none and must not inherit the
        # webapp's resources.
        pre_deploy_requests = (
            ol_app_k8s_config.resource_requests
            if ol_app_k8s_config.pre_deploy_resource_requests is None
            else ol_app_k8s_config.pre_deploy_resource_requests
        )
        pre_deploy_limits = (
            ol_app_k8s_config.resource_limits
            if ol_app_k8s_config.pre_deploy_resource_limits is None
            else ol_app_k8s_config.pre_deploy_resource_limits
        )
        if pre_deploy_commands := ol_app_k8s_config.pre_deploy_commands:
            self.pre_deploy_job = kubernetes.batch.v1.Job(
                f"{ol_app_k8s_config.application_name}-{stack_info.env_suffix}-pre-deploy-job",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=f"{_application_deployment_name}-pre-deploy",
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels
                    | {
                        "ol.mit.edu/job": "pre-deploy",
                        "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                        **security_group_labels,
                    },
                ),
                spec=kubernetes.batch.v1.JobSpecArgs(
                    # Remove job 30 minutes after completion
                    ttl_seconds_after_finished=60 * 30,
                    template=kubernetes.core.v1.PodTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            labels=deploy_job_pod_labels
                            | {"ol.mit.edu/job": "pre-deploy"},
                        ),
                        spec=kubernetes.core.v1.PodSpecArgs(
                            service_account_name=ol_app_k8s_config.application_service_account_name,
                            volumes=ol_app_k8s_config.extra_volumes or None,
                            init_containers=[
                                *[
                                    kubernetes.core.v1.ContainerArgs(
                                        **{
                                            k: v
                                            for k, v in vars(c).items()
                                            if k != "volume_mounts" and v is not None
                                        },
                                        volume_mounts=[
                                            *(getattr(c, "volume_mounts", None) or []),
                                            *ol_app_k8s_config.extra_volume_mounts,
                                            *ol_app_k8s_config.extra_init_volume_mounts,
                                        ],
                                    )
                                    for c in ol_app_k8s_config.extra_init_containers
                                ]
                            ]
                            or None,
                            containers=[
                                kubernetes.core.v1.ContainerArgs(
                                    name=command_name,
                                    image=app_image,
                                    command=command_array,
                                    image_pull_policy=image_pull_policy,
                                    env=application_deployment_env_vars,
                                    env_from=application_deployment_envfrom,
                                    resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                        requests=pre_deploy_requests,
                                        limits=pre_deploy_limits,
                                    ),
                                    volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                    or None,
                                    **app_container_security_context,
                                )
                                for (command_name, command_array) in pre_deploy_commands
                            ],
                            restart_policy="Never",
                            **worker_pod_spec_args,
                        ),
                    ),
                ),
                opts=resource_options,
            )
            deployment_options = deployment_options.merge(
                ResourceOptions(depends_on=[self.pre_deploy_job])
            )
            worker_deployment_options = resource_options.merge(
                ResourceOptions(depends_on=[self.pre_deploy_job])
            )

        app_containers.append(
            # Actual application run with uwsgi
            kubernetes.core.v1.ContainerArgs(
                name=f"{ol_app_k8s_config.application_name}-app",
                image=app_image,
                ports=[
                    kubernetes.core.v1.ContainerPortArgs(
                        container_port=application_port
                    ),
                    *effective_extra_ports,
                ],
                image_pull_policy=image_pull_policy,
                resources=kubernetes.core.v1.ResourceRequirementsArgs(
                    requests=ol_app_k8s_config.resource_requests,
                    limits=ol_app_k8s_config.resource_limits,
                ),
                command=effective_cmd_array,
                args=effective_arg_array,
                env=application_deployment_env_vars,
                env_from=application_deployment_envfrom,
                volume_mounts=webapp_volume_mounts,
                lifecycle=webapp_lifecycle,
                # `is None` rather than a falsy check: an explicitly supplied
                # empty mapping means "no probes at all", which the literal-dict
                # default used to allow and `or` would silently override with
                # the defaults.
                **(
                    default_probe_configs(application_port)
                    if ol_app_k8s_config.probe_configs is None
                    else ol_app_k8s_config.probe_configs
                ),
                **app_container_security_context,
            ),
        )
        # Append caller-supplied sidecar containers after the main app container.
        # They share the preStop sleep unless they set their own lifecycle, so a
        # sidecar that consumes the app's output (e.g. edxapp's vector tailing
        # tracking logs) is not stopped while the pod is still serving traffic.
        app_containers.extend(
            kubernetes.core.v1.ContainerArgs(
                **{k: v for k, v in vars(c).items() if v is not None},
                lifecycle=webapp_lifecycle,
            )
            if webapp_lifecycle and c.lifecycle is None
            else c
            for c in ol_app_k8s_config.extra_sidecar_containers
        )

        _application_deployment = kubernetes.apps.v1.Deployment(
            f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-deployment",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=_application_deployment_name,
                namespace=ol_app_k8s_config.application_namespace,
                labels=deployment_labels,
            ),
            spec=kubernetes.apps.v1.DeploymentSpecArgs(
                selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=application_labels,
                ),
                # Limits the chances of simulatious pod restarts -> db migrations
                # (hopefully)
                strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
                    type="RollingUpdate",
                    rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                        max_surge="100%",
                        max_unavailable=1,
                    ),
                ),
                template=kubernetes.core.v1.PodTemplateSpecArgs(
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        labels=application_pod_labels,
                        annotations={
                            "kubectl.kubernetes.io/default-container": (
                                f"{ol_app_k8s_config.application_name}-app"
                            ),
                            **pod_config_hash_annotations,
                        },
                    ),
                    spec=kubernetes.core.v1.PodSpecArgs(
                        volumes=volumes,
                        init_containers=[
                            *init_containers,
                        ],
                        dns_policy="ClusterFirst",
                        service_account_name=ol_app_k8s_config.application_service_account_name,
                        containers=app_containers,
                        **pod_spec_args,
                    ),
                ),
                **extra_deployment_args,
            ),
            opts=deployment_options,
        )
        self.application_deployment: kubernetes.apps.v1.Deployment = (
            _application_deployment
        )

        # Deliberately a narrower selector than `application_labels`, used by the
        # PodMonitor and the webapp ingress NetworkPolicy.
        #
        # Prometheus service discovery flattens a label name into a meta-label by
        # replacing every non-alphanumeric character with `_`, so
        # `ol.mit.edu/pod-security-group` and `ol.mit.edu/pod_security_group` both
        # become `__meta_kubernetes_pod_label_ol_mit_edu_pod_security_group`. An app
        # carrying both (the component always sets the hyphenated one; K8sAppLabels
        # emits the underscored one when `pod_security_group` is set) generates two
        # `keep` rules against that single meta-label demanding different values.
        # Nothing can satisfy both, the scrape pool resolves to zero targets, and the
        # app goes silently unmonitored -- no `up` series, no error, the PodMonitor
        # looks healthy. mitxonline lost every granian_* metric this way.
        #
        # Namespace + application + component=webapp is enough to reach the webapp
        # pods: celery and beat pods carry component=celery, and the pre/post-deploy
        # Job pods component=deploy-job.
        #
        # Leaving the security group name out also stops a security group replacement
        # from silently breaking the scrape.
        webapp_selector_labels = {
            "ol.mit.edu/application": ol_app_k8s_config.application_name,
            "ol.mit.edu/component": "webapp",
        }
        webapp_metrics_config = (
            ol_app_k8s_config.granian_config
            if ol_app_k8s_config.granian_config is not None
            and ol_app_k8s_config.granian_config.enable_metrics
            else None
        )

        if ol_app_k8s_config.manage_pod_monitor and webapp_metrics_config is not None:
            gc = webapp_metrics_config
            _pod_monitor_name = truncate_k8s_metanames(
                f"{ol_app_k8s_config.application_name}-webapp-pod-monitor"
            )
            self.webapp_pod_monitor = kubernetes.apiextensions.CustomResource(
                _pod_monitor_name,
                api_version="monitoring.coreos.com/v1",
                kind="PodMonitor",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_pod_monitor_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                spec={
                    "selector": {"matchLabels": webapp_selector_labels},
                    "podMetricsEndpoints": [
                        {
                            "port": "metrics",
                            "path": "/metrics",
                            "scheme": "http",
                            "interval": f"{gc.metrics_scrape_interval}s",
                        }
                    ],
                    "namespaceSelector": {
                        "matchNames": [ol_app_k8s_config.application_namespace]
                    },
                },
                opts=resource_options,
            )

        if post_deploy_commands := ol_app_k8s_config.post_deploy_commands:
            # Create post-deployment job
            self.post_deploy_job = kubernetes.batch.v1.Job(
                f"{ol_app_k8s_config.application_name}-{stack_info.env_suffix}-post-deploy-job",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=f"{_application_deployment_name}-post-deploy",
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels
                    | {
                        "ol.mit.edu/job": "post-deploy",
                        "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                        **security_group_labels,
                    },
                ),
                spec=kubernetes.batch.v1.JobSpecArgs(
                    # Remove job 30 minutes after completion
                    ttl_seconds_after_finished=60 * 30,
                    template=kubernetes.core.v1.PodTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            labels=deploy_job_pod_labels
                            | {"ol.mit.edu/job": "post-deploy"},
                        ),
                        spec=kubernetes.core.v1.PodSpecArgs(
                            service_account_name=ol_app_k8s_config.application_service_account_name,
                            volumes=ol_app_k8s_config.extra_volumes or None,
                            init_containers=[
                                *[
                                    kubernetes.core.v1.ContainerArgs(
                                        **{
                                            k: v
                                            for k, v in vars(c).items()
                                            if k != "volume_mounts" and v is not None
                                        },
                                        volume_mounts=[
                                            *(getattr(c, "volume_mounts", None) or []),
                                            *ol_app_k8s_config.extra_volume_mounts,
                                            *ol_app_k8s_config.extra_init_volume_mounts,
                                        ],
                                    )
                                    for c in ol_app_k8s_config.extra_init_containers
                                ]
                            ]
                            or None,
                            containers=[
                                kubernetes.core.v1.ContainerArgs(
                                    name=command_name,
                                    image=app_image,
                                    command=command_array,
                                    image_pull_policy=image_pull_policy,
                                    env=application_deployment_env_vars,
                                    env_from=application_deployment_envfrom,
                                    volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                    or None,
                                    **app_container_security_context,
                                )
                                for (
                                    command_name,
                                    command_array,
                                ) in post_deploy_commands
                            ],
                            restart_policy="Never",
                            **worker_pod_spec_args,
                        ),
                    ),
                ),
                opts=resource_options.merge(
                    ResourceOptions(depends_on=[_application_deployment])
                ),
            )

        # Pod Disruption Budget to ensure at least one web application pod is available.
        _application_pdb = kubernetes.policy.v1.PodDisruptionBudget(
            f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-pdb",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=f"{_application_deployment_name}-pdb",
                namespace=ol_app_k8s_config.application_namespace,
                labels=application_labels,
            ),
            spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
                max_unavailable=ol_app_k8s_config.app_pdb_maximum_unavailable,
                selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=application_labels,
                ),
            ),
            opts=resource_options,
        )

        if ol_app_k8s_config.webapp_keda_config is not None:
            keda_cfg = ol_app_k8s_config.webapp_keda_config

            # Build triggers: inject authenticationRef into any trigger that doesn't already have one
            def _build_keda_triggers(
                triggers: list[dict[str, Any]],
                auth_name: str | None,
            ) -> list[dict[str, Any]]:
                if not auth_name:
                    return triggers
                result = []
                for trigger in triggers:
                    t = dict(trigger)
                    if "authenticationRef" not in t:
                        t["authenticationRef"] = {"name": auth_name}
                    result.append(t)
                return result

            _webapp_scaled_object_name = truncate_k8s_metanames(
                f"{ol_app_k8s_config.application_name}-webapp-scaledobject"
            )
            self.webapp_autoscaler = kubernetes.apiextensions.CustomResource(
                f"{ol_app_k8s_config.application_name}-{stack_info.env_suffix}-webapp-scaledobject",
                api_version="keda.sh/v1alpha1",
                kind="ScaledObject",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_webapp_scaled_object_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=application_labels,
                ),
                spec={
                    "scaleTargetRef": {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": _application_deployment_name,
                    },
                    "minReplicaCount": ol_app_k8s_config.application_min_replicas,
                    "maxReplicaCount": ol_app_k8s_config.application_max_replicas,
                    "pollingInterval": keda_cfg.polling_interval,
                    "cooldownPeriod": keda_cfg.cooldown_period,
                    "advanced": {
                        "horizontalPodAutoscalerConfig": {
                            "behavior": {
                                "scaleUp": {
                                    "stabilizationWindowSeconds": keda_cfg.scale_up_stabilization_seconds,
                                    "policies": [
                                        {
                                            "type": "Percent",
                                            "value": keda_cfg.scale_up_percent,
                                            "periodSeconds": keda_cfg.scale_up_period_seconds,
                                        }
                                    ],
                                },
                                "scaleDown": {
                                    "stabilizationWindowSeconds": keda_cfg.scale_down_stabilization_seconds,
                                    "policies": [
                                        {
                                            "type": "Percent",
                                            "value": keda_cfg.scale_down_percent,
                                            "periodSeconds": keda_cfg.scale_down_period_seconds,
                                        }
                                    ],
                                },
                            }
                        }
                    },
                    "triggers": _build_keda_triggers(
                        keda_cfg.triggers, keda_cfg.trigger_authentication_name
                    ),
                },
                opts=resource_options.merge(
                    ResourceOptions(
                        depends_on=[_application_deployment],
                        delete_before_replace=True,
                        aliases=ol_app_k8s_config.webapp_keda_aliases or None,
                    )
                ),
            )
        elif ol_app_k8s_config.manage_webapp_autoscaler:
            self.webapp_autoscaler = kubernetes.autoscaling.v2.HorizontalPodAutoscaler(
                "application-hpa",
                spec=kubernetes.autoscaling.v2.HorizontalPodAutoscalerSpecArgs(
                    scale_target_ref=kubernetes.autoscaling.v2.CrossVersionObjectReferenceArgs(
                        api_version="apps/v1",
                        kind="Deployment",
                        name=truncate_k8s_metanames(
                            f"{ol_app_k8s_config.application_name}-app"
                        ),
                    ),
                    min_replicas=ol_app_k8s_config.application_min_replicas,
                    max_replicas=ol_app_k8s_config.application_max_replicas,
                    metrics=ol_app_k8s_config.hpa_scaling_metrics,
                    behavior=kubernetes.autoscaling.v2.HorizontalPodAutoscalerBehaviorArgs(
                        scale_up=kubernetes.autoscaling.v2.HPAScalingRulesArgs(
                            stabilization_window_seconds=60,
                            select_policy="Max",
                            policies=[
                                kubernetes.autoscaling.v2.HPAScalingPolicyArgs(
                                    type="Percent",
                                    value=100,
                                    period_seconds=60,
                                )
                            ],
                        ),
                        scale_down=kubernetes.autoscaling.v2.HPAScalingRulesArgs(
                            stabilization_window_seconds=300,
                            select_policy="Min",
                            policies=[
                                kubernetes.autoscaling.v2.HPAScalingPolicyArgs(
                                    type="Percent",
                                    value=25,
                                    period_seconds=60,
                                )
                            ],
                        ),
                    ),
                ),
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    namespace=ol_app_k8s_config.application_namespace,
                ),
            )

        # Vertical memory management for the webapp container.
        #
        # This is the counterpart to dropping memory from hpa_scaling_metrics: the
        # horizontal scaler (HPA or KEDA) owns CPU/throughput, and this VPA owns
        # memory. They do not contend because they no longer share a resource.
        # Without it, memory would be unmanaged entirely and pods would keep being
        # OOMKilled at whatever static limit was declared.
        #
        # controlled_resources is memory-only by design -- letting the VPA move CPU
        # requests would change the denominator of the CPU utilization the HPA (or a
        # KEDA cpu trigger) scales on.
        if ol_app_k8s_config.manage_webapp_memory_vpa:
            _webapp_memory_limit = ol_app_k8s_config.resource_limits.get("memory")
            if _webapp_memory_limit is None:
                msg = (
                    f"{ol_app_k8s_config.application_name}: "
                    "manage_webapp_memory_vpa requires resource_limits['memory'] to "
                    "derive the VPA bounds. Set a memory limit, or pass "
                    "manage_webapp_memory_vpa=False."
                )
                raise ValueError(msg)
            _vpa_min_memory = (
                ol_app_k8s_config.webapp_vpa_min_allowed_memory
                or ol_app_k8s_config.resource_requests.get("memory")
                or _webapp_memory_limit
            )
            if ol_app_k8s_config.webapp_vpa_max_allowed_memory is not None:
                _vpa_max_memory = ol_app_k8s_config.webapp_vpa_max_allowed_memory
            else:
                # Default ceiling of 2x the declared limit: enough headroom to absorb
                # the growth that was previously ending in an OOM kill, while still
                # bounding a genuine leak rather than letting it consume the node.
                _vpa_max_memory = f"{int(parse_quantity(_webapp_memory_limit)) * 2 // (1024 * 1024)}Mi"
            make_vpa(
                name=truncate_k8s_metanames(
                    f"{_application_deployment_name}-memory-vpa"
                ),
                namespace=ol_app_k8s_config.application_namespace,
                target_kind="Deployment",
                target_name=_application_deployment_name,
                controlled_resources=["memory"],
                container_name=f"{ol_app_k8s_config.application_name}-app",
                # Sidecars (nginx, vector, ...) keep their own declared requests.
                # Naming a single container is not enough on its own: VPA applies its
                # default behaviour to any container lacking a matching policy.
                disable_other_containers=True,
                min_allowed={"memory": _vpa_min_memory},
                max_allowed={"memory": _vpa_max_memory},
                opts=resource_options.merge(
                    ResourceOptions(depends_on=[_application_deployment])
                ),
            )

        # A kubernetes service resource to act as load balancer for the app instances
        _application_service = kubernetes.core.v1.Service(
            f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-service",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=truncate_k8s_metanames(
                    ol_app_k8s_config.application_lb_service_name
                ),
                namespace=ol_app_k8s_config.application_namespace,
                labels=ol_app_k8s_config.k8s_global_labels,
            ),
            spec=kubernetes.core.v1.ServiceSpecArgs(
                selector=application_labels,
                ports=[
                    kubernetes.core.v1.ServicePortArgs(
                        name=ol_app_k8s_config.application_lb_service_port_name,
                        port=application_port,
                        target_port=application_port,
                        protocol="TCP",
                        app_protocol=ol_app_k8s_config.application_lb_service_app_protocol,
                    ),
                ],
                type="ClusterIP",
            ),
            opts=resource_options.merge(
                ResourceOptions(
                    depends_on=[_application_deployment],
                    aliases=ol_app_k8s_config.webapp_service_aliases or None,
                    custom_timeouts=_deployment_timeout,
                )
            ),
        )
        self.application_service: kubernetes.core.v1.Service = _application_service

        self.webapp_network_policy: kubernetes.networking.v1.NetworkPolicy | None = None
        if ingress_config := ol_app_k8s_config.webapp_ingress_config:
            ingress_rules = [
                kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                    from_=[
                        kubernetes.networking.v1.NetworkPolicyPeerArgs(
                            namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                match_labels={
                                    "kubernetes.io/metadata.name": ingress_config.gateway_namespace
                                }
                            ),
                            pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                match_labels=ingress_config.gateway_pod_labels
                            ),
                        )
                    ],
                    ports=[
                        kubernetes.networking.v1.NetworkPolicyPortArgs(
                            port=application_port, protocol="TCP"
                        )
                    ],
                )
            ]
            if (
                ol_app_k8s_config.manage_pod_monitor
                and webapp_metrics_config is not None
            ):
                ingress_rules.append(
                    kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                        from_=[
                            kubernetes.networking.v1.NetworkPolicyPeerArgs(
                                namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                    match_labels={
                                        "kubernetes.io/metadata.name": ingress_config.metrics_scraper_namespace
                                    }
                                )
                            )
                        ],
                        ports=[
                            kubernetes.networking.v1.NetworkPolicyPortArgs(
                                port=webapp_metrics_config.metrics_port,
                                protocol="TCP",
                            )
                        ],
                    )
                )
            _network_policy_name = truncate_k8s_metanames(
                f"{ol_app_k8s_config.application_name}-webapp-ingress"
            )
            self.webapp_network_policy = kubernetes.networking.v1.NetworkPolicy(
                _network_policy_name,
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_network_policy_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
                    pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels=webapp_selector_labels
                    ),
                    policy_types=["Ingress"],
                    ingress=ingress_rules,
                ),
                opts=resource_options,
            )

        # The Redis trigger every worker ScaledObject shares, less its per-worker
        # list. None when manage_celery_autoscalers is False; the config validator
        # guarantees celery_redis_config otherwise.
        celery_redis_trigger: Output[dict[str, Any]] | None = None
        celery_redis_trigger_deps: list[Resource] = []
        self.celery_redis_auth_secret: kubernetes.core.v1.Secret | None = None
        self.celery_redis_trigger_auth: (
            kubernetes.apiextensions.CustomResource | None
        ) = None
        if (
            ol_app_k8s_config.manage_celery_autoscalers
            and ol_app_k8s_config.celery_worker_configs
            and (redis_config := ol_app_k8s_config.celery_redis_config)
        ):
            # KEDA reads the password through a TriggerAuthentication so it lives
            # in a Secret instead of in every ScaledObject's spec, which anyone who
            # can read ScaledObjects in the namespace could see.
            celery_redis_auth_name = truncate_k8s_metanames(
                f"{ol_app_k8s_config.application_name}-celery-redis-auth".replace(
                    "_", "-"
                )
            )
            self.celery_redis_auth_secret = kubernetes.core.v1.Secret(
                f"{ol_app_k8s_config.application_name}-celery-redis-auth-{stack_info.env_suffix}",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=celery_redis_auth_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                string_data={"password": Output.secret(redis_config.password)},
                opts=resource_options,
            )
            self.celery_redis_trigger_auth = kubernetes.apiextensions.CustomResource(
                f"{ol_app_k8s_config.application_name}-celery-redis-trigger-auth-{stack_info.env_suffix}",
                api_version="keda.sh/v1alpha1",
                kind="TriggerAuthentication",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=celery_redis_auth_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                spec={
                    "secretTargetRef": [
                        {
                            "parameter": "password",
                            "name": celery_redis_auth_name,
                            "key": "password",
                        }
                    ]
                },
                opts=resource_options.merge(
                    ResourceOptions(depends_on=[self.celery_redis_auth_secret])
                ),
            )
            celery_redis_trigger = redis_config.host.apply(
                partial(
                    _celery_redis_trigger,
                    redis_config=redis_config,
                    auth_name=celery_redis_auth_name,
                )
            )
            celery_redis_trigger_deps = [self.celery_redis_trigger_auth]

        celery_alert_tier_label = {
            ALERT_TIER_LABEL: str(ol_app_k8s_config.celery_alert_tier)
        }
        for celery_worker_config in ol_app_k8s_config.celery_worker_configs:
            celery_labels = ol_app_k8s_config.k8s_global_labels | {
                "ol.mit.edu/component": str(Component.celery),
                "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                **security_group_labels,
                # This is important!
                # Every type of worker needs a unique set of labels or the pod selectors will break.
                "ol.mit.edu/worker-name": celery_worker_config.worker_name,
            }

            # Add Slack channel label if specified
            if ol_app_k8s_config.slack_channel:
                celery_labels["ol.mit.edu/slack-channel"] = (
                    ol_app_k8s_config.slack_channel
                )

            celery_pod_labels = celery_labels | celery_alert_tier_label | version_label

            _celery_deployment_name = celery_worker_deployment_name(
                ol_app_k8s_config.application_name,
                celery_worker_config.worker_name or "",
            )
            self.celery_deployment_names.append(_celery_deployment_name)
            _celery_deployment = kubernetes.apps.v1.Deployment(
                f"{ol_app_k8s_config.application_name}-celery-worker-{celery_worker_config.worker_name}-{stack_info.env_suffix}",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_celery_deployment_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=celery_pod_labels,
                    annotations=(
                        {"pulumi.com/skipAwait": "true"}
                        if celery_worker_config.skip_rollout_await
                        else None
                    ),
                ),
                spec=kubernetes.apps.v1.DeploymentSpecArgs(
                    selector=kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels=celery_labels,
                    ),
                    # KEDA owns the replica count when it manages the worker.
                    replicas=(
                        None
                        if ol_app_k8s_config.manage_celery_autoscalers
                        else celery_worker_config.min_replicas
                    ),
                    template=kubernetes.core.v1.PodTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            labels=celery_pod_labels,
                            annotations=pod_config_hash_annotations or None,
                        ),
                        # Ref: https://docs.celeryq.dev/en/stable/reference/cli.html#celery-worker
                        spec=kubernetes.core.v1.PodSpecArgs(
                            service_account_name=ol_app_k8s_config.application_service_account_name,
                            dns_policy="ClusterFirst",
                            volumes=ol_app_k8s_config.extra_volumes or None,
                            init_containers=[
                                *[
                                    kubernetes.core.v1.ContainerArgs(
                                        **{
                                            k: v
                                            for k, v in vars(c).items()
                                            if k != "volume_mounts" and v is not None
                                        },
                                        volume_mounts=[
                                            *(getattr(c, "volume_mounts", None) or []),
                                            *ol_app_k8s_config.extra_volume_mounts,
                                            *ol_app_k8s_config.extra_init_volume_mounts,
                                        ],
                                    )
                                    for c in ol_app_k8s_config.extra_init_containers
                                ]
                            ]
                            or None,
                            containers=[
                                kubernetes.core.v1.ContainerArgs(
                                    name="celery-worker",
                                    image=app_image,
                                    command=[
                                        "celery",
                                        "-A",  # Application name
                                        celery_worker_config.application_name,
                                        "worker",  # COMMAND
                                        "-E",  # send task-related events for monitoring
                                        # Gossip is worker-to-worker peer
                                        # awareness, and on a Redis broker it
                                        # leaks. Every worker that starts
                                        # declares a celeryev.<uuid> queue for
                                        # it
                                        # (celery.worker.consumer.gossip.Gossip.get_consumers)
                                        # and relies on the broker to reclaim
                                        # it. kombu's Redis transport never
                                        # does: Channel.close() only deletes
                                        # queues in _fanout_queues, which
                                        # _queue_bind populates only for FANOUT
                                        # exchanges, and celery declares
                                        # celeryev as a TOPIC exchange. So the
                                        # queue and its binding survive even a
                                        # clean shutdown, and the exchange goes
                                        # on copying every event into the
                                        # orphan forever. 4,112 of them held
                                        # 64.7 GiB on
                                        # edxapp-redis-mitxonline-production on
                                        # 2026-09-21.
                                        # This does NOT affect monitoring:
                                        # events are still emitted by -E above,
                                        # and leek's revoke goes over pidbox
                                        # (the Control bootstep), not gossip.
                                        "--without-gossip",
                                        *(
                                            [
                                                "-Q",  # queue name filter
                                                celery_worker_config.queue_name,
                                            ]
                                            if celery_worker_config.queue_name
                                            else []
                                        ),
                                        *(
                                            ["-B"]
                                            if celery_worker_config.run_beat
                                            else []
                                        ),
                                        "-l",  # set log level
                                        celery_worker_config.log_level,
                                        "--max-tasks-per-child",  # Max number of tasks the pool worker will process before being replaced
                                        "100",
                                        *(
                                            [
                                                # Max RSS (KiB) a pool worker may
                                                # hold before being replaced
                                                "--max-memory-per-child",
                                                str(
                                                    celery_worker_config.max_memory_per_child_kib
                                                ),
                                            ]
                                            if celery_worker_config.max_memory_per_child_kib
                                            else []
                                        ),
                                        "--concurrency=2",  # Don't try to use all cores on node
                                        "--prefetch-multiplier=1",
                                    ],
                                    env=application_deployment_env_vars,
                                    env_from=application_deployment_envfrom,
                                    resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                        requests=celery_worker_config.resource_requests,
                                        limits=celery_worker_config.resource_limits,
                                    ),
                                    volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                    or None,
                                    **app_container_security_context,
                                ),
                                *ol_app_k8s_config.extra_sidecar_containers,
                            ],
                            **worker_pod_spec_args,
                        ),
                    ),
                ),
                opts=worker_deployment_options,
            )
            self.celery_deployments.append(_celery_deployment)

            if celery_redis_trigger is None:
                continue
            _celery_scaled_object = kubernetes.apiextensions.CustomResource(
                f"{ol_app_k8s_config.application_name}-celery-worker-{celery_worker_config.worker_name}-{stack_info.env_suffix}-scaledobject",
                api_version="keda.sh/v1alpha1",
                kind="ScaledObject",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_celery_deployment_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=celery_labels,
                ),
                spec=celery_redis_trigger.apply(
                    partial(
                        _celery_worker_scaled_object_spec,
                        worker=celery_worker_config,
                        deployment_name=_celery_deployment_name,
                    )
                ),
                opts=resource_options.merge(
                    ResourceOptions(
                        delete_before_replace=True,
                        depends_on=celery_redis_trigger_deps,
                    )
                ),
            )
            self.celery_scaled_objects.append(_celery_scaled_object)

        if ol_app_k8s_config.celery_beat_config is not None:
            beat_config = ol_app_k8s_config.celery_beat_config
            beat_labels = ol_app_k8s_config.k8s_global_labels | {
                "ol.mit.edu/component": str(Component.celery),
                "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                **security_group_labels,
                "ol.mit.edu/worker-name": "beat",
            }
            if ol_app_k8s_config.slack_channel:
                beat_labels["ol.mit.edu/slack-channel"] = (
                    ol_app_k8s_config.slack_channel
                )
            _beat_deployment_name = celery_beat_deployment_name(
                ol_app_k8s_config.application_name
            )
            self.beat_deployment_name = _beat_deployment_name
            beat_pod_labels = beat_labels | celery_alert_tier_label | version_label
            self.beat_deployment = kubernetes.apps.v1.Deployment(
                f"{ol_app_k8s_config.application_name}-celery-beat-{stack_info.env_suffix}",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_beat_deployment_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=beat_pod_labels,
                ),
                spec=kubernetes.apps.v1.DeploymentSpecArgs(
                    replicas=1,
                    selector=kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels=beat_labels,
                    ),
                    template=kubernetes.core.v1.PodTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            labels=beat_pod_labels,
                            annotations=pod_config_hash_annotations or None,
                        ),
                        spec=kubernetes.core.v1.PodSpecArgs(
                            service_account_name=ol_app_k8s_config.application_service_account_name,
                            dns_policy="ClusterFirst",
                            volumes=ol_app_k8s_config.extra_volumes or None,
                            init_containers=[
                                *[
                                    kubernetes.core.v1.ContainerArgs(
                                        **{
                                            k: v
                                            for k, v in vars(c).items()
                                            if k != "volume_mounts" and v is not None
                                        },
                                        volume_mounts=[
                                            *(getattr(c, "volume_mounts", None) or []),
                                            *ol_app_k8s_config.extra_volume_mounts,
                                            *ol_app_k8s_config.extra_init_volume_mounts,
                                        ],
                                    )
                                    for c in ol_app_k8s_config.extra_init_containers
                                ]
                            ]
                            or None,
                            containers=[
                                kubernetes.core.v1.ContainerArgs(
                                    name="celery-beat",
                                    image=app_image,
                                    command=[
                                        "celery",
                                        "-A",
                                        beat_config.application_name,
                                        "beat",
                                        "--scheduler",
                                        beat_config.scheduler,
                                        "-l",
                                        beat_config.log_level,
                                    ],
                                    env=application_deployment_env_vars,
                                    env_from=application_deployment_envfrom,
                                    resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                        requests=beat_config.resource_requests,
                                        limits=beat_config.resource_limits,
                                    ),
                                    volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                    or None,
                                    **app_container_security_context,
                                ),
                                *ol_app_k8s_config.extra_sidecar_containers,
                            ],
                            **worker_pod_spec_args,
                        ),
                    ),
                ),
                opts=worker_deployment_options,
            )

        for scheduled_job in ol_app_k8s_config.scheduled_jobs:
            # Deliberately NOT application_labels: those are the webapp Deployment's
            # selector, so a job pod carrying them is counted by the webapp's HPA/KEDA
            # while it runs, and a job that runs on a schedule and can be slow must
            # not perturb webapp scaling. The pod-security-group label is kept because
            # the SecurityGroupPolicy below selects on it, and without it the job has
            # no route to RDS/Mongo/the search cluster.
            scheduled_job_labels = ol_app_k8s_config.k8s_global_labels | {
                "ol.mit.edu/component": "scheduled-job",
                "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                **security_group_labels,
                "ol.mit.edu/job-name": scheduled_job.name,
                **version_label,
            }
            _scheduled_job_name = scheduled_job_name(
                ol_app_k8s_config.application_name, scheduled_job.name
            )
            self.scheduled_job_names.append(_scheduled_job_name)
            _scheduled_job = kubernetes.batch.v1.CronJob(
                f"{ol_app_k8s_config.application_name}-{scheduled_job.name}-{stack_info.env_suffix}-cronjob",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_scheduled_job_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=scheduled_job_labels,
                ),
                spec=kubernetes.batch.v1.CronJobSpecArgs(
                    schedule=scheduled_job.schedule,
                    suspend=scheduled_job.suspend,
                    concurrency_policy=scheduled_job.concurrency_policy,
                    starting_deadline_seconds=scheduled_job.starting_deadline_seconds,
                    successful_jobs_history_limit=scheduled_job.successful_jobs_history_limit,
                    failed_jobs_history_limit=scheduled_job.failed_jobs_history_limit,
                    job_template=kubernetes.batch.v1.JobTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            labels=scheduled_job_labels,
                        ),
                        spec=kubernetes.batch.v1.JobSpecArgs(
                            backoff_limit=scheduled_job.backoff_limit,
                            active_deadline_seconds=scheduled_job.active_deadline_seconds,
                            template=kubernetes.core.v1.PodTemplateSpecArgs(
                                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                                    labels=scheduled_job_labels,
                                    # A run that Karpenter consolidation evicts
                                    # starts over from scratch, and one eviction
                                    # uses up the default backoff_limit of 1.
                                    annotations={
                                        **pod_config_hash_annotations,
                                        "karpenter.sh/do-not-disrupt": "true",
                                    },
                                ),
                                spec=kubernetes.core.v1.PodSpecArgs(
                                    service_account_name=ol_app_k8s_config.application_service_account_name,
                                    dns_policy="ClusterFirst",
                                    volumes=ol_app_k8s_config.extra_volumes or None,
                                    # Init containers are included because they are how
                                    # the application's runtime config gets built (e.g.
                                    # edxapp's config aggregator writing lms/cms.env.yml);
                                    # without them the command starts with no settings.
                                    init_containers=[
                                        *[
                                            kubernetes.core.v1.ContainerArgs(
                                                **{
                                                    k: v
                                                    for k, v in vars(c).items()
                                                    if k != "volume_mounts"
                                                    and v is not None
                                                },
                                                volume_mounts=[
                                                    *(
                                                        getattr(
                                                            c, "volume_mounts", None
                                                        )
                                                        or []
                                                    ),
                                                    *ol_app_k8s_config.extra_volume_mounts,
                                                    *ol_app_k8s_config.extra_init_volume_mounts,
                                                ],
                                            )
                                            for c in ol_app_k8s_config.extra_init_containers
                                        ]
                                    ]
                                    or None,
                                    # extra_sidecar_containers is deliberately omitted.
                                    # Sidecars here are long-running (log shippers and
                                    # the like) and never exit, so a Job carrying one
                                    # stays Running forever and never completes.
                                    containers=[
                                        kubernetes.core.v1.ContainerArgs(
                                            name=scheduled_job.name,
                                            image=app_image,
                                            command=scheduled_job.command,
                                            image_pull_policy=image_pull_policy,
                                            env=application_deployment_env_vars,
                                            env_from=application_deployment_envfrom,
                                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                                requests=scheduled_job.resource_requests,
                                                limits=scheduled_job.resource_limits,
                                            ),
                                            volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                            or None,
                                            **app_container_security_context,
                                        ),
                                    ],
                                    restart_policy="Never",
                                    **worker_pod_spec_args,
                                ),
                            ),
                        ),
                    ),
                ),
                opts=resource_options,
            )
            self.scheduled_jobs.append(_scheduled_job)

        if ol_app_k8s_config.dev_shell_config is not None:
            dev_shell_config = ol_app_k8s_config.dev_shell_config
            # Same reasoning as the scheduled jobs above: these must not be the
            # webapp's selector labels or the webapp HPA/KEDA counts this pod, and
            # they must not be a celery worker's or its KEDA ScaledObject and VPA
            # adopt it. The pod-security-group label stays so the SecurityGroupPolicy
            # below gives the shell the same RDS/Redis reachability as the webapp.
            dev_shell_labels = ol_app_k8s_config.k8s_global_labels | {
                "ol.mit.edu/component": "dev-shell",
                "ol.mit.edu/application": f"{ol_app_k8s_config.application_name}",
                **security_group_labels,
            }
            if ol_app_k8s_config.slack_channel:
                dev_shell_labels["ol.mit.edu/slack-channel"] = (
                    ol_app_k8s_config.slack_channel
                )
            _dev_shell_deployment_name = dev_shell_deployment_name(
                ol_app_k8s_config.application_name
            )
            self.dev_shell_deployment_name = _dev_shell_deployment_name
            self.dev_shell_deployment = kubernetes.apps.v1.Deployment(
                f"{ol_app_k8s_config.application_name}-dev-shell-{stack_info.env_suffix}",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=_dev_shell_deployment_name,
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=dev_shell_labels,
                ),
                spec=kubernetes.apps.v1.DeploymentSpecArgs(
                    replicas=0,
                    strategy=kubernetes.apps.v1.DeploymentStrategyArgs(type="Recreate"),
                    selector=kubernetes.meta.v1.LabelSelectorArgs(
                        match_labels=dev_shell_labels,
                    ),
                    template=kubernetes.core.v1.PodTemplateSpecArgs(
                        metadata=kubernetes.meta.v1.ObjectMetaArgs(
                            # Not the selector: dev_shell_labels is one.
                            labels=dev_shell_labels | version_label,
                            annotations={
                                **pod_config_hash_annotations,
                                "karpenter.sh/do-not-disrupt": "true",
                                "kubectl.kubernetes.io/default-container": "dev-shell",
                            },
                        ),
                        spec=kubernetes.core.v1.PodSpecArgs(
                            service_account_name=ol_app_k8s_config.application_service_account_name,
                            dns_policy="ClusterFirst",
                            termination_grace_period_seconds=dev_shell_config.termination_grace_period_seconds,
                            volumes=ol_app_k8s_config.extra_volumes or None,
                            # Init containers build the application's runtime config
                            # (see the scheduled jobs above); the collectstatic and
                            # migration init steps are omitted because a shell needs
                            # neither.
                            init_containers=[
                                *[
                                    kubernetes.core.v1.ContainerArgs(
                                        **{
                                            k: v
                                            for k, v in vars(c).items()
                                            if k != "volume_mounts" and v is not None
                                        },
                                        volume_mounts=[
                                            *(getattr(c, "volume_mounts", None) or []),
                                            *ol_app_k8s_config.extra_volume_mounts,
                                            *ol_app_k8s_config.extra_init_volume_mounts,
                                        ],
                                    )
                                    for c in ol_app_k8s_config.extra_init_containers
                                ]
                            ]
                            or None,
                            # No sidecars: nothing routes here, so nginx has nothing to
                            # proxy, and a log shipper would only ever see "sleep".
                            containers=[
                                kubernetes.core.v1.ContainerArgs(
                                    name="dev-shell",
                                    image=app_image,
                                    command=dev_shell_config.command,
                                    image_pull_policy=image_pull_policy,
                                    env=application_deployment_env_vars,
                                    env_from=application_deployment_envfrom,
                                    resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                        requests=dev_shell_config.resource_requests,
                                        limits=dev_shell_config.resource_limits,
                                    ),
                                    volume_mounts=ol_app_k8s_config.extra_volume_mounts
                                    or None,
                                    **app_container_security_context,
                                ),
                            ],
                            **worker_pod_spec_args,
                        ),
                    ),
                ),
                # replicas is the developer's knob (kubectl scale), not Pulumi's.
                # Without this every deploy would scale a shell in use back to 0.
                opts=ResourceOptions.merge(
                    resource_options,
                    ResourceOptions(ignore_changes=["spec.replicas"]),
                ),
            )

        if (
            ol_app_k8s_config.application_security_group_id is not None
            and ol_app_k8s_config.application_security_group_name is not None
        ):
            self.security_group_policy = kubernetes.apiextensions.CustomResource(
                f"{ol_app_k8s_config.application_name}-application-{stack_info.env_suffix}-application-pod-security-group-policy",
                api_version="vpcresources.k8s.aws/v1beta1",
                kind="SecurityGroupPolicy",
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    name=ol_app_k8s_config.application_security_group_name.apply(
                        truncate_k8s_metanames
                    ),
                    namespace=ol_app_k8s_config.application_namespace,
                    labels=ol_app_k8s_config.k8s_global_labels,
                ),
                spec={
                    "podSelector": {
                        "matchLabels": {
                            "ol.mit.edu/pod-security-group": ol_app_k8s_config.application_security_group_name.apply(
                                truncate_k8s_metanames
                            ),
                        },
                    },
                    "securityGroups": {
                        "groupIds": [
                            ol_app_k8s_config.application_security_group_id,
                        ],
                    },
                },
            )

    @property
    def all_deployment_names(self) -> list[str]:
        """All Kubernetes Deployment names managed by this component.

        Includes the webapp deployment, all celery worker deployments, the
        celery beat deployment and the developer shell (each if configured).  Use this to populate
        ``restart_targets`` on ``OLVaultK8SDynamicSecretConfig`` so that all
        pods restart when Vault dynamic credentials are rotated:

        .. code-block:: python

            app = OLApplicationK8s(config)
            OLVaultK8SDynamicSecretConfig(
                ...
                restart_targets=[
                    OLVaultRestartTarget(kind="Deployment", name=name)
                    for name in app.all_deployment_names
                ],
            )
        """
        names = [self.webapp_deployment_name]
        names.extend(self.celery_deployment_names)
        if self.beat_deployment_name:
            names.append(self.beat_deployment_name)
        if self.dev_shell_deployment_name:
            names.append(self.dev_shell_deployment_name)
        return names
