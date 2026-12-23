# ruff: noqa: F841, E501, PLR0912, PLR0913, PLR0915
"""Kubernetes resources for the edxapp application."""

import hashlib
import json
import os
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, cast

import pulumi
import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import Config, Output, ResourceOptions, StackReference, export
from pulumi_aws import iam

from bridge.lib.constants import edxapp_lms_webapp_name
from bridge.lib.magic_numbers import ONE_MONTH_SECONDS
from bridge.settings.openedx.types import (
    EnvStage,
    OpenEdxDeploymentName,
    OpenEdxSupportedRelease,
)
from bridge.settings.openedx.version_matrix import OpenLearningOpenEdxDeployment
from ol_infrastructure.applications.edxapp.e2e_course_cleanup import (
    e2e_course_cleanup_jobs,
)
from ol_infrastructure.applications.edxapp.k8s_autoscaling import (
    build_cms_webapp_keda_config,
    build_lms_webapp_keda_config,
    create_celery_autoscaling_resources,
    create_cms_dubbing_celery_autoscaling,
    create_cms_export_celery_autoscaling,
    create_webapp_trigger_auth,
)
from ol_infrastructure.applications.edxapp.k8s_configmaps import (
    CMS_DUBBING_CELERY_QUEUE,
    CMS_EXPORT_CELERY_QUEUE,
    LMS_DEFAULT_WORKER_CELERY_QUEUES,
    browser_origins,
    create_k8s_configmaps,
    uses_cms_dubbing_queue,
    uses_cms_export_queue,
)
from ol_infrastructure.applications.edxapp.k8s_network_policies import (
    create_cms_celery_egress_policy,
)
from ol_infrastructure.applications.edxapp.k8s_secrets import create_k8s_secrets
from ol_infrastructure.applications.edxapp.meilisearch import (
    create_meilisearch_resources,
)
from ol_infrastructure.applications.edxapp.registration_gateway import (
    RegistrationTokenConfig,
    create_registration_consumer,
    registration_route_config,
)
from ol_infrastructure.applications.edxapp.typesense import create_typesense_resources
from ol_infrastructure.components.aws.cache import OLAmazonCache
from ol_infrastructure.components.aws.database import OLAmazonDB
from ol_infrastructure.components.aws.eks import (
    OLEKSTrustRole,
    OLEKSTrustRoleConfig,
    cluster_network_perimeter_policy_document,
)
from ol_infrastructure.components.services.apisix import (
    OLApisixPluginConfig,
    OLApisixRoute,
    OLApisixRouteConfig,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
    OLApisixUpstream,
    OLApisixUpstreamConfig,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.k8s import (
    ALERT_TIER_LABEL,
    GranianConfig,
    OLApplicationK8s,
    OLApplicationK8sConfig,
    OLApplicationK8sScheduledJobConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    cached_image_uri,
    check_cluster_namespace,
    default_psg_egress_args,
    ecr_image_uri,
    get_default_psg_ingress_args,
    irsa_service_account_annotations,
)
from ol_infrastructure.lib.azure_workload_identity import (
    azure_identity_env,
    azure_identity_token_mount,
    azure_identity_token_volume,
)
from ol_infrastructure.lib.k8s_vpa import make_vpa
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    Application,
    AWSBase,
    BusinessUnit,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    StackInfo,
    make_stack_reference,
)

# Long-running instructor tasks (grade reports, problem grade reports, certificate
# generation) are routed to edx.lms.core.high_mem via GRADES_DOWNLOAD_ROUTING_KEY. A
# 5k-learner problem grade report measured ~80 minutes of wall clock, so the high_mem
# worker gets a grace period comfortably longer than that. On SIGTERM celery performs a
# warm shutdown: it stops prefetching and finishes the task already in flight, and
# Kubernetes waits up to terminationGracePeriodSeconds for that to happen. Without this
# the pod is SIGKILLed after the 30s default and the report dies silently mid-run, which
# is what mitodl/hq#11978 was.
HIGH_MEM_CELERY_TERMINATION_GRACE_PERIOD_SECONDS = 4 * 60 * 60

# The default lms/cms queues carry shorter-but-not-instant tasks (bulk email, OLX
# course import/export, etc). The 30s Kubernetes default isn't enough for a warm
# shutdown to finish these, and both deployments also get scaled down by KEDA as queue
# depth drops -- not just rolled during a deploy -- so a busy worker can be deleted
# mid-task with only the default grace period. 10 minutes covers the common case
# without leaving a pod stuck Terminating for hours the way the high_mem grace period
# would if reused here.
DEFAULT_CELERY_TERMINATION_GRACE_PERIOD_SECONDS = 10 * 60

# cms-celery gets longer: its KEDA scale-down (see k8s_autoscaling.py) can remove a
# busy pod, and over the 7d to 2026-12-16 its longest tasks ran past 10 minutes
# (sync_canvas_due_dates_for_all_courses ~740s, update_search_index ~660s). A task
# killed at the grace limit waits out the broker's 4 hour visibility_timeout before
# it is redelivered. A warm shutdown exits as soon as running tasks finish, so an
# idle pod still stops at once.
CMS_CELERY_TERMINATION_GRACE_PERIOD_SECONDS = 15 * 60

# Longer than the 30 minute git export limit we will set through
# GIT_AUTO_EXPORT_TIME_LIMIT once every pod runs ol-openedx-git-auto-export
# 0.15.1 (the plugin default is 10 minutes). A shorter grace period would kill an
# export mid-run and leave its lock (the limit plus a minute) behind, which holds
# up the course's next exports.
CMS_EXPORT_CELERY_TERMINATION_GRACE_PERIOD_SECONDS = 35 * 60

# The CMS dubbing worker runs AI dubbing tasks (hq#14431), whose hard time
# limit is 60 minutes; a shorter grace period would SIGKILL a dub mid-TTS on every
# KEDA scale-down or deploy. 65 minutes lets the in-flight dub finish.
DUBBING_CELERY_TERMINATION_GRACE_PERIOD_SECONDS = 65 * 60

# Lifetimes of the Vault Secrets Operator's login. Vault revokes edxapp's database
# logins when that token expires, so a short TTL is an outage risk, not a safeguard.
# The operator renews a little over two thirds of the way through the TTL, which leaves
# about a week for it to be down. Shortly before the max it logs in again, fetches new
# database logins and restarts the edxapp deployments. The max matches the default
# lease of those logins (OLVaultDatabaseConfig.default_ttl).
EDXAPP_VAULT_TOKEN_TTL_SECONDS = ONE_MONTH_SECONDS
EDXAPP_VAULT_TOKEN_MAX_TTL_SECONDS = 3 * ONE_MONTH_SECONDS

# opentelemetry-instrument SDK configuration shared across every edxapp workload
# (LMS, CMS, all celery-family deployments).  These are process-environment
# variables consumed by the auto-instrumentation agent *before* Django loads any
# YAML config, so they must live in the container env, not in a Django settings
# file.
#
# Only the HTTP OTLP exporter is installed in the image (mitodl/lehrer#177);
# the SDK default "otlp" resolves to the gRPC exporter which is absent.
# Metrics/logs aren't part of this rollout but an unresolvable exporter aborts
# the entire SDK initialisation (traces included), so both are explicitly
# disabled.  OTEL_SERVICE_NAME is set per-workload below.
_OTEL_SDK_ENV: dict[str, str] = {
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://grafana-k8s-monitoring-alloy-receiver.grafana.svc.cluster.local:4318",
    "OTEL_TRACES_EXPORTER": "otlp_proto_http",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_LOGS_EXPORTER": "none",
    "OTEL_LOG_LEVEL": "info",
    # Explicit rather than relying on the SDK default being parentbased_always_on:
    # edxapp is upstream of everything it calls, so a head sample here would
    # discard whole traces. The Alloy tail sampler owns that (see lib/otel.py).
    "OTEL_TRACES_SAMPLER": "parentbased_always_on",
    # The old HTTP semconv makes opentelemetry-instrumentation-wsgi fall back to
    # wsgiref.util.request_uri() when RAW_URI/REQUEST_URI is absent, which
    # granian never sets. That latin-1 encodes PATH_INFO after Django has
    # replaced it in the shared environ with the UTF-8-decoded path, so any path
    # with a codepoint above U+00FF (learner usernames) 500s in the OTel
    # middleware. The stable semconv skips that fallback. "http/dup" still
    # emits the old attributes and still crashes.
    #
    # Costs: with no RAW_URI/REQUEST_URI, server spans carry http.route but no
    # url.path, so a trace can't be found by concrete path. The token also moves
    # the mysqlclient spans from net.peer.* to server.address/server.port.
    # Safe here only because edxapp exports no metrics: the RED dashboards and
    # alerts read the old-semconv http_server_duration_milliseconds.
    # https://github.com/open-telemetry/opentelemetry-python-contrib/issues/3237
    "OTEL_SEMCONV_STABILITY_OPT_IN": "http",
}


def _config_map_contents(
    config_map: kubernetes.core.v1.ConfigMap | Output[Any],
) -> Output[str]:
    """Serialize a ConfigMap's rendered data.

    `configmaps.interpolated` is an Output[ConfigMap] rather than a bare
    ConfigMap because its content depends on runtime lookups, so both shapes
    have to work here.
    """
    return (
        Output.from_input(config_map)
        .apply(lambda config_map_resource: config_map_resource.data)
        .apply(lambda data: json.dumps(data, sort_keys=True))
    )


def _pod_config_hash(
    config_maps: dict[str, kubernetes.core.v1.ConfigMap | Output[Any]],
) -> Output[str]:
    """Digest of every ConfigMap a pod mounts, keyed by ConfigMap name.

    An init container concatenates these into lms.env.yml/cms.env.yml once, at
    pod start, so their contents are only read at boot. Kubernetes rolls pods
    when the pod template changes and a ConfigMap referenced by name is not part
    of that template, which leaves a config-only change inert until something
    else happens to restart the pod. Annotating the pod template with this hash
    makes the template change whenever the config does.

    The returned Output deliberately carries no resource dependencies. These
    ConfigMaps have fixed names, so a data change replaces them delete-first,
    and Pulumi then replaces every resource with a recorded property dependency
    on them -- also delete-first. Left in place, that edge turns any config
    change into deleting every edxapp Deployment at once (2026-09-16, mitxonline
    LMS dropped from 27 pods to 3). Without it, the Deployment sees only a
    changed annotation and does a rolling update.
    """
    names = sorted(config_maps)
    config_hash = Output.all(
        *(_config_map_contents(config_maps[name]) for name in names)
    ).apply(
        lambda contents: hashlib.sha256(
            json.dumps(dict(zip(names, contents, strict=True)), sort_keys=True).encode()
        ).hexdigest()
    )
    return Output(
        set(),
        cast(Awaitable[str], config_hash.future()),
        config_hash.is_known(),
        config_hash.is_secret(),
    )


def create_k8s_resources(  # noqa: C901
    aws_config: AWSBase,
    cluster_stack: StackReference,
    edxapp_cache: OLAmazonCache,
    edxapp_config: Config,
    edxapp_db: OLAmazonDB,
    edxapp_iam_policy: aws.iam.Policy,
    mongodb_atlas_stack: StackReference,
    network_stack: StackReference,
    notes_stack: StackReference,
    stack_info: StackInfo,
    vault_config: Config,
    vault_policy: vault.Policy,
    edxapp_vault_secret: vault.generic.Secret,
    azure_openai_stack: StackReference | None = None,
    course_dubbing_mediaconvert: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create all Kubernetes resources for the edxapp LMS and CMS deployments."""
    env_name = f"{stack_info.env_prefix}-{stack_info.env_suffix}"
    # Also the LMS Service name mitxonline's Open edX login gate reaches.
    lms_webapp_deployment_name = edxapp_lms_webapp_name(
        stack_info.env_prefix, stack_info.env_suffix
    )
    cms_webapp_deployment_name = f"{env_name}-edxapp-cms-webapp"

    lms_celery_deployment_name = f"{env_name}-edxapp-lms-celery"
    lms_high_mem_celery_deployment_name = f"{env_name}-edxapp-lms-high-mem-celery"
    cms_celery_deployment_name = f"{env_name}-edxapp-cms-celery"
    cms_export_celery_deployment_name = f"{env_name}-edxapp-cms-export-celery"
    cms_dubbing_celery_deployment_name = f"{env_name}-edxapp-cms-dubbing-celery"
    lms_beat_deployment_name = f"{env_name}-edxapp-lms-beat"

    # All deployments that read the Vault secrets and need to restart when one changes.
    # Includes both OLApplicationK8s-managed webapps and hand-rolled celery/batch deployments.
    edxapp_restart_deployment_names = [
        "lms-edxapp-app",  # LMS webapp (OLApplicationK8s application_name="lms-edxapp")
        "cms-edxapp-app",  # CMS webapp (OLApplicationK8s application_name="cms-edxapp")
        lms_celery_deployment_name,
        lms_high_mem_celery_deployment_name,
        cms_celery_deployment_name,
        lms_beat_deployment_name,
        f"{env_name}-edxapp-lms-process-scheduled-emails",
    ]
    if uses_cms_export_queue(stack_info):
        edxapp_restart_deployment_names.append(cms_export_celery_deployment_name)
    if uses_cms_dubbing_queue(stack_info):
        edxapp_restart_deployment_names.append(cms_dubbing_celery_deployment_name)

    aws_account = aws.get_caller_identity()

    replicas_dict = edxapp_config.require_object("k8s_replicas")
    resources_dict = edxapp_config.require_object("k8s_resources")

    # Per-install Granian concurrency for the LMS and CMS webapps.
    #
    # Neither can take one value across every install: measured p99 concurrency
    # demand differs by orders of magnitude. mitxonline LMS needed 17.7
    # concurrently-busy blocking threads where mitx LMS needed 0.27. Over the 9 days
    # to 2026-09-04, mitxonline CMS peaked at 39.5 busy threads on its worst pod with
    # granian_blocking_queue 24 deep, where mitx CMS peaked at 1.24 with the queue
    # above zero in 6 of ~12,960 minutes. A single value is either unsafe for
    # mitxonline or wasteful for mitx. This file is shared by every install, so the
    # only place that distinction can live is per-stack config.
    #
    # Omitted (the default) means the pre-overhaul holding pins: 2 workers x 32
    # blocking threads, runtime-mode mt, runtime-threads 2 -- the values Granian
    # derived from backlog=128 before the overhaul. An install opts in by setting
    # edxapp:k8s_granian.{lms,cms} in its stack config; setting it to an empty
    # mapping opts in to the component defaults with no overrides.
    #
    # backpressure is pinned for LMS but not CMS. PR #5694 established that CMS's
    # 2026-08-26 saturation was the connection ceiling, not the thread pool: idle
    # APISIX keepalives consume backpressure while doing no work, so CMS takes
    # DEFAULT_WSGI_BACKPRESSURE and only its threads stay pinned.
    #
    # Installs at workers=1 also set respawn_interval and, in production,
    # worker_startup_rss. edxapp runs Granian 2.8.x, where a worker listens only after
    # importing the app and a planned respawn stops the old worker after
    # respawn_interval (default 3.5s) regardless, so at one worker a short interval
    # refuses connections until the import finishes. On 2026-09-17, mitxonline LMS
    # pods on warm nodes went Ready 18s after container start (the first probe). On a
    # node that had just pulled the image, a first start exceeded the 60s startup probe
    # and its restart still refused connections 24s in. 60s covers the restart case;
    # a respawn never runs on a node without the image. worker_startup_rss is the p95 container RSS
    # of pods 1-5 minutes old at one worker (mitxonline LMS 1075MiB over the first 80
    # minutes at workers=1; mitx and mitx-staging LMS and CMS 609-642MiB over 7 days),
    # rounded up. It reserves room for the replacement worker in the derived
    # --workers-max-rss. Not set in CI/QA, whose 2Gi limit cannot fit mitxonline
    # LMS's value and whose low traffic keeps the cap from tripping.
    #
    # See docs/plans/granian-configuration-overhaul.md stage 3.
    #
    # A request thread blocked on a call with no timeout keeps its worker from
    # stopping. Granian's respawn (_respawn_workers in granian/server/common.py,
    # v2.8.10), used by the RSS and failed-worker respawns below, starts the
    # replacement and then joins the old worker with --workers-kill-timeout as
    # the limit. Unset, that join never returns: the old worker keeps its memory
    # next to its replacement and the main loop stops handling respawns
    # (openedx/public-engineering#583). 600s matches the LMS APISIX route's read
    # timeout: APISIX has already dropped any client whose request runs longer,
    # so this cuts off nothing a client is still waiting for.
    GRANIAN_WORKERS_KILL_TIMEOUT_SECONDS = 600
    LMS_GRANIAN_HOLDING_PINS: dict[str, Any] = {
        "workers": 2,
        "runtime_mode": "mt",
        "runtime_threads": 2,
        "blocking_threads": 32,
        "backpressure": 64,
    }
    CMS_GRANIAN_HOLDING_PINS: dict[str, Any] = {
        "workers": 2,
        "runtime_mode": "mt",
        "runtime_threads": 2,
        "blocking_threads": 32,
    }
    # `is None` rather than a falsy check: an explicitly configured empty mapping
    # means "take the component defaults with no per-install overrides", which is a
    # real thing for a stack to want and is not the same request as omitting the key.
    # `or` would collapse the two and silently re-pin such a stack to the old values.
    _granian_overrides = edxapp_config.get_object("k8s_granian") or {}
    _lms_granian_override = _granian_overrides.get("lms")
    lms_granian_concurrency = (
        LMS_GRANIAN_HOLDING_PINS
        if _lms_granian_override is None
        else _lms_granian_override
    )
    _cms_granian_override = _granian_overrides.get("cms")
    cms_granian_concurrency = (
        CMS_GRANIAN_HOLDING_PINS
        if _cms_granian_override is None
        else _cms_granian_override
    )

    # Get various VPC / network configuration information
    data_vpc = network_stack.require_output("data_vpc")
    operations_vpc = network_stack.require_output("operations_vpc")
    edxapp_target_vpc = (
        edxapp_config.get("target_vpc") or f"{stack_info.env_prefix}_vpc"
    )
    edxapp_vpc = network_stack.require_output(edxapp_target_vpc)

    # For K8s deployments, edxapp uses the applications_vpc cluster
    # (not the target_vpc which is for EC2 deployments)
    cluster_vpc = network_stack.require_output(edxapp_config.require("k8s_vpc"))
    k8s_pod_subnet_cidrs = cluster_vpc["k8s_pod_subnet_cidrs"]

    # Verify that the namespace exists in the EKS cluster
    namespace = f"{stack_info.env_prefix}-openedx"
    cluster_stack.require_output("namespaces").apply(
        lambda ns: check_cluster_namespace(namespace, ns)
    )

    # Look up what what release to deploy for this stack
    release_info = OpenLearningOpenEdxDeployment.get_item(
        cast("OpenEdxDeploymentName", stack_info.env_prefix)
    )
    openedx_release = release_info.release_by_env(cast("EnvStage", stack_info.name))

    # Celery added --disable-prefetch in 5.6. release/ulmo pins Celery 5.5.3, whose
    # worker exits on the unknown option.
    celery_prefetch_args = (
        []
        if openedx_release == OpenEdxSupportedRelease.ulmo
        else ["--disable-prefetch"]
    )

    # The "--" stops opentelemetry-instrument's argparse from reading the wrapped
    # command's flags as its own. Without it, Python 3.11 (release/ulmo) treats
    # granian's --metrics as an ambiguous abbreviation of --metrics_exporter and
    # exits before granian starts. Python 3.12 does not, so master/verawood hid it.
    otel_wrapper = ["opentelemetry-instrument", "--"]

    # Environments that have retired their OpenSearch domain set
    # edxapp:elasticsearch_enabled to false. The stack reference has to be
    # skipped entirely, not just left unused, or the require_output below keeps
    # the destroyed opensearch stack alive as a dependency.
    if edxapp_config.get_bool("elasticsearch_enabled", default=True):
        opensearch_stack = make_stack_reference(
            projects.OPENSEARCH, f"{stack_info.env_prefix}.{stack_info.name}"
        )
        opensearch_hostname = opensearch_stack.require_output("cluster")["endpoint"]
    else:
        opensearch_hostname = None

    # Configure reusable global labels
    ou = BusinessUnit(edxapp_config.require("business_unit"))
    k8s_global_labels = K8sAppLabels(
        product=Product[edxapp_config.require("product")],
        service=Services.openedx,
        application=Application.openedx_platform,
        ou=ou,
        stack=stack_info,
        source_repository="https://github.com/openedx/openedx-platform",
    ).model_dump()

    # Create ConfigMap for Vector configuration
    vector_config_path = Path(__file__).parent / "files/vector/edxapp_tracking_log.yaml"
    with vector_config_path.open() as f:
        vector_config_content = f.read()

    vector_configmap = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-vector-config-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{env_name}-edxapp-vector-config",
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        data={
            "vector.yaml": vector_config_content,
        },
    )

    # We need to "guess" service account name here because there is a loop with
    # needing the service account name for the trust role, but needing the trustrole
    # for the annotations on the service account created by OLVaultK8SResources.
    edxapp_service_account_name = f"{stack_info.env_prefix}-edxapp-vault"

    # Instructor report downloads, course exports and openedx-learning media are
    # presigned S3 URLs that browsers use directly, so objects in these buckets
    # stay readable from outside the cluster's VPC. Nothing else the role can
    # do, including writes to these buckets, works from outside. Studio's
    # presigned video uploads would need s3:PutObject on VIDEO_UPLOAD_PIPELINE's
    # VEM_S3_BUCKET, which is not configured.
    edxapp_trust_role = OLEKSTrustRole(
        f"ol-{stack_info.env_prefix}-edxapp-trustrole-{stack_info.env_suffix}",
        role_config=OLEKSTrustRoleConfig(
            account_id=aws_account.account_id,
            cluster_name=f"applications-{stack_info.name}",
            cluster_identities=cluster_stack.require_output("cluster_identities"),
            description=f"Trust role for allowing the {env_name} edxapp "
            "application to access AWS resources",
            policy_operator="StringEquals",
            role_name=f"edxapp-trustrole-{env_name}",
            service_account_identifier=(
                f"system:serviceaccount:{namespace}:{edxapp_service_account_name}"
            ),
            network_perimeter_policy_document=cluster_network_perimeter_policy_document(
                cluster_stack,
                presigned_s3_object_arns=[
                    f"arn:aws:s3:::{env_name}-edxapp-{bucket}/*"
                    for bucket in ("storage", "grades", "courses")
                ],
            ),
            tags=aws_config.tags,
        ),
    )

    iam.RolePolicyAttachment(
        f"ol-{stack_info.env_prefix}-edxapp-trustrole-policy-attachment-{stack_info.env_suffix}",
        policy_arn=edxapp_iam_policy.arn,
        role=edxapp_trust_role.role.name,
    )

    # Only the Vault Secrets Operator logs in with this role, as this account.
    edxapp_k8s_vault_auth_backend_role = vault.kubernetes.AuthBackendRole(
        f"ol-{stack_info.env_prefix}-vault-k8s-auth-backend-role-{stack_info.env_suffix}",
        role_name=f"{stack_info.env_prefix}-edxapp",
        backend=cluster_stack.require_output("vault_auth_endpoint"),
        bound_service_account_names=[edxapp_service_account_name],
        bound_service_account_namespaces=[namespace],
        token_policies=[vault_policy.name],
        token_ttl=EDXAPP_VAULT_TOKEN_TTL_SECONDS,
        token_max_ttl=EDXAPP_VAULT_TOKEN_MAX_TTL_SECONDS,
    )

    # Setup all the bits and bobs needed to interact with vault from k8s
    vault_k8s_resources = OLVaultK8SResources(
        resource_config=OLVaultK8SResourcesConfig(
            application_name=f"{stack_info.env_prefix}-edxapp",
            namespace=namespace,
            labels=k8s_global_labels,
            annotations=irsa_service_account_annotations(edxapp_trust_role.role.arn),
            vault_address=vault_config.require("address"),
            vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
            vault_auth_role_name=edxapp_k8s_vault_auth_backend_role.role_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[edxapp_k8s_vault_auth_backend_role],
        ),
    )

    # The edxapp application in Kubernetes requires its own security group
    edxapp_k8s_app_security_group = aws.ec2.SecurityGroup(
        f"ol-{stack_info.env_prefix}-edxapp-k8s-app-security-group-{stack_info.env_suffix}",
        name_prefix=f"{env_name}",
        description="Security group for the edxapp application in Kubernetes",
        egress=default_psg_egress_args,
        ingress=get_default_psg_ingress_args(k8s_pod_subnet_cidrs=k8s_pod_subnet_cidrs),
        tags=aws_config.tags,
        vpc_id=cluster_vpc["id"],
    )
    export("edxapp_k8s_app_security_group_id", edxapp_k8s_app_security_group.id)

    # Tell EKS to hook all edxapp pods to the application security group.
    # The component creates its own SecurityGroupPolicies for LMS and CMS webapp pods;
    # this hand-rolled policy covers celery and lms-process-scheduled-emails pods.
    # Celery pods are selected via the label ol.mit.edu/edxapp-celery-sg=true, which
    # is added to pod template labels (not the immutable selector) so the SGP can
    # select them without altering existing Deployment selectors.
    edxapp_celery_sg_policy = kubernetes.apiextensions.CustomResource(
        f"ol-{stack_info.env_prefix}-edxapp-celery-sg-policy-{stack_info.env_suffix}",
        api_version="vpcresources.k8s.aws/v1beta1",
        kind="SecurityGroupPolicy",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{env_name}-edxapp-celery-sg-policy",
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec={
            "podSelector": {
                "matchLabels": {
                    "ol.mit.edu/edxapp-celery-sg": "true",
                }
            },
            "securityGroups": {"groupIds": [edxapp_k8s_app_security_group.id]},
        },
        opts=pulumi.ResourceOptions(depends_on=[edxapp_k8s_app_security_group]),
    )

    # Call out to other modules to create the k8s secrets and configmaps
    secrets = create_k8s_secrets(
        edxapp_cache=edxapp_cache,
        edxapp_config=edxapp_config,
        edxapp_db=edxapp_db,
        k8s_global_labels=k8s_global_labels,
        mongodb_atlas_stack=mongodb_atlas_stack,
        namespace=namespace,
        stack_info=stack_info,
        vault_k8s_resources=vault_k8s_resources,
        edxapp_vault_secret=edxapp_vault_secret,
        restart_deployment_names=edxapp_restart_deployment_names,
    )
    configmaps = create_k8s_configmaps(
        stack_info=stack_info,
        namespace=namespace,
        k8s_global_labels=k8s_global_labels,
        edxapp_config=edxapp_config,
        edxapp_cache=edxapp_cache,
        notes_stack=notes_stack,
        opensearch_hostname=opensearch_hostname,
        azure_openai_stack=azure_openai_stack,
        course_dubbing_mediaconvert=course_dubbing_mediaconvert,
    )

    openedx_data_pvc = kubernetes.core.v1.PersistentVolumeClaim(
        f"ol-{stack_info.env_prefix}-openedx-data-pvc-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{env_name}-openedx-data-pvc",
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec=kubernetes.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteMany"],
            storage_class_name="efs-sc",
            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                requests={"storage": "5Gi"}
            ),
        ),
        opts=pulumi.ResourceOptions(ignore_changes=["metadata.labels"]),
    )

    # Lookup environment vars needed for the deployment
    if "EDXAPP_DOCKER_IMAGE_DIGEST" not in os.environ:
        msg = "Environment variable EDXAPP_DOCKER_IMAGE_DIGEST is not set. "
        raise OSError(msg)
    EDXAPP_DOCKER_IMAGE_DIGEST = os.environ["EDXAPP_DOCKER_IMAGE_DIGEST"]

    OPENEDX_RELEASE = os.environ.get("OPENEDX_RELEASE", "master")

    ############################################
    # Shared container and volume definitions
    ############################################

    # Init container that ensures the export_course_repos directory exists.
    # Volume mounts are injected by the OLApplicationK8s component via extra_volume_mounts.
    export_course_repos_init_container = kubernetes.core.v1.ContainerArgs(
        name="export-course-repos-mkdir",
        image=cached_image_uri("busybox:1.35"),
        command=["/bin/sh", "-c", "mkdir -p /openedx/data/export_course_repos"],
    )

    # Azure OpenAI workload identity federation, mitxonline only. Every LMS and CMS
    # workload including the CronJobs runs under vault_k8s_resources.service_account_name
    # (see edxapp_service_account_name above), which is the single subject the federated
    # credential in infrastructure/azure/openai trusts.
    #
    # AZURE_CLIENT_ID and AZURE_TENANT_ID also appear as Django settings in the
    # 18-azure-openai config source; the copies here are what DefaultAzureCredential
    # itself reads out of the process environment, with no application code involved.
    azure_identity_volumes = (
        [azure_identity_token_volume()] if azure_openai_stack else []
    )
    azure_identity_volume_mounts = (
        [azure_identity_token_mount()] if azure_openai_stack else []
    )
    azure_identity_config: dict[str, Any] = (
        azure_identity_env(azure_openai_stack, "mitxonline")
        if azure_openai_stack
        else {}
    )
    azure_identity_env_vars = [
        kubernetes.core.v1.EnvVarArgs(name=name, value=value)
        for name, value in azure_identity_config.items()
    ]

    # Common volume mounts for main application containers (both webapp and celery).
    # These are injected by the component into all containers via extra_volume_mounts.
    common_extra_volume_mounts = [
        *azure_identity_volume_mounts,
        kubernetes.core.v1.VolumeMountArgs(
            name="edxapp-config",
            mount_path="/openedx/config",
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name="openedx-data",
            mount_path="/openedx/data",
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name="openedx-logs",
            mount_path="/openedx/data/logs",
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name="openedx-media",
            mount_path="/openedx/media/",
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name=configmaps.waffle_flags_yaml_config_name,
            mount_path="/openedx/config/waffle-flags.yaml",
            sub_path="waffle-flags.yaml",
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name=secrets.git_export_ssh_key_secret_name,
            mount_path="/openedx/.ssh/id_rsa",
            sub_path="private_key",
            read_only=True,
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name=configmaps.ssh_known_hosts_config_name,
            mount_path="/etc/ssh/ssh_known_hosts",
            sub_path="known_hosts",
            read_only=True,
        ),
        # Settings entrypoint that DJANGO_SETTINGS_MODULE points at instead of
        # <service>.envs.production -- see the comment on the settings_override
        # ConfigMap in k8s_configmaps.py. Mounted at both service paths because the
        # module is identical for each (its `from ..production import *` is relative),
        # and the extra file is inert in the service it does not belong to. subPath so
        # it lands alongside the image's existing envs/mitol/{assets,i18n}.py rather
        # than replacing that directory. Appended rather than inserted so the rendered
        # volumeMounts list stays index-stable for existing entries.
        kubernetes.core.v1.VolumeMountArgs(
            name=configmaps.settings_override_config_name,
            mount_path="/openedx/edx-platform/lms/envs/mitol/production.py",
            sub_path="production.py",
            read_only=True,
        ),
        kubernetes.core.v1.VolumeMountArgs(
            name=configmaps.settings_override_config_name,
            mount_path="/openedx/edx-platform/cms/envs/mitol/production.py",
            sub_path="production.py",
            read_only=True,
        ),
    ]

    # The Vector log-shipping sidecar mounts differ per service (lms vs cms log paths).
    def _make_vector_sidecar(service: str) -> kubernetes.core.v1.ContainerArgs:
        return kubernetes.core.v1.ContainerArgs(
            name="vector",
            image=cached_image_uri("timberio/vector:0.34.1-alpine"),
            security_context=kubernetes.core.v1.SecurityContextArgs(
                run_as_group=0,
                run_as_user=0,
            ),
            env=[
                kubernetes.core.v1.EnvVarArgs(
                    name="ENVIRONMENT",
                    value=stack_info.env_prefix,
                ),
                kubernetes.core.v1.EnvVarArgs(
                    name="TIER",
                    value=stack_info.env_suffix,
                ),
            ],
            ports=[
                kubernetes.core.v1.ContainerPortArgs(
                    name="vector-metrics",
                    container_port=9598,
                    protocol="TCP",
                ),
            ],
            # The 96Mi/128Mi rightsizing in #4731 was measured against the
            # low-volume Open edX deployments and is too tight for the busy ones:
            # residential-production mitx-openedx pegs at 127.8Mi against the 128Mi
            # ceiling and has been OOMKilled repeatedly, and mitxonline-openedx peaks
            # at ~180Mi (it has only escaped so far because that cluster still runs
            # the pre-#4731 512Mi limit and would start OOMing on its next rollout).
            # Vector's memory is driven by tracking-log throughput, which varies by
            # an order of magnitude across deployments, so the limit is sized for the
            # busiest one. The request stays well under the old 512Mi -- request is
            # what drives bin-packing and cost, so most of the rightsizing saving is
            # kept while the limit provides burst headroom instead of a hard kill.
            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                requests={"cpu": "10m", "memory": "192Mi"},
                limits={"memory": "512Mi"},
            ),
            volume_mounts=[
                kubernetes.core.v1.VolumeMountArgs(
                    name="openedx-logs",
                    mount_path=f"/opt/data/{service}/logs",
                    read_only=True,
                ),
                kubernetes.core.v1.VolumeMountArgs(
                    name="vector-config",
                    mount_path="/etc/vector",
                    read_only=True,
                ),
            ],
            args=["--config", "/etc/vector/vector.yaml"],
        )

    # PodMonitor for Vector sidecar metrics — separate from the OLApplicationK8s-managed
    # PodMonitor that covers the granian metrics port. Selects Open edX pods in the
    # namespace via the shared service label; relabeling below keeps only Vector targets.
    vector_pod_monitor_name = f"{env_name}-edxapp-vector-monitor"
    kubernetes.apiextensions.CustomResource(
        f"ol-{stack_info.env_prefix}-edxapp-vector-pod-monitor-{stack_info.env_suffix}",
        api_version="monitoring.coreos.com/v1",
        kind="PodMonitor",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=vector_pod_monitor_name,
            namespace=namespace,
            labels=k8s_global_labels,
        ),
        spec={
            "selector": {
                "matchLabels": {
                    "ol.mit.edu/service": k8s_global_labels.get(
                        "ol.mit.edu/service", "openedx"
                    ),
                }
            },
            "podMetricsEndpoints": [
                {
                    "port": "vector-metrics",
                    "path": "/metrics",
                    "scheme": "http",
                    "interval": "60s",
                    "relabelings": [
                        {
                            "sourceLabels": ["__meta_kubernetes_pod_container_name"],
                            "action": "keep",
                            "regex": "vector",
                        }
                    ],
                    # The histogram buckets were ~29k prod series with no reader;
                    # the vector_edxapp_tracking alerts only use counters.
                    "metricRelabelings": [
                        {
                            "sourceLabels": ["__name__"],
                            "action": "drop",
                            "regex": "vector_.*_bucket",
                        }
                    ],
                }
            ],
            "namespaceSelector": {"matchNames": [namespace]},
        },
        opts=pulumi.ResourceOptions(depends_on=[vector_configmap]),
    )

    pod_security_context = kubernetes.core.v1.PodSecurityContextArgs(
        run_as_user=1000,
        run_as_group=1000,
        fs_group=1000,
    )

    log_level = edxapp_config.get("log_level") or "warn"

    ############################################
    # Webapp KEDA TriggerAuthentication
    # Must be created before OLApplicationK8s instances so the name is known.
    ############################################
    webapp_trigger_auth, trigger_auth_name = create_webapp_trigger_auth(
        env_name=env_name,
        namespace=namespace,
        k8s_global_labels=k8s_global_labels,
        stack_info=stack_info,
        vault_k8s_resources=vault_k8s_resources,
    )

    lms_webapp_keda_config = build_lms_webapp_keda_config(
        trigger_auth_name=trigger_auth_name,
        stack_info=stack_info,
        edxapp_config=edxapp_config,
    )
    cms_webapp_keda_config = build_cms_webapp_keda_config(
        trigger_auth_name=trigger_auth_name,
        stack_info=stack_info,
        edxapp_config=edxapp_config,
    )

    # Periodic full sweep of the course search index.
    #
    # Enabling FEATURES["ENABLE_COURSEWARE_INDEX"] only starts INCREMENTAL indexing:
    # the course_published signal enqueues update_search_index per publish. A course
    # that is never republished is never indexed, and an index lost to a rebuilt
    # Typesense PVC, a deleted collection, or a new environment does not repair
    # itself. This sweep is the backstop for all of those.
    #
    # --active, not --all: reindex_course's --all path calls query_yes_no(), which is
    # a bare input() loop, so it raises EOFError with no TTY. --active skips the
    # prompt and scopes to courses that have started and have not ended -- the right
    # working set for a recurring run. --warning drops per-block INFO logging.
    #
    # Only scheduled where indexing is on, since otherwise there is no engine being
    # fed and the sweep would just be an expensive no-op.
    courseware_reindex_jobs = []
    if edxapp_config.get_bool("enable_courseware_index"):
        courseware_reindex_jobs.append(
            OLApplicationK8sScheduledJobConfig(
                name="reindex-courses",
                schedule=edxapp_config.get("courseware_reindex_schedule")
                or "30 7 * * 0",
                command=[
                    "python",
                    "manage.py",
                    "cms",
                    "reindex_course",
                    "--active",
                    "--warning",
                ],
                # Tracks the CMS celery worker by default: the sweep walks the
                # modulestore in process rather than fanning out to celery, so it
                # wants comparable headroom. Memory grows with every course the
                # sweep visits and is never released, so a large catalog needs its
                # own override (mitxonline Production: ~5.2Gi at start plus ~1Mi
                # per course across ~4,300 courses).
                resource_requests={
                    "cpu": resources_dict["celery"]["cms"]["cpu_request"],
                    "memory": edxapp_config.get("courseware_reindex_memory_request")
                    or resources_dict["celery"]["cms"]["memory_request"],
                },
                resource_limits={
                    "memory": edxapp_config.get("courseware_reindex_memory_limit")
                    or resources_dict["celery"]["cms"]["memory_limit"],
                },
                # No active_deadline_seconds: runtime scales with the size of the
                # course catalog, and a wrong guess converts a slow sweep into a
                # recurring failure.
            )
        )

    # Daily deletion of the courses the end-to-end test job creates, on a stage
    # that sets edxapp:e2e_course_cleanup (mitxonline QA). Same CMS-image pod as
    # the reindex sweep, and the CMS celery sizing that sweep uses by default
    # (its courseware_reindex_memory_* overrides don't apply here).
    e2e_cleanup_jobs = e2e_course_cleanup_jobs(
        edxapp_config,
        resource_requests={
            "cpu": resources_dict["celery"]["cms"]["cpu_request"],
            "memory": resources_dict["celery"]["cms"]["memory_request"],
        },
        resource_limits={"memory": resources_dict["celery"]["cms"]["memory_limit"]},
    )

    ############################################
    # lms deployment resources
    ############################################
    lms_edxapp_config_sources = {
        secrets.db_creds_secret_name: secrets.db_creds,
        secrets.db_connections_secret_name: secrets.db_connections,
        secrets.mongo_db_creds_secret_name: secrets.mongo_db_creds,
        secrets.general_secrets_name: secrets.general,
        secrets.forum_secret_name: secrets.forum,
        secrets.learn_ai_canvas_syllabus_token_secret_name: secrets.learn_ai_canvas_syllabus_token,
        configmaps.general_config_name: configmaps.general,
        configmaps.interpolated_config_name: configmaps.interpolated,
        configmaps.lms_general_config_name: configmaps.lms_general,
        configmaps.lms_interpolated_config_name: configmaps.lms_interpolated,
    }
    if secrets.xqueue:
        lms_edxapp_config_sources[secrets.xqueue_secret_name] = secrets.xqueue
    if secrets.lms_oauth:
        lms_edxapp_config_sources[secrets.lms_oauth_secret_name] = secrets.lms_oauth
    if secrets.translations_providers:
        lms_edxapp_config_sources[secrets.translations_providers_secret_name] = (
            secrets.translations_providers
        )
    if secrets.webhook_tokens:
        lms_edxapp_config_sources[secrets.webhook_tokens_secret_name] = (
            secrets.webhook_tokens
        )
    if secrets.typesense:
        lms_edxapp_config_sources[secrets.typesense_secret_name] = secrets.typesense
    lms_edxapp_secret_names = [
        secrets.db_creds_secret_name,
        secrets.db_connections_secret_name,
        secrets.mongo_db_creds_secret_name,
        secrets.general_secrets_name,
        secrets.forum_secret_name,
        secrets.learn_ai_canvas_syllabus_token_secret_name,
        secrets.git_export_ssh_key_secret_name,
    ]
    if secrets.xqueue:
        lms_edxapp_secret_names.append(secrets.xqueue_secret_name)
    if secrets.lms_oauth:
        lms_edxapp_secret_names.append(secrets.lms_oauth_secret_name)
    if secrets.translations_providers:
        lms_edxapp_secret_names.append(secrets.translations_providers_secret_name)
    if secrets.webhook_tokens:
        lms_edxapp_secret_names.append(secrets.webhook_tokens_secret_name)
    if secrets.typesense:
        lms_edxapp_secret_names.append(secrets.typesense_secret_name)
    if configmaps.azure_openai:
        lms_edxapp_config_sources[configmaps.azure_openai_config_name] = (
            configmaps.azure_openai
        )
    lms_edxapp_config_maps: dict[str, kubernetes.core.v1.ConfigMap | Output[Any]] = {
        configmaps.general_config_name: configmaps.general,
        configmaps.interpolated_config_name: configmaps.interpolated,
        configmaps.lms_general_config_name: configmaps.lms_general,
        configmaps.lms_interpolated_config_name: configmaps.lms_interpolated,
        # Volume only -- deliberately absent from lms_edxapp_config_sources, which the
        # init container cats into lms.env.yml. This is a Python module, not config.
        configmaps.settings_override_config_name: configmaps.settings_override,
    }
    if configmaps.azure_openai and configmaps.azure_openai_config_name:
        lms_edxapp_config_maps[configmaps.azure_openai_config_name] = (
            configmaps.azure_openai
        )
    lms_edxapp_configmap_names = list(lms_edxapp_config_maps)
    lms_config_hash = _pod_config_hash(
        {
            **lms_edxapp_config_maps,
            configmaps.ssh_known_hosts_config_name: configmaps.ssh_known_hosts,
            f"{env_name}-edxapp-vector-config": vector_configmap,
        }
    )
    lms_config_hash_annotations = {"ol.mit.edu/config-hash": lms_config_hash}

    lms_edxapp_volumes = [
        kubernetes.core.v1.VolumeArgs(
            name=secret_name,
            secret=kubernetes.core.v1.SecretVolumeSourceArgs(
                secret_name=secret_name,
                default_mode=0o600
                if secret_name == secrets.git_export_ssh_key_secret_name
                else None,
            ),
        )
        for secret_name in lms_edxapp_secret_names
    ]
    lms_edxapp_volumes.extend(
        [
            kubernetes.core.v1.VolumeArgs(
                name=configmap_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmap_name
                ),
            )
            for configmap_name in lms_edxapp_configmap_names
        ]
    )
    lms_edxapp_volumes.extend(
        [
            kubernetes.core.v1.VolumeArgs(
                name="edxapp-config",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-data",
                persistent_volume_claim=kubernetes.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                    claim_name=openedx_data_pvc.metadata.name
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-logs",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-media",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name=configmaps.waffle_flags_yaml_config_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmaps.waffle_flags_yaml_config_name,
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name=configmaps.ssh_known_hosts_config_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmaps.ssh_known_hosts_config_name,
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="vector-config",
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=f"{env_name}-edxapp-vector-config",
                ),
            ),
        ]
    )
    lms_edxapp_volumes.extend(azure_identity_volumes)

    # Mounts injected into init containers only: the config source paths that
    # the config-aggregator uses to concatenate config YAMLs.
    lms_edxapp_init_volume_mounts = [
        kubernetes.core.v1.VolumeMountArgs(
            name=source_name,
            mount_path=f"/openedx/config-sources/{source_name}",
            read_only=True,
        )
        for source_name in lms_edxapp_config_sources
    ]

    # Config aggregator for LMS: concatenates all config sources into lms.env.yml.
    # All mounts come via extra_volume_mounts + extra_init_volume_mounts injection.
    lms_config_aggregator_init_container = kubernetes.core.v1.ContainerArgs(
        name="config-aggregator",
        image=cached_image_uri("busybox:1.35"),
        command=["/bin/sh", "-c"],
        args=["cat /openedx/config-sources/*/*.yaml > /openedx/config/lms.env.yml"],
    )

    lms_app = OLApplicationK8s(
        OLApplicationK8sConfig(
            application_name="lms-edxapp",
            application_namespace=namespace,
            application_image_repository="mitodl/edxapp",
            application_image_digest=EDXAPP_DOCKER_IMAGE_DIGEST,
            registry="ecr",
            application_config={
                "SERVICE_VARIANT": "lms",
                "DJANGO_SETTINGS_MODULE": "lms.envs.mitol.production",
                "OTEL_SERVICE_NAME": f"{env_name}-edxapp-lms",
                **_OTEL_SDK_ENV,
                **azure_identity_config,
            },
            application_lb_service_name=lms_webapp_deployment_name,
            application_lb_service_port_name="http",
            application_port=8000,
            application_min_replicas=replicas_dict["webapp"]["lms"]["min"],
            application_max_replicas=replicas_dict["webapp"]["lms"]["max"],
            application_security_group_name=pulumi.Output.from_input(
                f"{stack_info.env_prefix}-edxapp-lms-{stack_info.env_suffix}"
            ),
            application_security_group_id=edxapp_k8s_app_security_group.id,
            application_service_account_name=vault_k8s_resources.service_account_name,
            vault_k8s_resource_auth_name=vault_k8s_resources.auth_name,
            k8s_global_labels=k8s_global_labels,
            env_from_secret_names=[],
            project_root=Path(__file__).parent,
            import_nginx_config=False,
            import_uwsgi_config=False,
            init_migrations=False,
            init_collectstatic=False,
            # Requires opentelemetry-instrument (from opentelemetry-distro) to be
            # installed in the image -- see mitodl/lehrer#177. Do not deploy this
            # ahead of that PR's image, or granian fails to start (missing
            # executable).
            command_prefix=otel_wrapper,
            granian_config=GranianConfig(
                application_module="lms.wsgi:application",
                port=8000,
                no_ws=True,
                # Concurrency is per-install; see lms_granian_concurrency above.
                **lms_granian_concurrency,
                respawn_failed_workers=True,
                workers_kill_timeout=GRANIAN_WORKERS_KILL_TIMEOUT_SECONDS,
                backlog=128,
                static_path_mounts=["/openedx/staticfiles"],
                log_level=log_level,
                limit_workers_max_rss=True,
            ),
            probe_configs={
                # TCP rather than HTTP so a saturated Granian worker pool
                # cannot fail liveness and trigger a restart that removes
                # capacity from an already overloaded service. Readiness stays
                # on HTTP, and keeps the Host header because it still reaches
                # Django's ALLOWED_HOSTS check. See default_probe_configs in
                # components/services/k8s.py.
                "liveness_probe": kubernetes.core.v1.ProbeArgs(
                    tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(port=8000),
                    initial_delay_seconds=30,
                    period_seconds=30,
                    failure_threshold=3,
                    timeout_seconds=3,
                ),
                "readiness_probe": kubernetes.core.v1.ProbeArgs(
                    http_get=kubernetes.core.v1.HTTPGetActionArgs(
                        path="/heartbeat",
                        port=8000,
                        http_headers=[
                            kubernetes.core.v1.HTTPHeaderArgs(
                                name="Host",
                                value=edxapp_config.require_object("domains")["lms"],
                            ),
                        ],
                    ),
                    initial_delay_seconds=15,
                    period_seconds=15,
                    # Matches default_probe_configs: readiness shares the Granian
                    # connection budget with user traffic and its failure is
                    # correlated across replicas, so a fast eviction empties the
                    # EndpointSlice instead of shedding load. Kept in step with
                    # the component default -- see components/services/k8s.py.
                    failure_threshold=6,
                    timeout_seconds=5,
                ),
                "startup_probe": kubernetes.core.v1.ProbeArgs(
                    http_get=kubernetes.core.v1.HTTPGetActionArgs(
                        path="/heartbeat",
                        port=8000,
                        http_headers=[
                            kubernetes.core.v1.HTTPHeaderArgs(
                                name="Host",
                                value=edxapp_config.require_object("domains")["lms"],
                            ),
                        ],
                    ),
                    initial_delay_seconds=10,
                    period_seconds=10,
                    failure_threshold=6,
                    success_threshold=1,
                    timeout_seconds=5,
                ),
            },
            resource_requests={
                "cpu": resources_dict["webapp"]["lms"]["cpu_request"],
                "memory": resources_dict["webapp"]["lms"]["memory_request"],
            },
            resource_limits={
                "memory": resources_dict["webapp"]["lms"]["memory_limit"],
            },
            # 256Mi preserves the bounds of the hand-rolled lms-webapp-vpa this
            # replaces, so the VPA can size pods down as well as up. An install that
            # sets worker_startup_rss raises it with
            # k8s_resources.webapp.lms.vpa_min_allowed_memory: --workers-max-rss is
            # derived from the declared limit, and the VPA scales the limit with the
            # request (RequestsAndLimits). A pod admitted below the declared limit has
            # no room for the respawn overlap the startup reservation is for.
            webapp_vpa_min_allowed_memory=resources_dict["webapp"]["lms"].get(
                "vpa_min_allowed_memory", "256Mi"
            ),
            webapp_vpa_max_allowed_memory="4Gi",
            pod_security_context=pod_security_context,
            extra_volumes=lms_edxapp_volumes,
            extra_volume_mounts=common_extra_volume_mounts,
            extra_init_volume_mounts=lms_edxapp_init_volume_mounts,
            config_hash_inputs={"edxapp-config": lms_config_hash},
            extra_init_containers=[
                export_course_repos_init_container,
                lms_config_aggregator_init_container,
            ],
            extra_sidecar_containers=[_make_vector_sidecar("lms")],
            pre_deploy_commands=[
                (
                    "lms-migrate",
                    ["python", "manage.py", "lms", "migrate", "--noinput"],
                ),
                # The migrate above passes no `--database`, so it targets only the
                # `default` connection. StudentModuleHistoryExtendedRouter sends the
                # StudentModuleHistoryExtended model to the `student_module_history`
                # connection instead (the edxapp_csmh schema), and blocks every other
                # model's migrations there -- so csmh needs its own explicit migrate.
                #
                # Without this, csmh silently stops receiving migrations: every
                # deployment sat at 0002 while `default` had advanced to 0003, so
                # csmh kept both of 0003's superseded indexes on student_module_id
                # and never gained the `student_module_idx` that replaces them. Two
                # of those stale duplicates went corrupt (errno 1712), which broke
                # the staff Submission History view and made StudentModule deletion
                # throw, until they were rebuilt by hand on 2026-08-05.
                #
                # Deliberately LMS-only even though Studio also installs the app,
                # loads the router, and has the connection (cms/envs/common.py lists
                # `lms.djangoapps.coursewarehistoryextended` among apps "imported by
                # other apps"). The LMS and CMS pre-deploy Jobs run concurrently, so
                # migrating csmh from both would race two processes against the same
                # schema. The LMS is the single owner.
                (
                    "lms-migrate-csmh",
                    [
                        "python",
                        "manage.py",
                        "lms",
                        "migrate",
                        "coursewarehistoryextended",
                        "--noinput",
                        "--database=student_module_history",
                    ],
                ),
                (
                    "lms-waffleflag",
                    [
                        "python",
                        "set_waffle_flags.py",
                        "/openedx/config/waffle-flags.yaml",
                    ],
                ),
            ],
            webapp_keda_config=lms_webapp_keda_config,
            webapp_deployment_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-lms-deployment-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
            webapp_service_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-lms-service-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
            webapp_keda_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-lms-scaledobject-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
        ),
        opts=ResourceOptions(
            depends_on=[
                *[v for v in lms_edxapp_config_sources.values() if v is not None],
                vector_configmap,
                webapp_trigger_auth,
            ]
        ),
    )

    ############################################
    # cms deployment resources
    ############################################
    cms_edxapp_config_sources = {
        secrets.db_creds_secret_name: secrets.db_creds,
        secrets.db_connections_secret_name: secrets.db_connections,
        secrets.mongo_db_creds_secret_name: secrets.mongo_db_creds,
        secrets.general_secrets_name: secrets.general,
        secrets.forum_secret_name: secrets.forum,
        configmaps.general_config_name: configmaps.general,
        configmaps.interpolated_config_name: configmaps.interpolated,
        secrets.cms_oauth_secret_name: secrets.cms_oauth,
        configmaps.cms_general_config_name: configmaps.cms_general,
        configmaps.cms_interpolated_config_name: configmaps.cms_interpolated,
    }
    if secrets.xqueue:
        cms_edxapp_config_sources[secrets.xqueue_secret_name] = secrets.xqueue
    if secrets.translations_providers:
        cms_edxapp_config_sources[secrets.translations_providers_secret_name] = (
            secrets.translations_providers
        )
    if secrets.webhook_tokens:
        cms_edxapp_config_sources[secrets.webhook_tokens_secret_name] = (
            secrets.webhook_tokens
        )
    if secrets.meilisearch:
        cms_edxapp_config_sources[secrets.meilisearch_secret_name] = secrets.meilisearch
    if secrets.typesense:
        cms_edxapp_config_sources[secrets.typesense_secret_name] = secrets.typesense
    cms_edxapp_secret_names = [
        secrets.db_creds_secret_name,
        secrets.db_connections_secret_name,
        secrets.mongo_db_creds_secret_name,
        secrets.general_secrets_name,
        secrets.forum_secret_name,
        secrets.learn_ai_canvas_syllabus_token_secret_name,
        secrets.git_export_ssh_key_secret_name,
        secrets.cms_oauth_secret_name,
    ]
    if secrets.xqueue:
        cms_edxapp_secret_names.append(secrets.xqueue_secret_name)
    if secrets.translations_providers:
        cms_edxapp_secret_names.append(secrets.translations_providers_secret_name)
    if secrets.webhook_tokens:
        cms_edxapp_secret_names.append(secrets.webhook_tokens_secret_name)
    if secrets.meilisearch:
        cms_edxapp_secret_names.append(secrets.meilisearch_secret_name)
    if secrets.typesense:
        cms_edxapp_secret_names.append(secrets.typesense_secret_name)
    if configmaps.azure_openai:
        cms_edxapp_config_sources[configmaps.azure_openai_config_name] = (
            configmaps.azure_openai
        )
    cms_edxapp_config_maps: dict[str, kubernetes.core.v1.ConfigMap | Output[Any]] = {
        configmaps.general_config_name: configmaps.general,
        configmaps.interpolated_config_name: configmaps.interpolated,
        configmaps.cms_general_config_name: configmaps.cms_general,
        configmaps.cms_interpolated_config_name: configmaps.cms_interpolated,
        # Volume only -- see the note on lms_edxapp_config_maps.
        configmaps.settings_override_config_name: configmaps.settings_override,
    }
    if configmaps.azure_openai and configmaps.azure_openai_config_name:
        cms_edxapp_config_maps[configmaps.azure_openai_config_name] = (
            configmaps.azure_openai
        )
    cms_edxapp_configmap_names = list(cms_edxapp_config_maps)
    cms_config_hash = _pod_config_hash(
        {
            **cms_edxapp_config_maps,
            configmaps.ssh_known_hosts_config_name: configmaps.ssh_known_hosts,
            f"{env_name}-edxapp-vector-config": vector_configmap,
        }
    )
    cms_config_hash_annotations = {"ol.mit.edu/config-hash": cms_config_hash}

    cms_edxapp_volumes = [
        kubernetes.core.v1.VolumeArgs(
            name=secret_name,
            secret=kubernetes.core.v1.SecretVolumeSourceArgs(
                secret_name=secret_name,
                default_mode=0o600
                if secret_name == secrets.git_export_ssh_key_secret_name
                else None,
            ),
        )
        for secret_name in cms_edxapp_secret_names
    ]
    cms_edxapp_volumes.extend(
        [
            kubernetes.core.v1.VolumeArgs(
                name=configmap_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmap_name
                ),
            )
            for configmap_name in cms_edxapp_configmap_names
        ]
    )
    cms_edxapp_volumes.extend(
        [
            kubernetes.core.v1.VolumeArgs(
                name="edxapp-config",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-data",
                persistent_volume_claim=kubernetes.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                    claim_name=openedx_data_pvc.metadata.name
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-logs",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="openedx-media",
                empty_dir=kubernetes.core.v1.EmptyDirVolumeSourceArgs(),
            ),
            kubernetes.core.v1.VolumeArgs(
                name=configmaps.waffle_flags_yaml_config_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmaps.waffle_flags_yaml_config_name,
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name=configmaps.ssh_known_hosts_config_name,
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=configmaps.ssh_known_hosts_config_name,
                ),
            ),
            kubernetes.core.v1.VolumeArgs(
                name="vector-config",
                config_map=kubernetes.core.v1.ConfigMapVolumeSourceArgs(
                    name=f"{env_name}-edxapp-vector-config",
                ),
            ),
        ]
    )
    cms_edxapp_volumes.extend(azure_identity_volumes)

    cms_edxapp_init_volume_mounts = [
        kubernetes.core.v1.VolumeMountArgs(
            name=source_name,
            mount_path=f"/openedx/config-sources/{source_name}",
            read_only=True,
        )
        for source_name in cms_edxapp_config_sources
    ]

    cms_config_aggregator_init_container = kubernetes.core.v1.ContainerArgs(
        name="config-aggregator",
        image=cached_image_uri("busybox:1.35"),
        command=["/bin/sh", "-c"],
        args=["cat /openedx/config-sources/*/*.yaml > /openedx/config/cms.env.yml"],
    )

    cms_app = OLApplicationK8s(
        OLApplicationK8sConfig(
            application_name="cms-edxapp",
            application_namespace=namespace,
            application_image_repository="mitodl/edxapp",
            application_image_digest=EDXAPP_DOCKER_IMAGE_DIGEST,
            registry="ecr",
            application_config={
                "SERVICE_VARIANT": "cms",
                "DJANGO_SETTINGS_MODULE": "cms.envs.mitol.production",
                "OTEL_SERVICE_NAME": f"{env_name}-edxapp-cms",
                **_OTEL_SDK_ENV,
                **azure_identity_config,
            },
            application_lb_service_name=cms_webapp_deployment_name,
            application_lb_service_port_name="http",
            application_port=8000,
            application_min_replicas=replicas_dict["webapp"]["cms"]["min"],
            application_max_replicas=replicas_dict["webapp"]["cms"]["max"],
            application_security_group_name=pulumi.Output.from_input(
                f"{stack_info.env_prefix}-edxapp-cms-{stack_info.env_suffix}"
            ),
            application_security_group_id=edxapp_k8s_app_security_group.id,
            application_service_account_name=vault_k8s_resources.service_account_name,
            vault_k8s_resource_auth_name=vault_k8s_resources.auth_name,
            k8s_global_labels=k8s_global_labels,
            env_from_secret_names=[],
            project_root=Path(__file__).parent,
            import_nginx_config=False,
            import_uwsgi_config=False,
            init_migrations=False,
            init_collectstatic=False,
            # Requires opentelemetry-instrument (from opentelemetry-distro) to be
            # installed in the image -- see mitodl/lehrer#177. Do not deploy this
            # ahead of that PR's image, or granian fails to start (missing
            # executable).
            command_prefix=otel_wrapper,
            granian_config=GranianConfig(
                application_module="cms.wsgi:application",
                port=8000,
                no_ws=True,
                # Concurrency is per-install; see cms_granian_concurrency above.
                # The holding pins it defaults to are mitxonline's: that install has
                # real thread demand (39.5 concurrently-busy blocking threads on its
                # worst pod, granian_blocking_queue 24 deep, 9d to 2026-09-04) and
                # retuning it needs its own rollout window -- see
                # tk-mitxonline-cms-needs-a-saturation-aware-scaling. mitx and
                # mitx-staging opt out, having run the component defaults since
                # 2026-08-24 with zero restarts and zero RSS respawns.
                **cms_granian_concurrency,
                respawn_failed_workers=True,
                workers_kill_timeout=GRANIAN_WORKERS_KILL_TIMEOUT_SECONDS,
                backlog=128,
                static_path_mounts=["/openedx/staticfiles"],
                log_level=log_level,
                limit_workers_max_rss=True,
            ),
            probe_configs={
                # TCP rather than HTTP so a saturated Granian worker pool
                # cannot fail liveness and trigger a restart that removes
                # capacity from an already overloaded service. Readiness stays
                # on HTTP, and keeps the Host header because it still reaches
                # Django's ALLOWED_HOSTS check. See default_probe_configs in
                # components/services/k8s.py.
                "liveness_probe": kubernetes.core.v1.ProbeArgs(
                    tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(port=8000),
                    initial_delay_seconds=30,
                    period_seconds=30,
                    failure_threshold=3,
                    timeout_seconds=3,
                ),
                "readiness_probe": kubernetes.core.v1.ProbeArgs(
                    http_get=kubernetes.core.v1.HTTPGetActionArgs(
                        path="/heartbeat",
                        port=8000,
                        http_headers=[
                            kubernetes.core.v1.HTTPHeaderArgs(
                                name="Host",
                                value=edxapp_config.require_object("domains")["studio"],
                            ),
                        ],
                    ),
                    initial_delay_seconds=15,
                    period_seconds=15,
                    # Matches default_probe_configs: readiness shares the Granian
                    # connection budget with user traffic and its failure is
                    # correlated across replicas, so a fast eviction empties the
                    # EndpointSlice instead of shedding load. Kept in step with
                    # the component default -- see components/services/k8s.py.
                    failure_threshold=6,
                    timeout_seconds=5,
                ),
                "startup_probe": kubernetes.core.v1.ProbeArgs(
                    http_get=kubernetes.core.v1.HTTPGetActionArgs(
                        path="/heartbeat",
                        port=8000,
                        http_headers=[
                            kubernetes.core.v1.HTTPHeaderArgs(
                                name="Host",
                                value=edxapp_config.require_object("domains")["studio"],
                            ),
                        ],
                    ),
                    initial_delay_seconds=10,
                    period_seconds=10,
                    failure_threshold=6,
                    success_threshold=1,
                    timeout_seconds=5,
                ),
            },
            resource_requests={
                "cpu": resources_dict["webapp"]["cms"]["cpu_request"],
                "memory": resources_dict["webapp"]["cms"]["memory_request"],
            },
            resource_limits={
                "memory": resources_dict["webapp"]["cms"]["memory_limit"],
            },
            # Same default and per-install override as the LMS config above.
            webapp_vpa_min_allowed_memory=resources_dict["webapp"]["cms"].get(
                "vpa_min_allowed_memory", "256Mi"
            ),
            webapp_vpa_max_allowed_memory="4Gi",
            pod_security_context=pod_security_context,
            extra_volumes=cms_edxapp_volumes,
            extra_volume_mounts=common_extra_volume_mounts,
            extra_init_volume_mounts=cms_edxapp_init_volume_mounts,
            config_hash_inputs={"edxapp-config": cms_config_hash},
            extra_init_containers=[
                export_course_repos_init_container,
                cms_config_aggregator_init_container,
            ],
            extra_sidecar_containers=[_make_vector_sidecar("cms")],
            pre_deploy_commands=[
                (
                    "cms-migrate",
                    ["python", "manage.py", "cms", "migrate", "--noinput"],
                ),
            ],
            scheduled_jobs=[*courseware_reindex_jobs, *e2e_cleanup_jobs],
            webapp_keda_config=cms_webapp_keda_config,
            webapp_deployment_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-cms-deployment-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
            webapp_service_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-cms-service-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
            webapp_keda_aliases=[
                pulumi.Alias(
                    name=f"ol-{stack_info.env_prefix}-edxapp-cms-scaledobject-{stack_info.env_suffix}",
                    parent=pulumi.ROOT_STACK_RESOURCE,
                )
            ],
        ),
        opts=ResourceOptions(
            depends_on=[
                *[v for v in cms_edxapp_config_sources.values() if v is not None],
                vector_configmap,
                webapp_trigger_auth,
                lms_app,  # CMS migration waits for LMS to be fully deployed
            ]
        ),
    )

    ############################################
    # Hand-rolled celery deployments
    # The celery command format (--app=, --hostname, --exclude-queues) is
    # incompatible with OLApplicationK8sCeleryWorkerConfig. These remain
    # as hand-rolled deployments and are scaled via external KEDA ScaledObjects.
    ############################################

    celery_volume_mounts = common_extra_volume_mounts

    # A stuck or restarting worker delays tasks and does not take the site down, so
    # none of these pods page. The tier goes on each Deployment's metadata and pod
    # template only: the selectors are immutable, and nothing reads a tier from the
    # ScaledObjects that share the *_labels dicts.
    celery_alert_tier_label = {ALERT_TIER_LABEL: str(AlertTier.notify)}

    # Selector labels must match the existing Deployment's spec.selector (immutable).
    # The old SGP label (pod-security-group) is kept in the selector; the new
    # edxapp-celery-sg label is added only to the pod template so the
    # edxapp_celery_sg_policy SGP can select celery pods without altering the selector.
    lms_celery_selector_labels = k8s_global_labels | {
        "ol.mit.edu/component": "edxapp-lms-celery",
        "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
    }
    lms_celery_labels = lms_celery_selector_labels | {
        "ol.mit.edu/edxapp-celery-sg": "true",
    }
    lms_celery_deployment = kubernetes.apps.v1.Deployment(
        f"ol-{stack_info.env_prefix}-edxapp-lms-celery-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{lms_celery_deployment_name}",
            namespace=namespace,
            labels=lms_celery_labels | celery_alert_tier_label,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=lms_celery_selector_labels
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=lms_celery_labels | celery_alert_tier_label,
                    annotations=lms_config_hash_annotations,
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    termination_grace_period_seconds=DEFAULT_CELERY_TERMINATION_GRACE_PERIOD_SECONDS,
                    affinity=kubernetes.core.v1.AffinityArgs(
                        pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                            preferred_during_scheduling_ignored_during_execution=[
                                kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                    weight=100,
                                    pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                        label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                            match_labels=lms_celery_selector_labels,
                                        ),
                                        topology_key="kubernetes.io/hostname",
                                    ),
                                ),
                            ]
                        )
                    ),
                    service_account_name=vault_k8s_resources.service_account_name,
                    security_context=pod_security_context,
                    volumes=lms_edxapp_volumes,
                    init_containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="export-course-repos-mkdir",
                            image=cached_image_uri("busybox:1.35"),
                            command=[
                                "/bin/sh",
                                "-c",
                                "mkdir -p /openedx/data/export_course_repos",
                            ],
                            volume_mounts=[
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="openedx-data",
                                    mount_path="/openedx/data",
                                ),
                            ],
                        ),
                        kubernetes.core.v1.ContainerArgs(
                            name="config-aggregator",
                            image=cached_image_uri("busybox:1.35"),
                            command=["/bin/sh", "-c"],
                            args=[
                                "cat /openedx/config-sources/*/*.yaml > /openedx/config/lms.env.yml"
                            ],
                            volume_mounts=[
                                *lms_edxapp_init_volume_mounts,
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="edxapp-config",
                                    mount_path="/openedx/config",
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="lms-edxapp",
                            image=ecr_image_uri(
                                f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                            ),
                            command=["opentelemetry-instrument", "celery"],
                            args=[
                                "--app=lms.celery",
                                "worker",
                                "-E",
                                # Every worker that starts declares a
                                # celeryev.<uuid> queue for gossip and relies on the
                                # broker to reclaim it. kombu's Redis transport never
                                # does: Channel.close() only deletes queues in
                                # _fanout_queues, which _queue_bind populates only for
                                # FANOUT exchanges, and celery declares celeryev as a
                                # TOPIC exchange. The queue and its binding survive
                                # even a clean shutdown, and the exchange copies every
                                # event into the orphan forever. Monitoring is
                                # unaffected: -E above still emits events, and leek's
                                # revoke goes over pidbox, not gossip.
                                "--without-gossip",
                                "--loglevel=info",
                                "--hostname=edx.lms.core.default.%h",
                                "--max-tasks-per-child",
                                "100",
                                # edx.lms.core.high_mem is deliberately absent: it is
                                # served by the dedicated high-mem deployment below so
                                # that long instructor-task reports are not killed by
                                # the scale-down churn this deployment experiences.
                                f"--queues={','.join(LMS_DEFAULT_WORKER_CELERY_QUEUES)}",
                                "--exclude-queues=edx.cms.core.default",
                                "--concurrency=2",
                                "--prefetch-multiplier=1",
                                *celery_prefetch_args,
                            ],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="SERVICE_VARIANT", value="lms"
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="DJANGO_SETTINGS_MODULE",
                                    value="lms.envs.mitol.production",
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OTEL_SERVICE_NAME",
                                    value=f"{env_name}-edxapp-lms-celery",
                                ),
                                *[
                                    kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                    for k, v in _OTEL_SDK_ENV.items()
                                ],
                                *azure_identity_env_vars,
                            ],
                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                requests={
                                    "cpu": resources_dict["celery"]["lms"][
                                        "cpu_request"
                                    ],
                                    "memory": resources_dict["celery"]["lms"][
                                        "memory_request"
                                    ],
                                },
                                limits={
                                    "memory": resources_dict["celery"]["lms"][
                                        "memory_limit"
                                    ],
                                },
                            ),
                            volume_mounts=celery_volume_mounts,
                        )
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[v for v in lms_edxapp_config_sources.values() if v is not None]
        ),
    )

    ############################################
    # Dedicated LMS high_mem celery deployment
    #
    # Serves only edx.lms.core.high_mem, which is where edx-platform routes the
    # long-running instructor tasks (calculate_grades_csv,
    # calculate_problem_grade_report, calculate_problem_responses_csv,
    # generate_certificates) via GRADES_DOWNLOAD_ROUTING_KEY -> HIGH_MEM_QUEUE.
    #
    # These previously ran on the shared LMS worker above, which is scaled by KEDA on
    # the depth of edx.lms.core.default. Every scale-down of that unrelated queue --
    # several a day -- deleted pods with only the default 30s grace period, killing
    # in-flight reports partway through and leaving the instructor dashboard showing
    # them as perpetually in progress (mitodl/hq#11978).
    #
    # The isolation here is what makes a multi-hour report survivable:
    #   * its own queue, so shared-worker churn cannot touch it
    #   * a grace period longer than the job, so celery's warm shutdown can finish the
    #     task in flight instead of being SIGKILLed
    #   * do-not-disrupt / safe-to-evict=false, so node consolidation leaves it alone
    #   * concurrency 1 and max-tasks-per-child 1, so one report has the pod to itself
    #     and its RSS is returned to the OS afterwards rather than accumulating
    ############################################
    # Fall back to the shared LMS celery sizing when a stack has not been given
    # explicit high_mem values, so this deployment works on every stack unmodified.
    high_mem_resources = resources_dict["celery"].get(
        "lms_high_mem", resources_dict["celery"]["lms"]
    )
    lms_high_mem_celery_selector_labels = k8s_global_labels | {
        "ol.mit.edu/component": "edxapp-lms-high-mem-celery",
        "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
    }
    lms_high_mem_celery_labels = lms_high_mem_celery_selector_labels | {
        "ol.mit.edu/edxapp-celery-sg": "true",
    }
    lms_high_mem_celery_deployment = kubernetes.apps.v1.Deployment(
        f"ol-{stack_info.env_prefix}-edxapp-lms-high-mem-celery-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=lms_high_mem_celery_deployment_name,
            namespace=namespace,
            labels=lms_high_mem_celery_labels | celery_alert_tier_label,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=lms_high_mem_celery_selector_labels
            ),
            # Surge rather than drain-first. The old pod can sit in Terminating for the
            # whole grace period below while it finishes an in-flight report, so
            # deleting it before scheduling the replacement would leave
            # edx.lms.core.high_mem with no consumer for hours during a rollout. Two
            # generations briefly overlapping is harmless here: each pod runs a single
            # task at a time and they pull distinct messages off the queue.
            strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
                type="RollingUpdate",
                rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                    max_surge=1,
                    max_unavailable=0,
                ),
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=lms_high_mem_celery_labels | celery_alert_tier_label,
                    annotations={
                        # Keep Karpenter and the cluster autoscaler from reclaiming the
                        # node underneath a running report.
                        "karpenter.sh/do-not-disrupt": "true",
                        "cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
                        **lms_config_hash_annotations,
                    },
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    termination_grace_period_seconds=HIGH_MEM_CELERY_TERMINATION_GRACE_PERIOD_SECONDS,
                    affinity=kubernetes.core.v1.AffinityArgs(
                        pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                            preferred_during_scheduling_ignored_during_execution=[
                                kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                    weight=100,
                                    pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                        label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                            match_labels=lms_high_mem_celery_selector_labels,
                                        ),
                                        topology_key="kubernetes.io/hostname",
                                    ),
                                ),
                            ]
                        )
                    ),
                    service_account_name=vault_k8s_resources.service_account_name,
                    security_context=pod_security_context,
                    volumes=lms_edxapp_volumes,
                    init_containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="export-course-repos-mkdir",
                            image=cached_image_uri("busybox:1.35"),
                            command=[
                                "/bin/sh",
                                "-c",
                                "mkdir -p /openedx/data/export_course_repos",
                            ],
                            volume_mounts=[
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="openedx-data",
                                    mount_path="/openedx/data",
                                ),
                            ],
                        ),
                        kubernetes.core.v1.ContainerArgs(
                            name="config-aggregator",
                            image=cached_image_uri("busybox:1.35"),
                            command=["/bin/sh", "-c"],
                            args=[
                                "cat /openedx/config-sources/*/*.yaml > /openedx/config/lms.env.yml"
                            ],
                            volume_mounts=[
                                *lms_edxapp_init_volume_mounts,
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="edxapp-config",
                                    mount_path="/openedx/config",
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="lms-edxapp",
                            image=ecr_image_uri(
                                f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                            ),
                            command=["opentelemetry-instrument", "celery"],
                            args=[
                                "--app=lms.celery",
                                "worker",
                                "-E",
                                # See the note on the default LMS celery worker
                                # above: on a Redis broker, gossip's per-worker
                                # celeryev.<uuid> queue is never reclaimed.
                                "--without-gossip",
                                "--loglevel=info",
                                "--hostname=edx.lms.core.high_mem.%h",
                                # One report per process, then recycle, so a report's
                                # peak RSS is never carried into the next one.
                                "--max-tasks-per-child",
                                "1",
                                "--queues=edx.lms.core.high_mem",
                                "--exclude-queues=edx.cms.core.default",
                                "--concurrency=1",
                                "--prefetch-multiplier=1",
                                *celery_prefetch_args,
                            ],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="SERVICE_VARIANT", value="lms"
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="DJANGO_SETTINGS_MODULE",
                                    value="lms.envs.mitol.production",
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OTEL_SERVICE_NAME",
                                    value=f"{env_name}-edxapp-lms-high-mem-celery",
                                ),
                                *[
                                    kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                    for k, v in _OTEL_SDK_ENV.items()
                                ],
                                *azure_identity_env_vars,
                            ],
                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                requests={
                                    "cpu": high_mem_resources["cpu_request"],
                                    "memory": high_mem_resources["memory_request"],
                                    # instructor_task's TemporaryFileReportMixin spills
                                    # report rows to /tmp, which is the container's
                                    # writable layer (node disk). Declare it so a large
                                    # report cannot trigger node disk-pressure eviction.
                                    "ephemeral-storage": high_mem_resources.get(
                                        "ephemeral_storage_request", "2Gi"
                                    ),
                                },
                                limits={
                                    "memory": high_mem_resources["memory_limit"],
                                    "ephemeral-storage": high_mem_resources.get(
                                        "ephemeral_storage_limit", "8Gi"
                                    ),
                                },
                            ),
                            volume_mounts=celery_volume_mounts,
                        )
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[v for v in lms_edxapp_config_sources.values() if v is not None]
        ),
    )

    # No PodDisruptionBudget here, deliberately. The obvious one -- minAvailable: 1 --
    # is undrainable: this deployment idles at a single replica, so a budget requiring
    # one available pod leaves disruptionsAllowed at 0 permanently. Node drains use the
    # Eviction API, which *does* honour PDBs (unlike the rolling-update path above), so
    # every eviction would be rejected and `kubectl drain` would block indefinitely,
    # stalling cluster upgrades until someone deletes the PDB by hand.
    #
    # The protection a PDB would have bought is already covered: a drain evicts the
    # pod, celery warm-shuts-down and finishes the report in flight, and the drain
    # waits out terminationGracePeriodSeconds before the pod goes away. That bounds a
    # drain at the grace period rather than blocking it forever, and Karpenter
    # consolidation is handled separately by the do-not-disrupt annotation.

    ############################################
    # Dedicated LMS celery beat deployment
    # Runs exactly one replica of `celery beat` using the stdlib PersistentScheduler.
    # A dedicated pod (not embedded in the worker via -B) is simpler to reason about:
    # no distributed locking needed, KEDA can freely scale worker replicas without
    # spawning competing schedulers.
    ############################################
    lms_beat_selector_labels = k8s_global_labels | {
        "ol.mit.edu/component": "edxapp-lms-beat",
        "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
    }
    lms_beat_labels = lms_beat_selector_labels | {
        "ol.mit.edu/edxapp-celery-sg": "true",
    }
    lms_beat_deployment = kubernetes.apps.v1.Deployment(
        f"ol-{stack_info.env_prefix}-edxapp-lms-beat-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=lms_beat_deployment_name,
            namespace=namespace,
            labels=lms_beat_labels | celery_alert_tier_label,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            replicas=1,
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=lms_beat_selector_labels
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=lms_beat_labels | celery_alert_tier_label,
                    annotations=lms_config_hash_annotations,
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    service_account_name=vault_k8s_resources.service_account_name,
                    security_context=pod_security_context,
                    volumes=lms_edxapp_volumes,
                    init_containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="export-course-repos-mkdir",
                            image=cached_image_uri("busybox:1.35"),
                            command=[
                                "/bin/sh",
                                "-c",
                                "mkdir -p /openedx/data/export_course_repos",
                            ],
                            volume_mounts=[
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="openedx-data",
                                    mount_path="/openedx/data",
                                ),
                            ],
                        ),
                        kubernetes.core.v1.ContainerArgs(
                            name="config-aggregator",
                            image=cached_image_uri("busybox:1.35"),
                            command=["/bin/sh", "-c"],
                            args=[
                                "cat /openedx/config-sources/*/*.yaml > /openedx/config/lms.env.yml"
                            ],
                            volume_mounts=[
                                *lms_edxapp_init_volume_mounts,
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="edxapp-config",
                                    mount_path="/openedx/config",
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="lms-edxapp",
                            image=ecr_image_uri(
                                f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                            ),
                            command=["opentelemetry-instrument", "celery"],
                            args=[
                                "--app=lms.celery",
                                "beat",
                                "--scheduler=celery.beat.PersistentScheduler",
                                "--loglevel=info",
                            ],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="SERVICE_VARIANT", value="lms"
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="DJANGO_SETTINGS_MODULE",
                                    value="lms.envs.mitol.production",
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OTEL_SERVICE_NAME",
                                    value=f"{env_name}-edxapp-lms-beat",
                                ),
                                *[
                                    kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                    for k, v in _OTEL_SDK_ENV.items()
                                ],
                                *azure_identity_env_vars,
                            ],
                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "100m", "memory": "512Mi"},
                                limits={"memory": "1Gi"},
                            ),
                            volume_mounts=celery_volume_mounts,
                        )
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[v for v in lms_edxapp_config_sources.values() if v is not None]
        ),
    )

    # Special one-off deployment that invokes the process_scheduled_emails.py script
    lms_process_scheduled_emails_selector_labels = k8s_global_labels | {
        "ol.mit.edu/component": "edxapp-lms-process-scheduled-emails",
        "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
    }
    lms_process_scheduled_emails_labels = (
        lms_process_scheduled_emails_selector_labels
        | {
            "ol.mit.edu/edxapp-celery-sg": "true",
        }
    )
    lms_process_scheduled_emails_deployment = kubernetes.apps.v1.Deployment(
        f"ol-{stack_info.env_prefix}-edxapp-lms-process-scheduled-emails-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{env_name}-edxapp-lms-process-scheduled-emails",
            namespace=namespace,
            labels=lms_process_scheduled_emails_labels | celery_alert_tier_label,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            replicas=1,
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=lms_process_scheduled_emails_selector_labels
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=lms_process_scheduled_emails_labels
                    | celery_alert_tier_label,
                    annotations=lms_config_hash_annotations,
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    affinity=kubernetes.core.v1.AffinityArgs(
                        pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                            preferred_during_scheduling_ignored_during_execution=[
                                kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                    weight=100,
                                    pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                        label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                            match_labels=lms_process_scheduled_emails_selector_labels,
                                        ),
                                        topology_key="kubernetes.io/hostname",
                                    ),
                                ),
                            ]
                        )
                    ),
                    service_account_name=vault_k8s_resources.service_account_name,
                    security_context=pod_security_context,
                    volumes=lms_edxapp_volumes,
                    init_containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="export-course-repos-mkdir",
                            image=cached_image_uri("busybox:1.35"),
                            command=[
                                "/bin/sh",
                                "-c",
                                "mkdir -p /openedx/data/export_course_repos",
                            ],
                            volume_mounts=[
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="openedx-data",
                                    mount_path="/openedx/data",
                                ),
                            ],
                        ),
                        kubernetes.core.v1.ContainerArgs(
                            name="config-aggregator",
                            image=cached_image_uri("busybox:1.35"),
                            command=["/bin/sh", "-c"],
                            args=[
                                "cat /openedx/config-sources/*/*.yaml > /openedx/config/lms.env.yml"
                            ],
                            volume_mounts=[
                                *lms_edxapp_init_volume_mounts,
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="edxapp-config",
                                    mount_path="/openedx/config",
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="lms-edxapp",
                            image=ecr_image_uri(
                                f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                            ),
                            command=["opentelemetry-instrument", "python"],
                            args=["process_scheduled_emails.py"],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="SERVICE_VARIANT", value="lms"
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="DJANGO_SETTINGS_MODULE",
                                    value="lms.envs.mitol.production",
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OTEL_SERVICE_NAME",
                                    value=f"{env_name}-edxapp-lms-process-scheduled-emails",
                                ),
                                *[
                                    kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                    for k, v in _OTEL_SDK_ENV.items()
                                ],
                                *azure_identity_env_vars,
                            ],
                            volume_mounts=celery_volume_mounts,
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[
                *[v for v in lms_edxapp_config_sources.values() if v is not None],
                lms_app,
            ]
        ),
    )

    cms_celery_selector_labels = k8s_global_labels | {
        "ol.mit.edu/component": "edxapp-cms-celery",
        "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
    }
    cms_celery_labels = cms_celery_selector_labels | {
        "ol.mit.edu/edxapp-celery-sg": "true",
    }
    cms_celery_deployment = kubernetes.apps.v1.Deployment(
        f"ol-{stack_info.env_prefix}-edxapp-cms-celery-deployment-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{cms_celery_deployment_name}",
            namespace=namespace,
            labels=cms_celery_labels | celery_alert_tier_label,
        ),
        spec=kubernetes.apps.v1.DeploymentSpecArgs(
            selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels=cms_celery_selector_labels
            ),
            template=kubernetes.core.v1.PodTemplateSpecArgs(
                metadata=kubernetes.meta.v1.ObjectMetaArgs(
                    labels=cms_celery_labels | celery_alert_tier_label,
                    annotations=cms_config_hash_annotations,
                ),
                spec=kubernetes.core.v1.PodSpecArgs(
                    termination_grace_period_seconds=CMS_CELERY_TERMINATION_GRACE_PERIOD_SECONDS,
                    affinity=kubernetes.core.v1.AffinityArgs(
                        pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                            preferred_during_scheduling_ignored_during_execution=[
                                kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                    weight=100,
                                    pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                        label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                            match_labels=cms_celery_selector_labels,
                                        ),
                                        topology_key="kubernetes.io/hostname",
                                    ),
                                ),
                            ]
                        )
                    ),
                    service_account_name=vault_k8s_resources.service_account_name,
                    security_context=pod_security_context,
                    volumes=cms_edxapp_volumes,
                    init_containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="export-course-repos-mkdir",
                            image=cached_image_uri("busybox:1.35"),
                            command=[
                                "/bin/sh",
                                "-c",
                                "mkdir -p /openedx/data/export_course_repos",
                            ],
                            volume_mounts=[
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="openedx-data",
                                    mount_path="/openedx/data",
                                ),
                            ],
                        ),
                        kubernetes.core.v1.ContainerArgs(
                            name="config-aggregator",
                            image=cached_image_uri("busybox:1.35"),
                            command=["/bin/sh", "-c"],
                            args=[
                                "cat /openedx/config-sources/*/*.yaml > /openedx/config/cms.env.yml"
                            ],
                            volume_mounts=[
                                *cms_edxapp_init_volume_mounts,
                                kubernetes.core.v1.VolumeMountArgs(
                                    name="edxapp-config",
                                    mount_path="/openedx/config",
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        kubernetes.core.v1.ContainerArgs(
                            name="cms-edxapp",
                            image=ecr_image_uri(
                                f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                            ),
                            command=["opentelemetry-instrument", "celery"],
                            args=[
                                "--app=cms.celery",
                                "worker",
                                "-E",
                                # See the note on the default LMS celery worker
                                # above: on a Redis broker, gossip's per-worker
                                # celeryev.<uuid> queue is never reclaimed. This
                                # deployment churns hardest under KEDA, so it
                                # starts the most of them.
                                "--without-gossip",
                                "--loglevel=info",
                                "--hostname=edx.cms.core.default.%h",
                                "--max-tasks-per-child",
                                "100",
                                "--queues=edx.cms.core.default",
                                f"--exclude-queues={','.join(LMS_DEFAULT_WORKER_CELERY_QUEUES)},edx.lms.core.high_mem",
                                "--prefetch-multiplier=1",
                                "--concurrency=2",
                                *celery_prefetch_args,
                            ],
                            env=[
                                kubernetes.core.v1.EnvVarArgs(
                                    name="SERVICE_VARIANT", value="cms"
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="DJANGO_SETTINGS_MODULE",
                                    value="cms.envs.mitol.production",
                                ),
                                kubernetes.core.v1.EnvVarArgs(
                                    name="OTEL_SERVICE_NAME",
                                    value=f"{env_name}-edxapp-cms-celery",
                                ),
                                *[
                                    kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                    for k, v in _OTEL_SDK_ENV.items()
                                ],
                                *azure_identity_env_vars,
                            ],
                            resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                requests={
                                    "cpu": resources_dict["celery"]["cms"][
                                        "cpu_request"
                                    ],
                                    "memory": resources_dict["celery"]["cms"][
                                        "memory_request"
                                    ],
                                },
                                limits={
                                    "memory": resources_dict["celery"]["cms"][
                                        "memory_limit"
                                    ],
                                },
                            ),
                            volume_mounts=celery_volume_mounts,
                        )
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[v for v in cms_edxapp_config_sources.values() if v is not None]
        ),
    )

    if uses_cms_export_queue(stack_info):
        ############################################
        # Dedicated CMS export celery deployment
        #
        # Serves only CMS_EXPORT_CELERY_QUEUE; see its definition in
        # k8s_configmaps.py for why exports get their own worker. No VPA: like the
        # high_mem worker it idles between bursts, so a recommender would learn the
        # idle floor and shrink it below what a burst needs.
        ############################################
        # Fall back to the CMS celery sizing when a stack has not been given explicit
        # cms_export values.
        cms_export_resources = resources_dict["celery"].get(
            "cms_export", resources_dict["celery"]["cms"]
        )
        cms_export_celery_selector_labels = k8s_global_labels | {
            "ol.mit.edu/component": "edxapp-cms-export-celery",
            "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
        }
        cms_export_celery_labels = cms_export_celery_selector_labels | {
            "ol.mit.edu/edxapp-celery-sg": "true",
        }
        cms_export_celery_deployment = kubernetes.apps.v1.Deployment(
            f"ol-{stack_info.env_prefix}-edxapp-cms-export-celery-deployment-{stack_info.env_suffix}",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=cms_export_celery_deployment_name,
                namespace=namespace,
                labels=cms_export_celery_labels | celery_alert_tier_label,
            ),
            spec=kubernetes.apps.v1.DeploymentSpecArgs(
                selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=cms_export_celery_selector_labels
                ),
                # Surge rather than drain-first: this deployment idles at one replica, so
                # deleting the old pod before its replacement is ready would leave the
                # export queue with no consumer for the rollout.
                strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
                    type="RollingUpdate",
                    rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                        max_surge=1,
                        max_unavailable=0,
                    ),
                ),
                template=kubernetes.core.v1.PodTemplateSpecArgs(
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        labels=cms_export_celery_labels | celery_alert_tier_label,
                        annotations=cms_config_hash_annotations,
                    ),
                    spec=kubernetes.core.v1.PodSpecArgs(
                        termination_grace_period_seconds=CMS_EXPORT_CELERY_TERMINATION_GRACE_PERIOD_SECONDS,
                        affinity=kubernetes.core.v1.AffinityArgs(
                            pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                                preferred_during_scheduling_ignored_during_execution=[
                                    kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                        weight=100,
                                        pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                            label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                                match_labels=cms_export_celery_selector_labels,
                                            ),
                                            topology_key="kubernetes.io/hostname",
                                        ),
                                    ),
                                ]
                            )
                        ),
                        service_account_name=vault_k8s_resources.service_account_name,
                        security_context=pod_security_context,
                        volumes=cms_edxapp_volumes,
                        init_containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name="export-course-repos-mkdir",
                                image=cached_image_uri("busybox:1.35"),
                                command=[
                                    "/bin/sh",
                                    "-c",
                                    "mkdir -p /openedx/data/export_course_repos",
                                ],
                                volume_mounts=[
                                    kubernetes.core.v1.VolumeMountArgs(
                                        name="openedx-data",
                                        mount_path="/openedx/data",
                                    ),
                                ],
                            ),
                            kubernetes.core.v1.ContainerArgs(
                                name="config-aggregator",
                                image=cached_image_uri("busybox:1.35"),
                                command=["/bin/sh", "-c"],
                                args=[
                                    "cat /openedx/config-sources/*/*.yaml > /openedx/config/cms.env.yml"
                                ],
                                volume_mounts=[
                                    *cms_edxapp_init_volume_mounts,
                                    kubernetes.core.v1.VolumeMountArgs(
                                        name="edxapp-config",
                                        mount_path="/openedx/config",
                                    ),
                                ],
                            ),
                        ],
                        containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name="cms-edxapp",
                                image=ecr_image_uri(
                                    f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                                ),
                                command=["opentelemetry-instrument", "celery"],
                                args=[
                                    "--app=cms.celery",
                                    "worker",
                                    "-E",
                                    # See the note on the default LMS celery worker
                                    # above: on a Redis broker, gossip's per-worker
                                    # celeryev.<uuid> queue is never reclaimed.
                                    "--without-gossip",
                                    "--loglevel=info",
                                    f"--hostname={CMS_EXPORT_CELERY_QUEUE}.%h",
                                    "--max-tasks-per-child",
                                    "100",
                                    f"--queues={CMS_EXPORT_CELERY_QUEUE}",
                                    "--prefetch-multiplier=1",
                                    "--concurrency=2",
                                    *celery_prefetch_args,
                                ],
                                env=[
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="SERVICE_VARIANT", value="cms"
                                    ),
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="DJANGO_SETTINGS_MODULE",
                                        value="cms.envs.mitol.production",
                                    ),
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="OTEL_SERVICE_NAME",
                                        value=f"{env_name}-edxapp-cms-export-celery",
                                    ),
                                    # git push of a course's assets: one delta thread
                                    # per node CPU and delta search on files up to
                                    # 512m OOM-killed the worker. Measured on a 1.4 GB
                                    # push: 2.2 GiB/295s default, 98 MiB/37s with these.
                                    # Big assets are mostly compressed already
                                    # (tar.gz, PDF), so skipping delta costs little.
                                    *[
                                        kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                        for k, v in {
                                            "GIT_CONFIG_COUNT": "2",
                                            "GIT_CONFIG_KEY_0": "pack.threads",
                                            "GIT_CONFIG_VALUE_0": "1",
                                            "GIT_CONFIG_KEY_1": "core.bigFileThreshold",
                                            "GIT_CONFIG_VALUE_1": "50m",
                                        }.items()
                                    ],
                                    *[
                                        kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                        for k, v in _OTEL_SDK_ENV.items()
                                    ],
                                    *azure_identity_env_vars,
                                ],
                                resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                    requests={
                                        "cpu": cms_export_resources["cpu_request"],
                                        "memory": cms_export_resources[
                                            "memory_request"
                                        ],
                                    },
                                    limits={
                                        "memory": cms_export_resources["memory_limit"],
                                    },
                                ),
                                volume_mounts=celery_volume_mounts,
                            )
                        ],
                    ),
                ),
            ),
            opts=pulumi.ResourceOptions(
                depends_on=[
                    v for v in cms_edxapp_config_sources.values() if v is not None
                ]
            ),
        )
        create_cms_export_celery_autoscaling(
            edxapp_cache=edxapp_cache,
            replicas_dict=replicas_dict,
            namespace=namespace,
            cms_export_celery_labels=cms_export_celery_labels,
            cms_export_celery_deployment_name=cms_export_celery_deployment_name,
            stack_info=stack_info,
            cms_export_celery_deployment=cms_export_celery_deployment,
        )

    if uses_cms_dubbing_queue(stack_info):
        ############################################
        # Dedicated CMS dubbing celery deployment
        #
        # Serves only CMS_DUBBING_CELERY_QUEUE, apart from the export worker so a
        # bulk dub never takes export slots, export memory sizing stays as is, and
        # dubbing's /tmp usage cannot get an export pod evicted. No VPA, for the
        # same reason as the export worker: it idles between bursts.
        ############################################
        # Fall back to the CMS celery sizing when a stack has not been given explicit
        # cms_dubbing values.
        cms_dubbing_resources = resources_dict["celery"].get(
            "cms_dubbing", resources_dict["celery"]["cms"]
        )
        # TTS clips and WAV tracks go to /tmp, the container's writable layer, so
        # declare ephemeral-storage where set to avoid disk-pressure eviction.
        cms_dubbing_ephemeral = {
            "requests": {
                "ephemeral-storage": cms_dubbing_resources["ephemeral_storage_request"]
            }
            if "ephemeral_storage_request" in cms_dubbing_resources
            else {},
            "limits": {
                "ephemeral-storage": cms_dubbing_resources["ephemeral_storage_limit"]
            }
            if "ephemeral_storage_limit" in cms_dubbing_resources
            else {},
        }
        # Four dubs hitting ffmpeg at once use ~4 cores; a CPU limit keeps them
        # from starving web pods on the same node (a 60-minute dub still needs
        # only ~7 minutes of ffmpeg time at 1 core).
        cms_dubbing_cpu_limit = (
            {"cpu": cms_dubbing_resources["cpu_limit"]}
            if "cpu_limit" in cms_dubbing_resources
            else {}
        )
        cms_dubbing_celery_selector_labels = k8s_global_labels | {
            "ol.mit.edu/component": "edxapp-cms-dubbing-celery",
            "ol.mit.edu/pod-security-group": edxapp_k8s_app_security_group.id,
        }
        cms_dubbing_celery_labels = cms_dubbing_celery_selector_labels | {
            "ol.mit.edu/edxapp-celery-sg": "true",
        }
        cms_dubbing_celery_deployment = kubernetes.apps.v1.Deployment(
            f"ol-{stack_info.env_prefix}-edxapp-cms-dubbing-celery-deployment-{stack_info.env_suffix}",
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                name=cms_dubbing_celery_deployment_name,
                namespace=namespace,
                labels=cms_dubbing_celery_labels | celery_alert_tier_label,
            ),
            spec=kubernetes.apps.v1.DeploymentSpecArgs(
                selector=kubernetes.meta.v1.LabelSelectorArgs(
                    match_labels=cms_dubbing_celery_selector_labels
                ),
                # Surge rather than drain-first, as for the export worker: it idles
                # at one replica.
                strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
                    type="RollingUpdate",
                    rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                        max_surge=1,
                        max_unavailable=0,
                    ),
                ),
                template=kubernetes.core.v1.PodTemplateSpecArgs(
                    metadata=kubernetes.meta.v1.ObjectMetaArgs(
                        labels=cms_dubbing_celery_labels | celery_alert_tier_label,
                        # A dub can run for an hour; keep node consolidation from
                        # evicting it, as for the high_mem worker.
                        annotations=cms_config_hash_annotations
                        | {"karpenter.sh/do-not-disrupt": "true"},
                    ),
                    spec=kubernetes.core.v1.PodSpecArgs(
                        termination_grace_period_seconds=DUBBING_CELERY_TERMINATION_GRACE_PERIOD_SECONDS,
                        affinity=kubernetes.core.v1.AffinityArgs(
                            pod_anti_affinity=kubernetes.core.v1.PodAntiAffinityArgs(
                                preferred_during_scheduling_ignored_during_execution=[
                                    kubernetes.core.v1.WeightedPodAffinityTermArgs(
                                        weight=100,
                                        pod_affinity_term=kubernetes.core.v1.PodAffinityTermArgs(
                                            label_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                                match_labels=cms_dubbing_celery_selector_labels,
                                            ),
                                            topology_key="kubernetes.io/hostname",
                                        ),
                                    ),
                                ]
                            )
                        ),
                        service_account_name=vault_k8s_resources.service_account_name,
                        security_context=pod_security_context,
                        volumes=cms_edxapp_volumes,
                        init_containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name="config-aggregator",
                                image=cached_image_uri("busybox:1.35"),
                                command=["/bin/sh", "-c"],
                                args=[
                                    "cat /openedx/config-sources/*/*.yaml > /openedx/config/cms.env.yml"
                                ],
                                volume_mounts=[
                                    *cms_edxapp_init_volume_mounts,
                                    kubernetes.core.v1.VolumeMountArgs(
                                        name="edxapp-config",
                                        mount_path="/openedx/config",
                                    ),
                                ],
                            ),
                        ],
                        containers=[
                            kubernetes.core.v1.ContainerArgs(
                                name="cms-edxapp",
                                image=ecr_image_uri(
                                    f"mitodl/edxapp@{EDXAPP_DOCKER_IMAGE_DIGEST}"
                                ),
                                command=["opentelemetry-instrument", "celery"],
                                args=[
                                    "--app=cms.celery",
                                    "worker",
                                    "-E",
                                    "--without-gossip",
                                    "--loglevel=info",
                                    f"--hostname={CMS_DUBBING_CELERY_QUEUE}.%h",
                                    "--max-tasks-per-child",
                                    "100",
                                    f"--queues={CMS_DUBBING_CELERY_QUEUE}",
                                    "--prefetch-multiplier=1",
                                    # Dubbing tasks mostly wait on TTS, so
                                    # they get more slots than exports.
                                    "--concurrency=4",
                                    *celery_prefetch_args,
                                ],
                                env=[
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="SERVICE_VARIANT", value="cms"
                                    ),
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="DJANGO_SETTINGS_MODULE",
                                        value="cms.envs.mitol.production",
                                    ),
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="OTEL_SERVICE_NAME",
                                        value=cms_dubbing_celery_deployment_name,
                                    ),
                                    *[
                                        kubernetes.core.v1.EnvVarArgs(name=k, value=v)
                                        for k, v in _OTEL_SDK_ENV.items()
                                    ],
                                    *azure_identity_env_vars,
                                ],
                                resources=kubernetes.core.v1.ResourceRequirementsArgs(
                                    requests={
                                        "cpu": cms_dubbing_resources["cpu_request"],
                                        "memory": cms_dubbing_resources[
                                            "memory_request"
                                        ],
                                        **cms_dubbing_ephemeral["requests"],
                                    },
                                    limits={
                                        "memory": cms_dubbing_resources["memory_limit"],
                                        **cms_dubbing_cpu_limit,
                                        **cms_dubbing_ephemeral["limits"],
                                    },
                                ),
                                volume_mounts=celery_volume_mounts,
                            )
                        ],
                    ),
                ),
            ),
            opts=pulumi.ResourceOptions(
                depends_on=[
                    v for v in cms_edxapp_config_sources.values() if v is not None
                ]
            ),
        )
        create_cms_dubbing_celery_autoscaling(
            edxapp_cache=edxapp_cache,
            replicas_dict=replicas_dict,
            namespace=namespace,
            cms_dubbing_celery_labels=cms_dubbing_celery_labels,
            cms_dubbing_celery_deployment_name=cms_dubbing_celery_deployment_name,
            stack_info=stack_info,
            cms_dubbing_celery_deployment=cms_dubbing_celery_deployment,
        )

    create_cms_celery_egress_policy(
        stack_info=stack_info,
        namespace=namespace,
        labels=k8s_global_labels,
        # __main__.py picks the MariaDB subnet group by the same setting.
        database_vpc=cluster_vpc if edxapp_config.get_bool("move_db") else edxapp_vpc,
        cache_vpc=edxapp_vpc,
    )

    # Create celery autoscaling resources (ScaledObjects for Redis-based scaling).
    # Webapp ScaledObjects are managed by the OLApplicationK8s component instances above.
    _autoscaling_resources = create_celery_autoscaling_resources(
        edxapp_cache=edxapp_cache,
        replicas_dict=replicas_dict,
        cms_celery_memory_request=resources_dict["celery"]["cms"]["memory_request"],
        namespace=namespace,
        lms_celery_labels=lms_celery_labels,
        lms_high_mem_celery_labels=lms_high_mem_celery_labels,
        cms_celery_labels=cms_celery_labels,
        lms_celery_deployment_name=lms_celery_deployment_name,
        lms_high_mem_celery_deployment_name=lms_high_mem_celery_deployment_name,
        cms_celery_deployment_name=cms_celery_deployment_name,
        stack_info=stack_info,
        lms_celery_deployment=lms_celery_deployment,
        lms_high_mem_celery_deployment=lms_high_mem_celery_deployment,
        cms_celery_deployment=cms_celery_deployment,
    )

    # Meilisearch and Typesense are pinned to the core nodegroup, and their PVCs
    # are zone-locked, so each pod can only run on a core node in its PVC's zone.
    # Those nodes also run well over a hundred unpinned pods that could run
    # anywhere. When a core node is replaced, the evicted pinned pod competes
    # with them for the space left on the other core node in its zone, and at
    # equal priority it can lose and sit Pending until the replacement joins.
    # Ranking it above the default 0 lets it preempt an unpinned pod, which
    # Karpenter then reschedules. One class per stack, because several edxapp
    # stacks share a cluster.
    core_pinned_priority_class = kubernetes.scheduling.v1.PriorityClass(
        f"ol-{stack_info.env_prefix}-edxapp-core-pinned-priority-class-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{stack_info.env_prefix}-{stack_info.env_suffix}-edxapp-core-pinned",
            labels=k8s_global_labels,
        ),
        value=1000,
        preemption_policy="PreemptLowerPriority",
        global_default=False,
        description=(
            "edxapp pods pinned to the core nodegroup by a zone-locked PVC "
            "(Meilisearch, Typesense): may preempt unpinned pods there."
        ),
    )

    # Meilisearch
    _meilisearch_helm_release = create_meilisearch_resources(
        stack_info=stack_info,
        namespace=namespace,
        k8s_global_labels=k8s_global_labels,
        priority_class=core_pinned_priority_class,
    )

    # Typesense
    _typesense_cluster_crd = create_typesense_resources(
        stack_info=stack_info,
        namespace=namespace,
        k8s_global_labels=k8s_global_labels,
        priority_class=core_pinned_priority_class,
    )

    # APISIX ingress configuration and setup
    apisix_ingress_class = edxapp_config.get("apisix_ingress_class") or "apisix"
    tls_secret_name = "shared-backend-tls-pair"  # pragma: allowlist secret  # noqa: S105
    cert_manager_certificate = OLCertManagerCert(
        f"ol-{stack_info.env_prefix}-edxapp-tls-cert-{stack_info.env_suffix}",
        cert_config=OLCertManagerCertConfig(
            application_name="edxapp",
            k8s_namespace=namespace,
            k8s_labels=k8s_global_labels,
            create_apisixtls_resource=True,
            dest_secret_name=tls_secret_name,
            dns_names=[
                edxapp_config.require("backend_lms_domain"),
                edxapp_config.require("backend_studio_domain"),
                edxapp_config.require("backend_preview_domain"),
            ],
        ),
    )

    edxapp_shared_plugins = OLApisixSharedPlugins(
        f"ol-{stack_info.env_prefix}-edxapp-shared-plugins-{stack_info.env_suffix}",
        plugin_config=OLApisixSharedPluginsConfig(
            application_name="edxapp",
            resource_suffix="ol-shared-plugins",
            k8s_namespace=namespace,
            k8s_labels=k8s_global_labels,
            enable_defaults=True,
            # Same source as Django's CORS_ORIGIN_WHITELIST in
            # k8s_configmaps.py.  The gateway answers CORS preflights itself, so
            # an origin missing here is blocked on every preflighted request
            # whatever Django allows; simple requests still carry Django's own
            # headers through.
            cors_allow_origins=browser_origins(stack_info, edxapp_config),
        ),
    )

    lms_hosts = [
        edxapp_config.require("backend_lms_domain"),
        edxapp_config.require_object("domains")["lms"],
    ]
    cms_hosts = [
        edxapp_config.require("backend_studio_domain"),
        edxapp_config.require_object("domains")["studio"],
    ]
    # Unset where browsers register learners directly (residential MITx), and on
    # mitxonline QA, where the end-to-end suite registers its own learners.
    registration_token = edxapp_config.get_object("registration_token")
    registration_consumer = (
        create_registration_consumer(
            token_config=RegistrationTokenConfig(**registration_token),
            namespace=namespace,
            k8s_global_labels=k8s_global_labels,
            stack_info=stack_info,
            vault_k8s_resources=vault_k8s_resources,
        )
        if registration_token
        else None
    )
    # A guarded route refuses every registration until its consumer exists.
    registration_route_opts = pulumi.ResourceOptions(
        depends_on=[registration_consumer] if registration_consumer else None
    )

    lms_apisixroute = OLApisixRoute(
        name=f"ol-{stack_info.env_prefix}-edxapp-lms-apisix-route-{stack_info.env_suffix}",
        k8s_namespace=namespace,
        k8s_labels=k8s_global_labels,
        route_configs=[
            OLApisixRouteConfig(
                route_name="lms-default",
                priority=0,
                plugins=[],
                shared_plugin_config_name=edxapp_shared_plugins.resource_name,
                hosts=lms_hosts,
                paths=["/*"],
                timeout_connect="600s",
                timeout_read="600s",
                timeout_send="600s",
                backend_service_name=lms_webapp_deployment_name,
                backend_service_port="http",
                # Pod IPs rather than the ClusterIP, so the upstream below can
                # retry a connection refused or reset by a pod that just died
                # (OOMKill, crash, spot interruption) on another pod.
                backend_resolve_granularity="endpoint",
            ),
            # The LMS mounts django-oauth-toolkit's application and token
            # management pages here. Current edx-platform leaves them out by
            # default, and the Production gateway logs show no client using
            # them in the week before 2026-12-23. Applications can be managed
            # in Django admin instead.
            OLApisixRouteConfig(
                route_name="lms-deny-oauth-management",
                priority=20,
                plugins=[
                    OLApisixPluginConfig(
                        name="fault-injection",
                        config={
                            "abort": {
                                "http_status": 403,
                                "body": "This page is disabled.\n",
                            }
                        },
                    )
                ],
                shared_plugin_config_name=edxapp_shared_plugins.resource_name,
                hosts=lms_hosts,
                paths=["/_o/applications*", "/_o/authorized_tokens*"],
                backend_service_name=lms_webapp_deployment_name,
                backend_service_port="http",
            ),
            *(
                [
                    registration_route_config(
                        route_name="lms-registration-token",
                        namespace=namespace,
                        hosts=lms_hosts,
                        shared_plugin_config_name=edxapp_shared_plugins.resource_name,
                        backend_service_name=lms_webapp_deployment_name,
                    )
                ]
                if registration_consumer
                else []
            ),
        ],
        opts=registration_route_opts,
    )

    # retries=1 caps the extra attempts at one instead of APISIX's default of
    # one per remaining pod. proxy_next_upstream is "error" cluster-wide, so
    # the 600s read timeout above is never retried.
    lms_apisix_upstream = OLApisixUpstream(
        name=f"ol-{stack_info.env_prefix}-edxapp-lms-apisix-upstream-{stack_info.env_suffix}",
        upstream_config=OLApisixUpstreamConfig(
            service_name=lms_webapp_deployment_name,
            k8s_namespace=namespace,
            k8s_labels=k8s_global_labels,
            retries=1,
        ),
    )

    cms_apisixroute = OLApisixRoute(
        name=f"ol-{stack_info.env_prefix}-edxapp-cms-apisix-route-{stack_info.env_suffix}",
        k8s_namespace=namespace,
        k8s_labels=k8s_global_labels,
        route_configs=[
            OLApisixRouteConfig(
                route_name="cms-default",
                priority=0,
                plugins=[],
                shared_plugin_config_name=edxapp_shared_plugins.resource_name,
                hosts=cms_hosts,
                paths=["/*"],
                backend_service_name=cms_webapp_deployment_name,
                backend_service_port="http",
                # "endpoint" makes APISIX load-balance across cms-edxapp-app
                # pod IPs directly (paired with the chash ApisixUpstream
                # below), instead of the default "service" granularity which
                # would hand load-balancing off to a single ClusterIP node
                # and make per-client hashing impossible.
                backend_resolve_granularity="endpoint",
            ),
            *(
                [
                    registration_route_config(
                        route_name="cms-registration-token",
                        namespace=namespace,
                        hosts=cms_hosts,
                        shared_plugin_config_name=edxapp_shared_plugins.resource_name,
                        backend_service_name=cms_webapp_deployment_name,
                    )
                ]
                if registration_consumer
                else []
            ),
        ],
        opts=registration_route_opts,
    )

    # Studio's chunked course-import upload endpoint tracks each chunk's
    # progress via the on-disk file size at a path keyed by course id, which
    # isn't safe to read/write from multiple pods concurrently. Consistent-
    # hash on the (APISIX-resolved, real) client IP so every chunk of one
    # upload lands on the same cms-edxapp-app pod, regardless of which of
    # the 3-5 APISIX gateway replicas or which CMS pod a given HTTP request
    # would otherwise round-robin to.
    cms_apisix_upstream = OLApisixUpstream(
        name=f"ol-{stack_info.env_prefix}-edxapp-cms-apisix-upstream-{stack_info.env_suffix}",
        upstream_config=OLApisixUpstreamConfig(
            service_name=cms_webapp_deployment_name,
            k8s_namespace=namespace,
            k8s_labels=k8s_global_labels,
            loadbalancer_type="chash",
            hash_on="vars",
            hash_key="remote_addr",
        ),
    )

    # VPA objects.
    # The LMS and CMS webapp memory VPAs are created by OLApplicationK8s
    # (manage_webapp_memory_vpa) rather than declared here. Declaring them here as
    # well would put two VPAs on each webapp Deployment, which is unsupported and
    # produces undefined resizing behaviour. Bounds are passed through
    # webapp_vpa_min/max_allowed_memory on each OLApplicationK8sConfig above.
    #
    # Webapp scaling is managed by a KEDA ScaledObject (Prometheus request-rate)
    # with a cpu trigger retained as a backstop (autoscaling_lms/cms_cpu_threshold)
    # -- that cpu trigger becomes a Resource-type HPA metric under the hood, so
    # VPA must not also control cpu there or the two autoscalers fight over the
    # same signal. Memory has no competing scaler, so VPA controls it alone.
    # Celery workers are scaled purely on Redis queue depth (an external metric),
    # so VPA may control both cpu and memory there.
    _worker_vpa_min_allowed = {"cpu": "25m", "memory": "128Mi"}

    make_vpa(
        name=f"{env_name}-edxapp-lms-celery-vpa",
        namespace=namespace,
        target_kind="Deployment",
        target_name=lms_celery_deployment_name,
        controlled_resources=["cpu", "memory"],
        container_name="lms-edxapp",
        min_allowed=_worker_vpa_min_allowed,
        # max_allowed.memory tracks this instance's configured celery memory_limit
        # rather than a fixed value -- limits vary widely across edxapp instances
        # (e.g. mitx LMS celery is provisioned at 10Gi for occasional heavy async
        # tasks), and a shared low ceiling would let VPA forcibly shrink workers
        # below what they're known to need.
        max_allowed={
            "cpu": "1000m",
            "memory": resources_dict["celery"]["lms"]["memory_limit"],
        },
        opts=ResourceOptions(depends_on=[lms_celery_deployment]),
    )
    make_vpa(
        name=f"{env_name}-edxapp-cms-celery-vpa",
        namespace=namespace,
        target_kind="Deployment",
        target_name=cms_celery_deployment_name,
        controlled_resources=["cpu", "memory"],
        container_name="cms-edxapp",
        min_allowed=_worker_vpa_min_allowed,
        max_allowed={
            "cpu": "1000m",
            "memory": resources_dict["celery"]["cms"]["memory_limit"],
        },
        opts=ResourceOptions(depends_on=[cms_celery_deployment]),
    )
    # The lms_high_mem celery worker deliberately has NO VPA, unlike the two above.
    # This is not an oversight:
    #
    #   1. make_vpa hardcodes updateMode InPlaceOrRecreate, which falls back to
    #      *evicting* the pod when a resize cannot be applied in place. Nothing here
    #      guards against that -- there is no PDB on this deployment, for the reasons
    #      given at the deployment above. An in-flight report does survive (eviction
    #      is graceful, so celery finishes the task within the grace period), but the
    #      pod comes back sized by the recommender rather than by the config, which
    #      runs straight into (2).
    #   2. VPA sizes from observed usage, and this worker's profile is idle almost
    #      always with rare multi-hour bursts. The recommender would learn the idle
    #      floor and walk the CPU request down toward _worker_vpa_min_allowed's 25m,
    #      undoing the deliberate 1000m request that the serial, DB-bound compile
    #      loop in instructor_task needs. Static sizing is the right call for a
    #      bursty workload whose whole purpose is finishing one long job promptly.

    return {
        "edxapp_k8s_app_security_group_id": edxapp_k8s_app_security_group.id,
    }
