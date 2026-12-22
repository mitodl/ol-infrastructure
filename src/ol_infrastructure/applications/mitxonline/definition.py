# ruff: noqa: E501
"""What MITx Online is in every environment it runs in.

The ``OLApplicationK8sConfig`` and the APISIX routes that do not depend on
where the application runs live here. Everything that does (the environment,
hostnames, the Secrets to mount, the image, sizing, what the cluster can do)
arrives as a ``MitxonlineBindings``. The deployed program builds its
bindings from the AWS and Vault resources it creates. A local program builds
them from the local platform. See docs/plans/local-dev-deployed-parity.md.

Nothing in this module may read Pulumi config, a stack reference, or a cloud
API, so that importing it needs no provider.
"""

from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    field_validator,
    model_validator,
)

from bridge.lib.constants import (
    LEARN_API_MITXONLINE_PATH_PREFIX,
    LearnSession,
    apisix_oidc_session_cookie_name,
    edxapp_lms_service_host,
)
from bridge.lib.magic_numbers import STATIC_ASSET_MAX_AGE_SECONDS
from ol_infrastructure.components.services.apisix import (
    OLApisixExternalUpstreamConfig,
    OLApisixOIDCConfig,
    OLApisixOIDCResources,
    OLApisixOIDCRouteGroup,
    OLApisixOIDCSecretCredentials,
    OLApisixOIDCVaultCredentials,
    OLApisixPluginConfig,
    OLApisixRouteConfig,
    learn_session_oidc_config,
    oidc_gateway_pre_function_plugin,
    stale_session_cookie_cleanup_plugin,
)
from ol_infrastructure.components.services.k8s import (
    GranianConfig,
    OLApplicationK8sCeleryBeatConfig,
    OLApplicationK8sCeleryRedisConfig,
    OLApplicationK8sCeleryWorkerConfig,
    OLApplicationK8sConfig,
    OLApplicationK8sDevShellConfig,
    OLApplicationK8sKedaWebappScalingConfig,
    application_deployment_names,
)
from ol_infrastructure.lib.app_bindings import (
    ClusterCapabilities,
    WorkloadResources,
    oidc_credentials,
    validate_queue_sizing,
)
from ol_infrastructure.lib.app_bindings import (
    celery_worker_configs as _celery_worker_configs,
)
from ol_infrastructure.lib.ol_types import Services
from ol_infrastructure.lib.pulumi_helper import merge_otel_resource_attributes

__all__ = [
    "API_PATH_PREFIX",
    "CELERY_QUEUE_NAMES",
    "LOCAL_AND_DEPLOYED_ENV",
    "NAMESPACE",
    "OPENEDX_LOGIN_PATH",
    "RELOAD_IGNORE_DIRS",
    "WEBAPP_SERVICE_NAME",
    "WEBAPP_SERVICE_PORT_NAME",
    "WEB_MEMORY_CEILING",
    "ClusterCapabilities",
    "MitxonlineBindings",
    "MitxonlineHostnames",
    "MitxonlineSizing",
    "OpenedxLoginGate",
    "WorkloadResources",
    "application_config",
    "celery_worker_configs",
    "cors_allow_origins",
    "deployment_names",
    "direct_oidc_config",
    "direct_route_configs",
    "direct_route_group",
    "environment_variables",
    "learn_session",
    "openedx_login_gate_route_configs",
    "openedx_login_gate_upstream_config",
    "prefixed_oidc_config",
    "prefixed_route_configs",
    "prefixed_route_group",
    "shared_plugins",
]

NAMESPACE = "mitxonline"
WEBAPP_SERVICE_NAME = "mitxonline-webapp"
WEBAPP_SERVICE_PORT_NAME = "http"
# Every webapp route resolves to pod IPs, so the webapp's ApisixUpstream
# (retries=1, in __main__.py) can retry a refused or reset connection on
# another pod.
_WEBAPP_BACKEND: dict[str, Any] = {
    "backend_service_name": WEBAPP_SERVICE_NAME,
    "backend_service_port": WEBAPP_SERVICE_PORT_NAME,
    "backend_resolve_granularity": "endpoint",
}
# The MIT Learn API host serves this application under /mitxonline/*.
API_PATH_PREFIX = LEARN_API_MITXONLINE_PATH_PREFIX
WEB_MEMORY_CEILING = "3Gi"

# Directories Tilt syncs into the container that hold no Python.
RELOAD_IGNORE_DIRS = ["frontend", "static", "staticfiles"]

# Environment values that hold wherever the application runs, a developer's
# cluster included; the bindings are applied over them. A value belongs here
# only if local-dev wants it too. Anything true of the deployed stacks alone
# (third-party service hosts, S3, real mailboxes) is a default in the deployed
# program, not here.
LOCAL_AND_DEPLOYED_ENV = {
    "KEYCLOAK_REALM_NAME": "olapps",
    # The APISIX user middleware reads the X-Userinfo header the gateway injects
    # and logs in (creating if needed) the Django user. The app defaults it to
    # disabled, which leaves requests authenticated only by the gateway
    # anonymous.
    "MITOL_APIGATEWAY_DISABLE_MIDDLEWARE": "false",
    # The refund sheet's column layout; a developer works against a copy of it.
    "MITOL_GOOGLE_SHEETS_REFUNDS_COMPLETED_DATE_COL": "12",
    "MITOL_GOOGLE_SHEETS_REFUNDS_ERROR_COL": "13",
    "MITOL_GOOGLE_SHEETS_REFUNDS_SKIP_ROW_COL": "14",
    "MITX_ONLINE_DB_DISABLE_SSL": "True",  # the app never speaks TLS to Postgres itself
    "MITX_ONLINE_FROM_EMAIL": "MIT Learn <mitlearn-support@mit.edu>",
    "MITX_ONLINE_OAUTH_PROVIDER": "mitxonline-oauth2",
    "MITX_ONLINE_REPLY_TO_ADDRESS": "MIT Learn <mitlearn-support@mit.edu>",
    "MITX_ONLINE_SECURE_SSL_REDIRECT": "False",  # TLS terminates at the gateway
    "MITX_ONLINE_SUPPORT_EMAIL": "mitlearn-support@mit.edu",
    "SITE_NAME": "MITx Online",
    "USE_X_FORWARDED_HOST": "True",  # the gateway rewrites Host
}


# The queues the application routes tasks to. Routing is app code, so the names
# are part of the definition; what each worker is given is a binding.
CELERY_QUEUE_NAMES = ["celery", "hubspot_sync"]


class MitxonlineHostnames(BaseModel):
    """Public hosts the application is served from."""

    api: str
    frontend: str
    learn_api: str


class MitxonlineSizing(BaseModel):
    """Requests and limits per workload. The defaults are the deployed stacks'."""

    model_config = ConfigDict(extra="forbid")

    web: WorkloadResources
    # Sized on its own rather than inheriting the webapp's limit: two production
    # migrate runs on 2026-09-28 peaked at 2754MiB and 2766MiB working set, which
    # the webapp's 2000Mi would OOMKill, and the Deployment waits on this Job.
    pre_deploy: WorkloadResources = Field(
        default_factory=lambda: WorkloadResources(
            requests={"cpu": "250m", "memory": "3Gi"}, limits={"memory": "3Gi"}
        )
    )
    celery_beat: WorkloadResources = Field(
        default_factory=lambda: WorkloadResources(
            requests={"cpu": "10m", "memory": "384Mi"}, limits={"memory": "384Mi"}
        )
    )
    celery_queues: dict[str, WorkloadResources] = Field(
        validate_default=True,
        default_factory=lambda: {
            "celery": WorkloadResources(
                requests={"cpu": "100m", "memory": "2Gi"}, limits={"memory": "2Gi"}
            ),
            "hubspot_sync": WorkloadResources(
                requests={"cpu": "100m", "memory": "1Gi"}, limits={"memory": "1Gi"}
            ),
        },
    )

    @field_validator("celery_queues")
    @classmethod
    def _every_queue_once(
        cls, queues: dict[str, WorkloadResources]
    ) -> dict[str, WorkloadResources]:
        return validate_queue_sizing(queues, CELERY_QUEUE_NAMES)


class OpenedxLoginGate(BaseModel):
    """Where the Open edX LMS is served."""

    model_config = ConfigDict(extra="forbid")

    lms_host: str
    """The LMS's public host, e.g. ``courses.learn.mit.edu``."""
    lms_service_port: int = 8000


class MitxonlineBindings(BaseModel):
    """Everything about MITx Online that differs between environments."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    env_suffix: str
    hostnames: MitxonlineHostnames
    environment_variables: dict[str, Any]
    """This environment's values, applied over ``LOCAL_AND_DEPLOYED_ENV``. Must
    carry ``OPENEDX_API_BASE_URL``, which the routes read for a response header."""
    k8s_labels: dict[str, str]
    secret_names: list[str]
    optional_secret_names: list[str] = Field(default_factory=list)
    oidc_secret_name: str | None = None
    """A Secret in the namespace holding the gateway's OIDC client credentials,
    for clusters without Vault (``cluster.vault_auth_name`` unset). It stands in
    for Vault's ``sso/mitlearn``: the shared mit-learn Keycloak client, with the
    ``session.secret`` mit-learn's own routes use, since the prefixed routes
    read Learn's session cookie. It has to carry the plugin keys
    ``bridge.lib.constants.oidc_secret_data`` returns."""
    application_docker_tag: str | None = None
    application_image_digest: str | None = None
    application_version: str | None = None
    """The release the image was built for; labels the pods. The release
    pipeline sets it alongside the digest."""
    cluster: ClusterCapabilities
    min_replicas: int
    # The deployed stacks pull the published image; a cluster that serves the
    # app from its own registry names the repository here.
    image_repository: str = "mitodl/mitxonline-app"
    sizing: MitxonlineSizing
    granian_worker_startup_rss: int | None = None
    granian_reload: bool = False
    oidc_timeout: PositiveInt | None = None
    """Seconds the openid-connect plugin on MITx Online's own hosts (the login
    routes) waits on Keycloak; unset keeps the plugin's default (3)."""
    dev_shell: bool = False
    slack_channel: str | None = None
    celery_redis: OLApplicationK8sCeleryRedisConfig | None = None
    celery_topology: Literal["per-queue", "merged"] = "per-queue"
    """``merged`` runs one worker Deployment consuming every queue, for clusters
    where a Deployment per queue costs more than it tells a developer."""
    webapp_keda: OLApplicationK8sKedaWebappScalingConfig | None = None
    openedx_login_gate: OpenedxLoginGate | None = None
    """Set to sign learners in to MIT Learn when the Open edX login starts."""

    @model_validator(mode="after")
    def _gate_host_gets_the_learn_cookie(self) -> "MitxonlineBindings":
        # Browsers drop a cookie whose domain doesn't cover the host setting it.
        gate = self.openedx_login_gate
        if gate is None:
            return self
        domain = learn_session(self).cookie_domain
        if not gate.lms_host.endswith(domain):
            msg = (
                f"openedx_login_gate.lms_host {gate.lms_host!r} is not under {domain!r}"
            )
            raise ValueError(msg)
        return self


def environment_variables(bindings: MitxonlineBindings) -> dict[str, Any]:
    """Return the application's environment for these bindings.

    :param bindings: The environment being rendered for.
    :returns: ``LOCAL_AND_DEPLOYED_ENV`` under the bindings' values, with the k8s
        labels folded into ``OTEL_RESOURCE_ATTRIBUTES``.
    :rtype: dict[str, Any]
    """
    env_vars = {**LOCAL_AND_DEPLOYED_ENV, **bindings.environment_variables}
    # Unconditionally append k8s labels to OTEL_RESOURCE_ATTRIBUTES so all telemetry
    # carries organizational metadata regardless of stack environment.
    merge_otel_resource_attributes(env_vars, bindings.k8s_labels)
    return env_vars


def celery_worker_configs(
    topology: Literal["per-queue", "merged"],
    sizing: MitxonlineSizing,
) -> list[OLApplicationK8sCeleryWorkerConfig]:
    """Return the celery workers for a topology.

    :param topology: ``per-queue`` for one Deployment per queue, ``merged`` for
        one Deployment consuming all of them.
    :param sizing: What each queue's worker is given; a merged worker takes the
        requests and limits of the queue with the largest memory limit.
    :returns: Worker configs for ``OLApplicationK8sConfig.celery_worker_configs``.
    :rtype: list[OLApplicationK8sCeleryWorkerConfig]
    """
    return _celery_worker_configs(CELERY_QUEUE_NAMES, topology, sizing.celery_queues)


def _celery_beat_config(sizing: MitxonlineSizing) -> OLApplicationK8sCeleryBeatConfig:
    return OLApplicationK8sCeleryBeatConfig(
        resource_requests=sizing.celery_beat.requests,
        resource_limits=sizing.celery_beat.limits,
    )


def _dev_shell_config(*, dev_shell: bool) -> OLApplicationK8sDevShellConfig | None:
    # An unrouted, launch-on-request pod in the app image for developers to
    # run manage.py commands without being OOMKilled or scaled away. Created
    # at 0 replicas; scale it up to use it and back down when done.
    #   kubectl -n mitxonline scale deploy/mitxonline-dev-shell --replicas=1
    #   kubectl -n mitxonline exec -it deploy/mitxonline-dev-shell -- bash
    #   kubectl -n mitxonline scale deploy/mitxonline-dev-shell --replicas=0
    return OLApplicationK8sDevShellConfig() if dev_shell else None


def deployment_names(
    sizing: MitxonlineSizing,
    *,
    celery_topology: Literal["per-queue", "merged"],
    dev_shell: bool,
) -> list[str]:
    """Return the Deployments ``application_config`` has ``OLApplicationK8s`` create.

    Every one of them mounts the bindings' Secrets with ``envFrom``. The deployed
    program needs the names as VSO restart targets for the Secrets it creates
    before the bindings exist, since the bindings carry those Secrets' names.

    :param sizing: The bindings' ``sizing``.
    :param celery_topology: The bindings' ``celery_topology``.
    :param dev_shell: The bindings' ``dev_shell``.
    :returns: The names, as ``OLApplicationK8s.all_deployment_names`` lists them.
    :rtype: list[str]
    """
    return application_deployment_names(
        application_name=Services.mitxonline,
        celery_worker_configs=celery_worker_configs(celery_topology, sizing),
        celery_beat_config=_celery_beat_config(sizing),
        dev_shell_config=_dev_shell_config(dev_shell=dev_shell),
    )


def application_config(bindings: MitxonlineBindings) -> OLApplicationK8sConfig:
    """Return the ``OLApplicationK8s`` config for these bindings.

    :param bindings: The environment being rendered for.
    :returns: The config to hand to ``OLApplicationK8s``.
    :rtype: OLApplicationK8sConfig
    """
    cluster = bindings.cluster
    sizing = bindings.sizing
    return OLApplicationK8sConfig(
        project_root=Path(__file__).parent,
        application_config=environment_variables(bindings),
        application_name=Services.mitxonline,
        application_namespace=NAMESPACE,
        application_lb_service_name=WEBAPP_SERVICE_NAME,
        application_lb_service_port_name=WEBAPP_SERVICE_PORT_NAME,
        application_min_replicas=bindings.min_replicas,
        k8s_global_labels=bindings.k8s_labels,
        env_from_secret_names=bindings.secret_names,
        optional_env_from_secret_names=bindings.optional_secret_names,
        application_security_group_id=cluster.security_group_id,
        application_security_group_name=cluster.security_group_name,
        application_image_repository=bindings.image_repository,
        application_docker_tag=bindings.application_docker_tag,
        application_image_digest=bindings.application_image_digest,
        application_version=bindings.application_version,
        application_cmd_array=["uwsgi"],
        application_arg_array=["/tmp/uwsgi.ini"],  # noqa: S108
        granian_config=GranianConfig(
            # One worker, scaled with replicas, per the component defaults. Blocking
            # threads are pinned above the component's 8: over the 14 days to
            # 2026-09-17 the busiest pod peaked at 11.7 concurrently-busy threads
            # (during the 2026-09-16 edxapp Deployment replacement, with requests
            # stalled on edX) and 6.8 outside it (a 35-minute edX slowdown on
            # 2026-09-14, CPU under 0.13 cores per pod). p99 of the busiest pod was
            # 0.78. 16 covers both stalls. Backpressure takes the component default;
            # peak connections were 36 per pod.
            # See docs/plans/granian-configuration-overhaul.md
            blocking_threads=16,
            blocking_threads_idle_timeout=120,
            worker_startup_rss=bindings.granian_worker_startup_rss,
            # On the 2.7.x the image ships today the main process holds the listener,
            # so this only lets the old worker keep serving through the new one's
            # import instead of connections queueing. On 2.8.x each worker binds its
            # own socket after importing the app and the old one is stopped after this
            # interval regardless, so at one worker anything shorter than the import
            # refuses connections. Set ahead of the bump, since pyproject allows
            # granian<3 and a lockfile refresh alone moves it (mit-learn#4024 did).
            # 60s matches edxapp; the reserved worker_startup_rss covers the overlap.
            respawn_interval=60,
            enable_metrics=True,
            # Serve /static/* from Granian's Rust layer instead of the sidecar
            # (docs/plans/remove-nginx-sidecar.md, stage 5), same shape as
            # ocw_studio/xpro. STATIC_ROOT is /src/staticfiles, the same
            # emptyDir the collectstatic init container populates, and
            # STATIC_URL is Granian's default /static route.
            static_path_mounts=["/src/staticfiles"],
            static_path_expires=STATIC_ASSET_MAX_AGE_SECONDS,
            reload=bindings.granian_reload,
            reload_ignore_dirs=RELOAD_IGNORE_DIRS if bindings.granian_reload else [],
            # Every reload waits this long for a worker whose application threads
            # keep it from stopping, so it stays short.
            workers_kill_timeout=1 if bindings.granian_reload else None,
        ),
        slack_channel=bindings.slack_channel,
        vault_k8s_resource_auth_name=cluster.vault_auth_name,
        registry=cluster.registry,
        import_nginx_config=False,
        import_uwsgi_config=True,
        init_migrations=False,
        init_collectstatic=True,
        pre_deploy_commands=[
            # One shell, because the component runs each entry as its own
            # container in the same pod, i.e. concurrently. createcachetable
            # creates the table a fresh database lacks and is a no-op once it
            # exists.
            (
                "migrate",
                [
                    "bash",
                    "-c",
                    "python manage.py migrate --noinput"
                    " && python manage.py createcachetable",
                ],
            )
        ],
        pre_deploy_resource_requests=sizing.pre_deploy.requests,
        pre_deploy_resource_limits=sizing.pre_deploy.limits,
        celery_redis_config=bindings.celery_redis,
        celery_worker_configs=celery_worker_configs(bindings.celery_topology, sizing),
        celery_beat_config=_celery_beat_config(sizing),
        dev_shell_config=_dev_shell_config(dev_shell=bindings.dev_shell),
        resource_requests=sizing.web.requests,
        resource_limits=sizing.web.limits,
        # Memory is managed vertically by the component's webapp VPA, between the
        # declared limit above and the ceiling below. Horizontal scaling is KEDA-driven,
        # so hpa_scaling_metrics is unused -- the component builds a ScaledObject
        # instead of a native HPA when webapp_keda_config is set.
        webapp_vpa_max_allowed_memory=WEB_MEMORY_CEILING,
        webapp_keda_config=bindings.webapp_keda,
        manage_webapp_autoscaler=cluster.autoscalers,
        manage_celery_autoscalers=cluster.autoscalers,
        manage_webapp_memory_vpa=cluster.autoscalers,
        manage_pod_monitor=cluster.pod_monitors,
        webapp_ingress_config=cluster.webapp_ingress,
    )


def _oidc_credentials(
    bindings: MitxonlineBindings,
) -> OLApisixOIDCVaultCredentials | OLApisixOIDCSecretCredentials:
    return oidc_credentials(
        vault_auth_name=bindings.cluster.vault_auth_name,
        secret_name=bindings.oidc_secret_name,
        vault_path=LearnSession.vault_path,
    )


def _oidc_config(bindings: MitxonlineBindings, **settings: Any) -> OLApisixOIDCConfig:
    return OLApisixOIDCConfig(
        k8s_labels=bindings.k8s_labels,
        k8s_namespace=NAMESPACE,
        credentials=_oidc_credentials(bindings),
        oidc_session_absolute_timeout=60 * 20160,
        oidc_session_idling_timeout=0,
        oidc_session_rolling_timeout=0,
        oidc_use_session_secret=True,
        # ApisixRemoteUserOrgBackend reads auth_time from X-ID-Token so
        # reconcile_user_orgs can skip org data older than the session.
        oidc_set_id_token_header=True,
        **settings,
    )


def learn_session(bindings: MitxonlineBindings) -> LearnSession:
    """Return the MIT Learn session the /mitxonline/* routes share.

    :param bindings: The environment being rendered for.
    :returns: The shared session for the bound environment.
    :rtype: LearnSession
    """
    return LearnSession.for_host(bindings.env_suffix, bindings.hostnames.learn_api)


def direct_route_group(bindings: MitxonlineBindings) -> OLApisixOIDCRouteGroup:
    """Return where the routes on MITx Online's own hosts are served.

    :param bindings: The environment being rendered for.
    :returns: The route group for ``direct_oidc_config`` and its routes.
    :rtype: OLApisixOIDCRouteGroup
    """
    return OLApisixOIDCRouteGroup(
        hosts=[bindings.hostnames.api, bindings.hostnames.frontend],
        login_paths=["/login/*", "/admin/login/*", "/login*", "/login/oidc*"],
    )


def prefixed_route_group(bindings: MitxonlineBindings) -> OLApisixOIDCRouteGroup:
    """Return where the /mitxonline/* routes on MIT Learn's host are served.

    The post-logout landing is on the MIT Learn host because the prefixed path
    only exists there: api.<env>.mitxonline.mit.edu/mitxonline/logout/ is proxied
    through unrewritten and Django answers it with a 404.

    :param bindings: The environment being rendered for.
    :returns: The route group for ``prefixed_oidc_config`` and its routes.
    :rtype: OLApisixOIDCRouteGroup
    """
    return OLApisixOIDCRouteGroup(
        hosts=[bindings.hostnames.learn_api],
        path_prefix=API_PATH_PREFIX,
        login_paths=["/login/", "/login/oidc*", "/admin/login/*", "/login"],
    )


def direct_oidc_config(bindings: MitxonlineBindings) -> OLApisixOIDCConfig:
    """Return the OIDC settings for the routes on MITx Online's own hosts.

    :param bindings: The environment being rendered for.
    :returns: The config to hand to ``OLApisixOIDCResources``.
    :rtype: OLApisixOIDCConfig
    """
    route_group = direct_route_group(bindings)
    return _oidc_config(
        bindings,
        application_name="mitxonline-k8s-no-prefix",
        oidc_timeout=bindings.oidc_timeout,
        oidc_logout_path=route_group.logout_path,
        oidc_post_logout_redirect_uri=route_group.post_logout_uri,
        oidc_session_cookie_domain=bindings.hostnames.api.removeprefix("api"),
        # This is MITx Online's own login session, on its own parent domain --
        # distinct from the MIT Learn session the prefixed resources below read,
        # so it gets its own name rather than the shared one.  It needs an
        # explicit name for the same reason mit-learn does: the cookie domain
        # above means the Production cookie is also sent to
        # rc./ci.mitxonline.mit.edu, where a same-named cookie belonging to
        # another environment cannot be decrypted.
        oidc_session_cookie_name=apisix_oidc_session_cookie_name(
            "mitxonline",
            bindings.env_suffix,
        ),
    )


def prefixed_oidc_config(bindings: MitxonlineBindings) -> OLApisixOIDCConfig:
    """Return the OIDC settings for the /mitxonline/* routes on MIT Learn's host.

    These routes are what the MIT Learn frontend calls as
    NEXT_PUBLIC_MITX_ONLINE_BASE_URL.  Their "pass" plugins read the session
    mit-learn's login set and their "reqauth" route writes it, so everything
    about the session comes from ``learn_session``.

    :param bindings: The environment being rendered for.
    :returns: The config to hand to ``OLApisixOIDCResources``.
    :rtype: OLApisixOIDCConfig
    """
    return learn_session_oidc_config(
        learn_session(bindings),
        prefixed_route_group(bindings),
        application_name="mitxonline-k8s",
        k8s_labels=bindings.k8s_labels,
        k8s_namespace=NAMESPACE,
        credentials=_oidc_credentials(bindings),
        # See _oidc_config.
        set_id_token_header=True,
    )


def cors_allow_origins(bindings: MitxonlineBindings) -> list[str]:
    """Return the origins allowed to read either route group cross-origin.

    The same origins Django is given as ``CORS_ALLOWED_ORIGINS``: the gateway
    answers CORS preflights itself, so an origin missing here is blocked on
    every preflighted request whatever django-cors-headers allows.  The shared
    config is attached to routes on api.mitxonline.mit.edu, mitxonline.mit.edu
    *and* the /mitxonline/* paths on api.<env>.learn.mit.edu, so the list has to
    cover every frontend that calls any of them.

    :param bindings: The environment being rendered for.
    :returns: Origins for ``OLApisixSharedPluginsConfig.cors_allow_origins``.
    :rtype: list[str]
    """
    return [
        origin.strip()
        for origin in environment_variables(bindings)["CORS_ALLOWED_ORIGINS"].split(",")
        if origin.strip()
    ]


def shared_plugins(bindings: MitxonlineBindings) -> list[OLApisixPluginConfig]:
    """Return the plugins both route groups share, beyond the component defaults.

    :param bindings: The environment being rendered for.
    :returns: Plugins for ``OLApisixSharedPluginsConfig.plugins``.
    :rtype: list[OLApisixPluginConfig]
    """
    return [
        # 285 callbacks a day on mitxonline.mit.edu come back from Keycloak
        # with error=temporarily_unavailable instead of a code, and the
        # openid-connect plugin serves each one a 500.  Unlike the cookie
        # cleanup below, this is safe to attach here rather than per route
        # group: it derives its redirect target from the request URI and
        # its guard cookie is host-only, so neither depends on which parent
        # domain a group's session cookie was scoped to.  Ditto the
        # canonical-origin redirect it also carries, which is derived from
        # the request's own host.
        #
        # Both cookie names, because this config is also referenced by the
        # /mitxonline/* routes on MIT Learn's host, which log in under MIT
        # Learn's session.  Omitting either would divert every successful
        # login on the routes that use it.
        oidc_gateway_pre_function_plugin(
            session_cookie_names=[
                apisix_oidc_session_cookie_name("mitxonline", bindings.env_suffix),
                learn_session(bindings).cookie_name,
            ],
        ),
    ]


def _frame_ancestors_plugin(bindings: MitxonlineBindings) -> OLApisixPluginConfig:
    openedx_base_url = environment_variables(bindings)["OPENEDX_API_BASE_URL"]
    return OLApisixPluginConfig(
        name="response-rewrite",
        config={
            "headers": {
                "set": {
                    "Content-Security-Policy": f"frame-ancestors 'self' {openedx_base_url}"
                }
            }
        },
    )


def _uncached_hash_plugin() -> OLApisixPluginConfig:
    return OLApisixPluginConfig(
        name="response-rewrite",
        secretRef=None,
        config={"headers": {"set": {"Cache-Control": "private, no-cache"}}},
    )


def direct_route_configs(
    bindings: MitxonlineBindings,
    oidc: OLApisixOIDCResources,
    shared_plugin_config_name: str,
) -> list[OLApisixRouteConfig]:
    """Return the routes served from MITx Online's own hosts.

    :param bindings: The environment being rendered for.
    :param oidc: The OIDC resources built from ``direct_oidc_config``.
    :param shared_plugin_config_name: Name of the ApisixPluginConfig carrying
        ``shared_plugins``.
    :returns: Route configs for one ``OLApisixRoute``.
    :rtype: list[OLApisixRouteConfig]
    """
    route_group = direct_route_group(bindings)
    hosts = route_group.hosts
    frame_ancestors = _frame_ancestors_plugin(bindings)
    # Both OIDC resources moved off lua-resty-session's default "session" cookie
    # name, so every current user has a dead one in their browser.  The two route
    # groups need different deletions because a cookie's identity includes its
    # domain: the direct routes' cookie was scoped to the mitxonline parent domain,
    # while the prefixed routes' was host-only on MIT Learn's API host.  These are
    # attached per route group rather than to the shared plugin config because that
    # config is referenced from both groups, and a Domain=.mitxonline.mit.edu
    # deletion emitted from api.<env>.learn.mit.edu is simply rejected by the
    # browser.  Safe to delete once the old cookies have aged out of circulation.
    stale_session_cleanup = stale_session_cookie_cleanup_plugin(
        cookie_domains=[bindings.hostnames.api.removeprefix("api")],
    )
    # Ends the caller's current MITx Online gateway session, for
    # "switch-session" below.  Expiring a live cookie is the same operation as
    # evicting a dead one, so it reuses the cleanup helper with this group's
    # cookie name and domain; a deletion only lands on a matching (name,
    # domain, path).
    session_reset = stale_session_cookie_cleanup_plugin(
        cookie_domains=[bindings.hostnames.api.removeprefix("api")],
        stale_cookie_name=apisix_oidc_session_cookie_name(
            "mitxonline", bindings.env_suffix
        ),
    )
    return [
        *route_group.route_configs(
            oidc,
            shared_plugin_config_name=shared_plugin_config_name,
            extra_plugins=[frame_ancestors, stale_session_cleanup],
            **_WEBAPP_BACKEND,
        ),
        # Entry point for hand-offs from MIT Learn (hq#12763).  Learn's session
        # and this host's are separate cookies on separate parent domains, so a
        # browser can arrive here still carrying the session of whoever used it
        # before Learn's was replaced.  This drops that session and Django
        # redirects to `next`; "cart" is unauth_action="auth", so the follow-on
        # request runs a fresh login and comes back as whoever holds the
        # Keycloak SSO session now.
        #
        # No openid-connect plugin: it would validate, and possibly refresh, the
        # session this route exists to discard.  Django validates `next`; a
        # gateway-side redirect would make /switch-session//evil.example an open
        # redirect.
        OLApisixRouteConfig(
            route_name="switch-session",
            priority=20,
            hosts=hosts,
            paths=["/switch-session", "/switch-session/"],
            plugins=[frame_ancestors, session_reset],
            shared_plugin_config_name=shared_plugin_config_name,
            **_WEBAPP_BACKEND,
        ),
        OLApisixRouteConfig(
            route_name="cart",
            priority=20,
            hosts=hosts,
            paths=[
                "/cart/",
                "/cart",
                "/cart/*",
            ],
            plugins=[
                oidc.get_full_oidc_plugin_config(unauth_action="auth"),
                frame_ancestors,
                stale_session_cleanup,
            ],
            shared_plugin_config_name=shared_plugin_config_name,
            **_WEBAPP_BACKEND,
        ),
        # The `location` blocks that used to live in the nginx sidecar
        # (docs/plans/remove-nginx-sidecar.md, stage 5). nginx resolved
        # hash.txt against `root /src` with a `try_files` fallback to
        # /staticfiles, i.e. /src/static/hash.txt first; Granian's
        # static_path_mounts instead serves /src/staticfiles/hash.txt --
        # same content only if something copies it there.
        OLApisixRouteConfig(
            route_name="static-hash",
            priority=20,
            hosts=hosts,
            paths=["/static/hash.txt"],
            shared_plugin_config_name=shared_plugin_config_name,
            **_WEBAPP_BACKEND,
            plugins=[_uncached_hash_plugin()],
        ),
        # The sidecar answered this with a 204 (EFF Do Not Track convention
        # for "no policy published"). "passauth" above would otherwise proxy
        # it through to Django, which has no view for it -- kept as a mock so
        # a crawled path doesn't burn a Granian blocking thread on a 404.
        OLApisixRouteConfig(
            route_name="dnt-policy",
            priority=10,
            # Referenced no plugin config, unlike every sibling here, so
            # this path emitted no prometheus series and no OTLP span. `mocking`
            # short-circuits before the upstream but `prometheus` runs in the log
            # phase, so the shared config still records it -- and cors/gzip are
            # no-ops on an empty 204.
            shared_plugin_config_name=shared_plugin_config_name,
            hosts=hosts,
            paths=["/.well-known/dnt-policy.txt"],
            **_WEBAPP_BACKEND,
            plugins=[
                OLApisixPluginConfig(
                    name="mocking",
                    secretRef=None,
                    config={
                        "response_status": 204,
                        "response_example": "",
                        "content_type": "text/plain",
                        "with_mock_header": False,
                    },
                ),
            ],
        ),
    ]


def prefixed_route_configs(
    bindings: MitxonlineBindings,
    oidc: OLApisixOIDCResources,
    shared_plugin_config_name: str,
) -> list[OLApisixRouteConfig]:
    """Return the /mitxonline/* routes served from MIT Learn's API host.

    :param bindings: The environment being rendered for.
    :param oidc: The OIDC resources built from ``prefixed_oidc_config``.
    :param shared_plugin_config_name: Name of the ApisixPluginConfig carrying
        ``shared_plugins``.
    :returns: Route configs for one ``OLApisixRoute``.
    :rtype: list[OLApisixRouteConfig]
    """
    route_group = prefixed_route_group(bindings)
    hosts = route_group.hosts
    frame_ancestors = _frame_ancestors_plugin(bindings)
    stale_session_cleanup = stale_session_cookie_cleanup_plugin()
    strip_prefix = OLApisixPluginConfig(
        name="proxy-rewrite",
        config={
            "regex_uri": [
                f"/{API_PATH_PREFIX}/(.*)",
                "/$1",
            ],
        },
    )
    return [
        # The logout-redirect route sends the trailing-slash spelling onto this
        # group's own logout path.  It used to name the unprefixed
        # "/logout/oidc", which on this host is mit-learn's plugin, so a user
        # logging out of MITx Online landed on a mit-learn page and never
        # reached the Open edX logout fan-out their own logout view performs.
        *route_group.route_configs(
            oidc,
            shared_plugin_config_name=shared_plugin_config_name,
            rewrite_plugins=[strip_prefix],
            extra_plugins=[frame_ancestors, stale_session_cleanup],
            **_WEBAPP_BACKEND,
        ),
        # Static assets requested through this prefix (frontend references
        # like /mitxonline/static/...) rewrite through "passauth" the same way,
        # so hash.txt needs the same override here. No dnt-policy counterpart:
        # /.well-known/dnt-policy.txt is a root-relative convention no client
        # ever requests under a path prefix, so unlike hash.txt it was never
        # reachable through this resource even with the sidecar -- same
        # reasoning as mit_learn's /learn/*-prefixed resource. See
        # docs/plans/remove-nginx-sidecar.md.
        OLApisixRouteConfig(
            route_name="static-hash",
            priority=20,
            hosts=hosts,
            paths=[f"/{API_PATH_PREFIX}/static/hash.txt"],
            shared_plugin_config_name=shared_plugin_config_name,
            plugins=[strip_prefix, _uncached_hash_plugin()],
            **_WEBAPP_BACKEND,
        ),
    ]


# Every LMS login entry (/login, /register, /auth/idp_redirect/) passes through
# this path on its way to MITx Online, with or without a MITx Online session.
OPENEDX_LOGIN_PATH = "/auth/login/ol-oauth2/"


def openedx_login_gate_upstream_config(
    gate: OpenedxLoginGate, env_suffix: str, k8s_labels: dict[str, str]
) -> OLApisixExternalUpstreamConfig:
    """Return the gate's upstream: the LMS Service, by cluster DNS name.

    An ApisixRoute can only name Services in its own namespace, and the LMS runs
    in edxapp's.

    :param gate: Where the LMS is served.
    :param env_suffix: The stack environment suffix, shared with edxapp's stack.
    :param k8s_labels: Labels for the ApisixUpstream.
    :returns: The config for ``OLApisixExternalUpstream``.
    :rtype: OLApisixExternalUpstreamConfig
    """
    return OLApisixExternalUpstreamConfig(
        application_name="mitxonline-openedx-login-gate",
        resource_suffix="lms",
        k8s_labels=k8s_labels,
        k8s_namespace=NAMESPACE,
        external_hostname=edxapp_lms_service_host("mitxonline", env_suffix),
        scheme="http",
        port=gate.lms_service_port,
        # The LMS rejects any Host but its public one (DisallowedHost).
        pass_host="pass",  # noqa: S106 -- APISIX passHost mode, not a password
    )


def openedx_login_gate_route_configs(
    bindings: MitxonlineBindings,
    oidc: OLApisixOIDCResources,
    shared_plugin_config_name: str,
    upstream_name: str,
) -> list[OLApisixRouteConfig]:
    """Return the route that signs learners in to MIT Learn when the Open edX login starts.

    Without it, a learner who signs in on courseware gets MITx Online's session
    but not MIT Learn's, so learn-ai sees them as anonymous. With no MIT Learn
    session, the route runs mit-learn's Keycloak login (``oidc``, from
    ``prefixed_oidc_config``), then returns the learner to the same URL and the
    edX login carries on.

    Only browser page loads match. MITx Online's server-side replay of this login
    (``create_edx_auth_token``), ``fetch()``, iframes and browsers without Fetch
    Metadata go to the LMS's own route as before.

    :param bindings: The environment being rendered for. Renders nothing unless
        ``openedx_login_gate`` is set.
    :param oidc: The OIDC resources built from ``prefixed_oidc_config``.
    :param shared_plugin_config_name: Name of the ``shared_plugins`` ApisixPluginConfig.
    :param upstream_name: Name of the ApisixUpstream from
        ``openedx_login_gate_upstream_config``.
    :returns: Route configs for one ``OLApisixRoute``.
    :rtype: list[OLApisixRouteConfig]
    """
    gate = bindings.openedx_login_gate
    if gate is None:
        return []
    oidc_plugin = oidc.get_full_oidc_plugin_config(unauth_action="auth")
    # The LMS needs none of the learner's tokens.
    oidc_plugin["config"].update(
        set_access_token_header=False,
        set_id_token_header=False,
        set_userinfo_header=False,
    )
    return [
        OLApisixRouteConfig(
            route_name="openedx-login-gate",
            # Above the LMS's "/*" route (priority 0).
            priority=10,
            # The callback URI is built from Host, and Keycloak only accepts
            # the public one.
            hosts=[gate.lms_host],
            # Exact paths: on any other path the plugin would send Keycloak a
            # callback URI it doesn't accept.
            paths=[OPENEDX_LOGIN_PATH, f"{OPENEDX_LOGIN_PATH}.apisix/redirect"],
            exprs=[
                {
                    "subject": {"scope": "Header", "name": "Sec-Fetch-Mode"},
                    "op": "Equal",
                    "value": "navigate",
                },
                {
                    "subject": {"scope": "Header", "name": "Sec-Fetch-Dest"},
                    "op": "Equal",
                    "value": "document",
                },
            ],
            shared_plugin_config_name=shared_plugin_config_name,
            plugins=[oidc_plugin],
            upstream=upstream_name,
        ),
    ]
