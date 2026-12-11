"""Pulumi program for deploying the MIT Learn Next.js application to Kubernetes."""

import os

import pulumi_kubernetes as kubernetes
from kubernetes.utils.quantity import parse_quantity
from pulumi import Config, ResourceOptions, export

from bridge.lib.magic_numbers import DEFAULT_NEXTJS_PORT
from ol_infrastructure.applications.mit_learn_nextjs import definition
from ol_infrastructure.components.aws.eks import (
    OLEKSGateway,
    OLEKSGatewayConfig,
    OLEKSGatewayListenerConfig,
    OLEKSGatewayRouteConfig,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    ecr_image_uri,
    setup_k8s_provider,
)
from ol_infrastructure.lib.ol_types import (
    Application,
    BusinessUnit,
    Component,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    format_docker_image_ref,
    get_app_version,
    make_stack_reference,
    merge_otel_resource_attributes,
    parse_stack,
)

stack_info = parse_stack()

cluster_stack = make_stack_reference(projects.EKS, f"applications.{stack_info.name}")
sentry_stack = make_stack_reference(projects.SENTRY, "default")
# The release (e.g. 2026.12.21.1) in QA and Production, which the release
# workflow deploys by digest; the image tag or digest in CI. It is the Sentry
# release the source maps are uploaded under, so it must not be the digest.
MIT_LEARN_NEXTJS_VERSION = get_app_version("MIT_LEARN_NEXTJS")
# The pods also carry the release they run, as the release-workflow apps' do
# (docker_image_config_kwargs). Only on the pod template: the Deployment's
# selector is immutable. Not in CI, whose version can be a digest, which is not
# a valid label value.
_release_version = os.environ.get("MIT_LEARN_NEXTJS_RELEASE_VERSION")

app_image = ecr_image_uri(
    format_docker_image_ref("mitodl/mit-learn-nextjs-app", "MIT_LEARN_NEXTJS")
)

k8s_app_labels = K8sAppLabels(
    product=Product.mitlearn,
    service=Services.mit_learn,
    application=Application.mit_learn,
    component=Component.frontend,
    ou=BusinessUnit.mit_learn,
    # The frontend's code now lives in mitodl/learn-frontend, but this stays
    # mit-learn on purpose: these labels are the Deployment's spec.selector,
    # which is immutable, so changing the value would make Pulumi delete and
    # recreate the fixed-name `mit-learn-nextjs` Deployment (an outage).
    source_repository="https://github.com/mitodl/mit-learn",
    stack=stack_info,
).model_dump()
pod_labels = (
    {**k8s_app_labels, "ol.mit.edu/version": _release_version}
    if _release_version
    else k8s_app_labels
)

setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

learn_namespace = "mitlearn"
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(learn_namespace, ns)
)

nextjs_config = Config("nextjs")

# Node (v24) auto-sizes its default heap ceiling from the container's cgroup memory
# limit, but production logs show it consistently landing around ~500MiB and crashing
# with "FATAL ERROR: ... JavaScript heap out of memory" (exit 139) roughly every 90
# minutes per pod under normal, steady request volume -- well short of the 1Gi this
# container is actually allowed. Setting --max-old-space-size explicitly makes V8 use
# the memory it's already been granted instead of self-limiting to a much lower
# default. NEXTJS_NON_HEAP_OVERHEAD_MIB reserves headroom within the same limit for
# non-heap V8/Node needs (code cache, native buffers, thread stacks) that sit outside
# the old-space budget.
#
# This is a fixed MiB amount rather than a percentage of the limit on purpose:
# non-heap overhead is driven by concurrency/workload shape, not by how much memory
# the container happens to have, so it doesn't scale with the limit. A fixed reserve
# means raising nextjs_memory_limit later hands all of the added memory straight to
# the heap (the actual thing that needs more room); a percentage would keep skimming
# an ever-larger, unneeded slice off the top as the limit grows.
# The heap budget the container is provisioned around: V8's old-space ceiling is
# derived from this, and it is also the memory request (what the scheduler reserves).
#
# Raised from 1Gi: at an 800MiB old-space ceiling, production pods rode with working
# set pinned at ~900MiB for 20+ hours at a stretch, i.e. the heap sat permanently at
# its cap. V8 answers that by running near-continuous mark-compact, and a major GC on
# a full ~800MiB heap stops the world for seconds -- long enough that the synthetic
# probe against the origin hit its 15s ceiling on ~3% of checks (11% in the worst
# hour) and kubelet's own probes timed out. This buys the heap real room so GC is
# occasional rather than constant.
#
# This is mitigation, not a fix: working set climbs monotonically from ~250MiB to
# 900MiB+ over a few hours and never plateaus, so something is retaining memory
# (the fetch/ISR data cache over high-cardinality search/topic query strings is the
# leading suspect). More headroom buys hours between GC storms instead of minutes; it
# does not stop the climb, and a larger heap makes each individual major GC longer.
# Fixing the leak is the actual fix.
nextjs_memory_request = "1536Mi"
NEXTJS_NON_HEAP_OVERHEAD_MIB = 224
nextjs_max_old_space_size_mib = (
    int(parse_quantity(nextjs_memory_request)) // (1024 * 1024)
    - NEXTJS_NON_HEAP_OVERHEAD_MIB
)
# The limit sits above the request rather than matching it. With request == limit ==
# 1Gi, the heap ceiling (800MiB) plus the 224MiB non-heap reserve exactly consumed the
# whole limit, so there was no margin at all: production pods rode at ~1002Mi against
# the 1024Mi cap and were OOMKilled whenever non-heap use drifted past its reserve
# while the heap was near full. The extra headroom here is deliberately NOT given to
# V8 -- max_old_space_size stays pinned to the request-derived budget above -- so it
# stays available to absorb non-heap spikes instead of being absorbed into the heap.
# Kept at request + 512Mi as the request grew, preserving that absorption margin.
nextjs_memory_limit = "2Gi"

# HubSpot tracking portal: xprodev for dev/RC, xPRO prod for production
# (mitodl/hq#10735). Public value (in the js.hs-scripts.com URL), not a secret.
hubspot_portal_ids = {
    "ci": "23128026",
    "qa": "23128026",
    "production": "4994459",
}

hubspot_portal_id = hubspot_portal_ids.get(stack_info.env_suffix, "")

bindings = definition.MitLearnNextjsBindings(
    origin=nextjs_config.require("origin"),
    api_base_url=nextjs_config.require("mitlearn_api_base_url"),
    mitxonline_legacy_base_url=nextjs_config.require("mitxonline_legacy_base_url"),
    # Optional: ol-analytics-api has no CI deployment (see
    # applications/ol_analytics_api/__main__.py), so this is left unset there.
    # The app's own yup schema treats it as optional and reports the B2B
    # analytics dashboard as unavailable rather than erroring when unset.
    analytics_api_base_url=nextjs_config.get("analytics_api_base_url"),
    csrf_cookie_name=nextjs_config.require("csrf_cookie_name"),
    learn_ai_csrf_cookie_name=f"learn_ai_{stack_info.env_suffix}_csrftoken".replace(
        "production_", ""
    ),
    environment_variables={
        # Env vars available only on server
        "NODE_OPTIONS": f"--max-old-space-size={nextjs_max_old_space_size_mib}",
        "MITOL_NOINDEX": nextjs_config.get("mitol_noindex"),
        "NEXT_PUBLIC_OPTIMIZE_IMAGES": nextjs_config.get("optimize_images"),
        "GTM_TRACKING_ID": nextjs_config.get("gtm_tracking_id") or "",
        "GTM_AUTH": nextjs_config.get("gtm_auth") or "",
        "GTM_PREVIEW": nextjs_config.get("gtm_preview") or "",
        "GTM_COOKIES_WIN": nextjs_config.get("gtm_cookies_win") or "",
        # Env vars available on client and server
        "NEXT_PUBLIC_APPZI_URL": nextjs_config.get("appzi_url") or "",
        # CDN TTL for HTML pages. Read on both the server (Cache-Control s-maxage)
        # and the client (React Query staleTime) -- see getCacheSMaxageSeconds in
        # learn-frontend's frontends/main/src/common/config.ts -- so it must carry the
        # NEXT_PUBLIC_ prefix to reach the browser.
        "NEXT_PUBLIC_CACHE_S_MAXAGE_SECONDS": (
            nextjs_config.get("cache_s_maxage_seconds") or ""
        ),
        # Optional: the educator page hides its "Share your story" panel when unset.
        "NEXT_PUBLIC_EDUCATOR_SHARE_STORY_URL": (
            nextjs_config.get("educator_share_story_url") or ""
        ),
        "NEXT_PUBLIC_EMBEDLY_KEY": nextjs_config.require("embedly_key"),
        "NEXT_PUBLIC_HUBSPOT_PORTAL_ID": hubspot_portal_id,
        # Optional: the app's yup schema treats it as optional and the lead form
        # reports itself unavailable rather than erroring when unset.
        "NEXT_PUBLIC_ORG_LEARNING_HUBSPOT_FORM_ID": (
            nextjs_config.get("org_learning_hubspot_form_id") or ""
        ),
        "NEXT_PUBLIC_POSTHOG_API_HOST": nextjs_config.require("posthog_api_host"),
        "NEXT_PUBLIC_PODCASTS_FEATURED_LIST_LEARNINGPATH_ID": (
            nextjs_config.get("podcasts_featured_list_learningpath_id") or ""
        ),
        "NEXT_PUBLIC_POSTHOG_API_KEY": nextjs_config.require("posthog_api_key"),
        "NEXT_PUBLIC_POSTHOG_PROJECT_ID": nextjs_config.require("posthog_project_id"),
        "NEXT_PUBLIC_POSTHOG_UI_HOST": "https://us.posthog.com",
        "NEXT_PUBLIC_SENTRY_DSN": sentry_stack.require_output("mit_learn_sentry_dsn"),
        "NEXT_PUBLIC_SENTRY_ENV": nextjs_config.require("sentry_env"),
        "NEXT_PUBLIC_SENTRY_PROFILES_SAMPLE_RATE": "0.25",
        "NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE": "0.001",
        "NEXT_PUBLIC_VERSION": MIT_LEARN_NEXTJS_VERSION,
        "NEXT_PUBLIC_FEATURE_product_page_courses": "false",
        "NEXT_PUBLIC_FEATURE_article_viewer": "true",
        "NEXT_PUBLIC_FEATURE_video_shorts": "true",
        "NEXT_PUBLIC_FEATURE_enrollment_dashboard": "false",  # pragma: allowlist secret
        "NEXT_PUBLIC_FEATURE_lr_drawer_chatbot": "true",
        "NEXT_PUBLIC_FEATURE_home_page_recommendation_bot": "true",  # pragma: allowlist secret  # noqa: E501
        "NEXT_PUBLIC_FEATURE_support_page": "false",
        # OpenTelemetry — server-side only (no NEXT_PUBLIC_ prefix).
        # OTEL_EXPORTER_OTLP_ENDPOINT is the base URL; the Node.js SDK appends
        # /v1/traces. OTEL_RESOURCE_ATTRIBUTES is read by Sentry's OTEL provider
        # for span metadata.
        #
        # OTEL_TRACES_SAMPLER_ARG is read by instrumentation-node.ts as Sentry's
        # tracesSampleRate. Sentry owns the OTEL provider, so this governs whether a
        # span is CREATED — a span it drops reaches neither Sentry nor the OTLP
        # exporter. It is therefore a ceiling over both destinations, not a Tempo
        # dial, which is why it is 1.0 rather than the 0.25 used by the Python
        # services. Sampling for each destination happens downstream and
        # independently: the Grafana Alloy tail sampler decides what Tempo keeps,
        # and NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE (0.001, above) decides what
        # Sentry keeps. Head-sampling here would also degrade the tail sampler,
        # which needs whole traces to decide.
        #
        # OTEL_TRACES_SAMPLER is deliberately NOT set: Sentry's SentrySampler ignores
        # it and implements parent-based sampling itself. Setting it looked like
        # config but did nothing, so it is a trap for the next person tuning this.
        # instrumentation-node.ts now warns at startup if it reappears.
        #
        # These two are set for consistency with other applications but are likewise
        # NOT read by the Sentry-managed OTEL provider:
        #   OTEL_PROPAGATORS     — Sentry sets its own composite propagator (W3C
        #                          tracecontext + baggage + Sentry) internally.
        #   OTEL_EXPORTER_OTLP_PROTOCOL — the OTLPTraceExporter is instantiated directly
        #                          in instrumentation-node.ts; protocol negotiation is
        #                          handled by the exporter's own defaults.
        "OTEL_SERVICE_NAME": "learn-nextjs",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://grafana-k8s-monitoring-alloy-receiver.grafana.svc.cluster.local:4318",
        "OTEL_TRACES_SAMPLER_ARG": "1.0",
        "OTEL_PROPAGATORS": "tracecontext,baggage",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_RESOURCE_ATTRIBUTES": (
            f"deployment.environment={stack_info.env_suffix}"
            f",service.namespace=learn"
            f",service.version={MIT_LEARN_NEXTJS_VERSION}"
        ),
    },
)

raw_env_vars = definition.environment_variables(bindings)

merge_otel_resource_attributes(raw_env_vars, k8s_app_labels)

env_vars = []
for k, v in raw_env_vars.items():
    env_vars.append(
        kubernetes.core.v1.EnvVarArgs(
            name=k,
            value=v,
        )
    )

env_vars.append(
    kubernetes.core.v1.EnvVarArgs(
        name="NEXT_PUBLIC_RECAPTCHA_SITE_KEY",
        value_from=kubernetes.core.v1.EnvVarSourceArgs(
            secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                name="mitopen-static-secret",
                key="RECAPTCHA_SITE_KEY",
                optional=True,
            ),
        ),
    )
)

# The Next.js server evaluates PostHog flags itself with this key, so a page's
# HTML carries the flag values. Unset, or rejected by PostHog, the server
# renders each flag's NEXT_PUBLIC_FEATURE_* default.
env_vars.append(
    kubernetes.core.v1.EnvVarArgs(
        name="POSTHOG_SECRET_KEY",
        value_from=kubernetes.core.v1.EnvVarSourceArgs(
            secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                name="mitopen-static-secret",
                key="POSTHOG_SECRET_KEY",
                optional=True,
            ),
        ),
    )
)


pod_count = nextjs_config.get_int("pod_count") or 2

mit_learn_nextjs_deployment = kubernetes.apps.v1.Deployment(
    f"mit-learn-nextjs-{stack_info.name}-deployment",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="mit-learn-nextjs",
        namespace=learn_namespace,
        labels=k8s_app_labels,
        annotations={
            "deployment.kubernetes.io/description": (
                "MIT Learn Next.js application (standalone build)"
            )
        },
    ),
    spec=kubernetes.apps.v1.DeploymentSpecArgs(
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels=k8s_app_labels,
        ),
        replicas=pod_count,
        min_ready_seconds=10,
        strategy=kubernetes.apps.v1.DeploymentStrategyArgs(
            type="RollingUpdate",
            rolling_update=kubernetes.apps.v1.RollingUpdateDeploymentArgs(
                max_unavailable=0,
                max_surge=1,
            ),
        ),
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels=pod_labels,
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                dns_policy="ClusterFirst",
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="nextjs-app",
                        image=app_image,
                        ports=[
                            kubernetes.core.v1.ContainerPortArgs(
                                container_port=DEFAULT_NEXTJS_PORT,
                                name="http",
                            )
                        ],
                        image_pull_policy="Always",
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            # 100m was well under what these pods actually use: 100-270m
                            # steady state and ~900m through startup. Because cpu.shares
                            # is proportional to the request, that under-ask left this
                            # pod with ~5% scheduling weight on 2-vCPU nodes already at
                            # 90%+ CPU-requested and shared with edxapp/mitxonline,
                            # so it lost every contention fight. Starving a
                            # single-threaded Node server of CPU stretches its GC pauses
                            # and blocks the event loop.
                            #
                            # Deliberately no CPU limit: SSR latency here is far more
                            # sensitive to CFS throttling than the cluster is to this
                            # pod bursting.
                            requests={"cpu": "500m", "memory": nextjs_memory_request},
                            limits={"memory": nextjs_memory_limit},
                        ),
                        env=env_vars,
                        # Both probes previously left timeout_seconds unset, silently
                        # inheriting the 1s default. One second is not a meaningful
                        # health signal for a single-threaded Node server: any GC pause
                        # or burst of event-loop work trips it even though the process
                        # is fine and will answer moments later. In production that
                        # turned GC pauses into pod kills -- 14 container restarts in
                        # 24h across 5 replicas, all exit 137 / "Error" (SIGKILL)
                        # rather than OOMKilled, with memory sitting at only ~400-600MiB
                        # of a 1536Mi limit at the time. Each kill also flapped the pod
                        # out of the service endpoints, concentrating traffic onto the
                        # remaining pods and accelerating their own heap growth.
                        #
                        # A tcp_socket liveness check is the worst fit for this failure
                        # mode -- a blocked event loop cannot accept(), so a
                        # healthy-but-pausing process fails it. Kept, since a genuinely
                        # wedged process should still be replaced, but widened to ~3
                        # minutes of continuous unresponsiveness before a kill -- far
                        # longer than any GC pause.
                        liveness_probe=kubernetes.core.v1.ProbeArgs(
                            tcp_socket=kubernetes.core.v1.TCPSocketActionArgs(
                                port=DEFAULT_NEXTJS_PORT,
                            ),
                            initial_delay_seconds=30,
                            period_seconds=30,
                            failure_threshold=6,
                            timeout_seconds=10,
                        ),
                        readiness_probe=kubernetes.core.v1.ProbeArgs(
                            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                path="/healthcheck",
                                port=DEFAULT_NEXTJS_PORT,
                            ),
                            initial_delay_seconds=15,
                            period_seconds=15,
                            failure_threshold=3,
                            timeout_seconds=5,
                        ),
                        startup_probe=kubernetes.core.v1.ProbeArgs(
                            http_get=kubernetes.core.v1.HTTPGetActionArgs(
                                path="/healthcheck",
                                port=DEFAULT_NEXTJS_PORT,
                            ),
                            initial_delay_seconds=10,
                            period_seconds=10,
                            failure_threshold=30,
                            success_threshold=1,
                            timeout_seconds=5,
                        ),
                    ),
                ],
            ),
        ),
    ),
)

kubernetes.policy.v1.PodDisruptionBudget(
    f"mit-learn-nextjs-{stack_info.name}-pdb",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="mit-learn-nextjs-pdb",
        namespace=learn_namespace,
        labels=k8s_app_labels,
    ),
    spec=kubernetes.policy.v1.PodDisruptionBudgetSpecArgs(
        max_unavailable=1,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels=k8s_app_labels,
        ),
    ),
)

mit_learn_nextjs_service_name = "mit-learn-nextjs"

mit_learn_nextjs_service = kubernetes.core.v1.Service(
    f"mit-learn-nextjs-{stack_info.name}-service-resource",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="mit-learn-nextjs",
        namespace=learn_namespace,
        labels=k8s_app_labels,
        annotations={"pulumi.com/patchForce": "true"},
    ),
    spec=kubernetes.core.v1.ServiceSpecArgs(
        selector=k8s_app_labels,
        ports=[
            kubernetes.core.v1.ServicePortArgs(
                port=DEFAULT_NEXTJS_PORT,
                target_port=DEFAULT_NEXTJS_PORT,
                protocol="TCP",
                name="http",
            )
        ],
        type="ClusterIP",
    ),
    opts=ResourceOptions(
        depends_on=[mit_learn_nextjs_deployment],
    ),
)

gateway = OLEKSGateway(
    f"mit-learn-nextjs-{stack_info.name}-gateway",
    gateway_config=OLEKSGatewayConfig(
        cert_issuer="letsencrypt-production",
        cert_issuer_class="cluster-issuer",
        gateway_name="mit-learn-nextjs-gateway",
        labels=k8s_app_labels,
        namespace=learn_namespace,
        listeners=[
            OLEKSGatewayListenerConfig(
                name="https",
                hostname=nextjs_config.require("domain"),
                port=8443,
                tls_mode="Terminate",
                certificate_secret_name="mit-learn-nextjs-tls",  # noqa: S106  # pragma: allowlist secret
                certificate_secret_namespace=learn_namespace,
            ),
        ],
        routes=[
            OLEKSGatewayRouteConfig(
                backend_service_name=mit_learn_nextjs_service_name,
                backend_service_namespace=learn_namespace,
                backend_service_port=DEFAULT_NEXTJS_PORT,
                hostnames=[nextjs_config.require("domain")],
                name="mit-learn-nextjs-https",
                listener_name="https",
                port=8443,
                filters=[
                    {
                        "type": "ResponseHeaderModifier",
                        "responseHeaderModifier": {
                            "add": [
                                {
                                    "name": "X-Robots-Tag",
                                    "value": "noindex, nofollow",
                                }
                            ]
                        },
                    }
                ],
            ),
        ],
    ),
    opts=ResourceOptions(
        delete_before_replace=True,
    ),
)

export("domain", nextjs_config.require("domain"))
export("image", app_image)
