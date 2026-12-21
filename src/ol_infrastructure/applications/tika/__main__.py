"""Create the resources needed to run a tika server.  # noqa: D200"""

import hashlib
import json
from pathlib import Path

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import Config, ResourceOptions

from bridge.lib.versions import TIKA_CHART_VERSION
from bridge.secrets.sops import read_yaml_secrets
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
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    check_cluster_namespace,
    setup_k8s_provider,
)
from ol_infrastructure.lib.ol_types import (
    Application,
    BusinessUnit,
    K8sAppLabels,
    Product,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)
from ol_infrastructure.lib.vault import setup_vault_provider

##################################
##    Setup + Config Retrival   ##
##################################

stack_info = parse_stack()
tika_config = Config("tika")

# MIT Learn's Tika (the QA and Production stacks) runs in the applications
# cluster. The data platform's (the platform.QA and platform.Production stacks)
# runs in the data cluster, beside Dagster, its only deployed caller. The platform
# OCRs scanned PDFs (X-Tika-PDFOcrStrategy: auto) and Learn doesn't. In the 7 days
# after the platform switched to OCR on 2026-12-02, the shared Tika's forked
# parser restarted 246 times, against 0 to 28 a week before, and Learn stored 62
# OCW files without text after its 60s timeout, against 0 to 4 a week. A Tika on
# other nodes keeps that CPU load and those restarts off Learn's.
cluster_name = tika_config.get("cluster") or "applications"
cluster_stack = make_stack_reference(projects.EKS, f"{cluster_name}.{stack_info.name}")
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

# Load X-Access-Token from secrets. Learn's and the platform's stacks for an
# environment read the same file, and each writes it into its own Secret and
# consumer, so a rotation needs both the pulumi-tika and pulumi-tika-platform
# pipelines.
x_access_token = read_yaml_secrets(Path(f"tika/tika.{stack_info.env_suffix}.yaml"))[
    "x_access_token"
]

if Config("vault_server").get("env_namespace"):
    setup_vault_provider()

# Store the access token in vault. Both Tikas take the same token, and only
# Learn's stacks write it: a second stack managing the same path would delete it
# for both when either stack's secret is replaced or destroyed.
if tika_config.get_bool("write_vault_token", default=True):
    vault.generic.Secret(
        "tika-server-x-access-token-vault-secret",
        path="secret-operations/tika/access-token",
        data_json=json.dumps({"value": x_access_token}),
    )

###################################
#   Kubernetes Deployment (K8S)   #
###################################

# Setup K8s namespaces
tika_namespace = "tika"
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(tika_namespace, ns)
)

# K8s labels for Tika
k8s_global_labels = K8sAppLabels(
    application=Application.tika,
    service=Services.tika,
    product=Product.data,
    ou=BusinessUnit.operations,
    source_repository="https://apache.jfrog.io/artifactory/tika",
    stack=stack_info,
).model_dump()

tika_k8s_domain = tika_config.require("k8s_domain")

# The X-Access-Token, as the ApisixConsumer below reads it. The ingress
# controller takes a key-auth consumer's key from the Secret's `key` field.
tika_access_token_secret = kubernetes.core.v1.Secret(
    f"tika-access-token-secret-{stack_info.env_suffix}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="tika-access-token",
        namespace=tika_namespace,
        labels=k8s_global_labels | {"ol.mit.edu/application": "tika"},
    ),
    string_data={
        "key": x_access_token,
    },
    opts=ResourceOptions(
        delete_before_replace=True,
    ),
)

# The route used to compare the token in a serverless-pre-function, which put
# it in the ApisixRoute spec where anything allowed to list routes could read
# it. A key-auth consumer keeps it in the Secret. APISIX names the consumer
# "<namespace>_<name>" (apisix-ingress-controller's ComposeConsumerName).
tika_consumer_name = "tika"
tika_consumer_username = f"{tika_namespace}_{tika_consumer_name}"
tika_apisix_consumer = kubernetes.apiextensions.CustomResource(
    f"tika-apisix-consumer-{stack_info.env_suffix}",
    api_version="apisix.apache.org/v2",
    kind="ApisixConsumer",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=tika_consumer_name,
        namespace=tika_namespace,
        labels=k8s_global_labels | {"ol.mit.edu/application": "tika"},
    ),
    spec={
        "ingressClassName": tika_config.get("apisix_ingress_class") or "apache-apisix",
        "authParameter": {
            "keyAuth": {"secretRef": {"name": "tika-access-token"}},
        },
    },
    opts=ResourceOptions(depends_on=[tika_access_token_secret]),
)

# How long one parse may run. A scanned PDF's OCR takes about 6.7s a page, so
# 300s cut off scans over ~45 pages. The platform's clients (ol-data-platform's
# TikaResource and ol_dlt.tika) wait 900s, under this budget, so they give up
# first and read the PDF again without OCR; if Tika's watchdog stopped the parse
# first, its restart would answer every request on the pod with a 502. The
# clients send TCP keepalives so the NLB in front of APISIX, which drops a flow
# after 350s with no packets, keeps the connection open. The APISIX read
# timeout and the preStop drain below sit above this budget.
tika_task_timeout_seconds = 960
tika_gateway_timeout_seconds = tika_task_timeout_seconds + 30
# The chart mounts this as /tika-config/tika-config.xml and passes it with -c.
# Only the server's task timeout is set; parsers keep Tika's defaults.
tika_server_config = (
    "<properties><server><params>"
    f"<taskTimeoutMillis>{tika_task_timeout_seconds * 1000}</taskTimeoutMillis>"
    "</params></server></properties>"
)

# The chart exposes neither lifecycle hooks nor the grace period. On SIGTERM the
# Tika watchdog's shutdown hook force-kills the forked server, so a scale-down
# would drop every in-flight parse. The preStop sleep runs before SIGTERM and
# keeps the pod serving those parses (up to the APISIX read timeout) after it
# has left the Service endpoints.
tika_prestop_sleep_seconds = tika_gateway_timeout_seconds


def tika_release(
    name: str,
    namespace: str,
    k8s_domain: str,
    autoscaling: dict[str, object],
) -> None:
    """Deploy one Tika: the Helm release, its TLS certificate and its APISIX route.

    :param name: the Helm release, which the chart also gives the Deployment and
        Service
    :param namespace: the namespace the release runs in
    :param k8s_domain: the host APISIX routes to it
    :param autoscaling: the chart's `autoscaling` values
    """
    application_labels = k8s_global_labels | {"ol.mit.edu/application": name}
    tls_secret_name = f"{name}-tls-pair"  # pragma: allowlist secret
    OLCertManagerCert(
        f"ol-{name}-tls-cert-{stack_info.env_suffix}",
        cert_config=OLCertManagerCertConfig(
            application_name=name,
            k8s_namespace=namespace,
            k8s_labels=k8s_global_labels,
            create_apisixtls_resource=True,
            apisixtls_ingress_class=tika_config.get("apisix_ingress_class")
            or "apache-apisix",
            dest_secret_name=tls_secret_name,
            dns_names=[k8s_domain],
        ),
    )

    helm_release = kubernetes.helm.v3.Release(
        f"{name}-{stack_info.env_suffix}-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            name=name,
            chart="tika",
            version=TIKA_CHART_VERSION,
            namespace=namespace,
            cleanup_on_fail=True,
            max_history=10,
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://apache.jfrog.io/artifactory/tika",
            ),
            values={
                "commonLabels": k8s_global_labels,
                "autoscaling": autoscaling,
                # The HTTP server runs in the forked TikaServerProcess, so while the
                # watchdog restarts it (1-24s, measured 2026-10-02) the port refuses
                # connections. The chart default needs 5s x 20 failures (100s) to
                # mark a pod unready, longer than any of those restarts; a refused
                # connection fails instantly, so this takes ~6s. The timeout keeps
                # the chart's 30s because loaded pods have answered `/` slower than
                # that (18 "deadline exceeded" probe events in the 14 days to
                # 2026-10-21); a shorter one could pull every busy pod at once.
                # Liveness keeps the chart's lenient default so a restart isn't a
                # kill.
                "readinessProbe": {
                    "periodSeconds": 2,
                    "timeoutSeconds": 30,
                    "failureThreshold": 3,
                },
                "service": {
                    "type": "ClusterIP",
                    "port": 9998,
                },
                # Idle most of the day, then batch jobs pin every pod. The chart's
                # default limits.cpu of 2 merges under these values unless
                # overridden; at 2 cores pods were CFS-throttled in ~60% of
                # periods during the 2026-10-02 backfill and the parser watchdog
                # restarted the forked JVM on TIMEOUT. 4 cores lets a burst finish.
                "resources": {
                    "requests": {
                        "cpu": "1",
                        "memory": "6Gi",  # java never gives it back
                    },
                    "limits": {
                        "cpu": "4",
                        "memory": "6Gi",
                    },
                },
                "tikaConfig": tika_server_config,
                # The chart's pod template doesn't hash its ConfigMap, so a config
                # change alone would not restart the pods.
                "podAnnotations": {
                    "ol.mit.edu/tika-config-sha256": hashlib.sha256(
                        tika_server_config.encode()
                    ).hexdigest(),
                },
                # By default the JVM's container-aware ergonomics only give the
                # heap 25% of the container memory limit, leaving the rest
                # unclaimed while Metaspace/direct memory have no cap and can grow
                # unbounded. That combination lets a single large document balloon
                # off-heap and get the whole container OOMKilled by the kernel
                # rather than the JVM raising a catchable OutOfMemoryError.
                # Budget the JVM at 2048Mi heap + 320Mi metaspace + 320Mi direct
                # memory (2688Mi). The rest of the container limit is headroom
                # outside the JVM: Tika's default PDF OCR strategy is AUTO, which
                # auto-invokes the `tesseract` binary as a native subprocess for
                # scanned/image PDF pages, and that subprocess's memory isn't
                # bounded by any JAVA_TOOL_OPTIONS flag.
                # 2026-10-14: heap 1152m->2g, limit 4Gi->6Gi. With the 1152m heap,
                # on 2026-10-02 the watchdog restarted the forked parser 128 times
                # with status ERROR and Tika logged 276 "OutOfMemoryError: Java
                # heap space" lines. Container RSS peaked at ~3970Mi of 4Gi in the
                # 30 days to 2026-10-14, so the heap could only grow if the limit
                # did. The extra 2Gi covers the 896Mi heap increase and
                # keeps the ~2.3Gi non-JVM headroom the 4Gi limit was sized for.
                "env": [
                    {
                        "name": "JAVA_TOOL_OPTIONS",
                        "value": (
                            "-Xmx2g -XX:MaxMetaspaceSize=320m "
                            "-XX:MaxDirectMemorySize=320m"
                        ),
                    },
                ],
            },
            skip_await=False,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
        ),
    )

    kubernetes.apps.v1.DeploymentPatch(
        f"{name}-{stack_info.env_suffix}-graceful-shutdown-patch",
        metadata=kubernetes.meta.v1.ObjectMetaPatchArgs(
            name=name,
            namespace=namespace,
            annotations={"pulumi.com/patchForce": "true"},
        ),
        spec=kubernetes.apps.v1.DeploymentSpecPatchArgs(
            template=kubernetes.core.v1.PodTemplateSpecPatchArgs(
                spec=kubernetes.core.v1.PodSpecPatchArgs(
                    termination_grace_period_seconds=tika_prestop_sleep_seconds + 30,
                    containers=[
                        kubernetes.core.v1.ContainerPatchArgs(
                            name="tika",
                            lifecycle=kubernetes.core.v1.LifecyclePatchArgs(
                                pre_stop=kubernetes.core.v1.LifecycleHandlerPatchArgs(
                                    sleep=kubernetes.core.v1.SleepActionPatchArgs(
                                        seconds=tika_prestop_sleep_seconds
                                    )
                                )
                            ),
                        )
                    ],
                )
            )
        ),
        opts=ResourceOptions(depends_on=[helm_release]),
    )

    # Endpoint granularity on the route gives APISIX one node per pod, so its
    # default retries now apply. Nginx treats PUT as idempotent, so a parse that hit
    # the read timeout would be re-sent and start a second heavy parse on
    # another pod while Tika is already overloaded. Callers own retrying.
    OLApisixUpstream(
        name=f"{name}-apisix-upstream-{stack_info.env_suffix}",
        upstream_config=OLApisixUpstreamConfig(
            service_name=name,
            k8s_namespace=namespace,
            k8s_labels=application_labels,
            retries=0,
        ),
    )

    shared_plugins = OLApisixSharedPlugins(
        name=f"{name}-apisix-shared-plugins-{stack_info.env_suffix}",
        plugin_config=OLApisixSharedPluginsConfig(
            application_name=name,
            resource_suffix="shared-plugins",
            k8s_namespace=namespace,
            k8s_labels=application_labels,
            # Tika is called server-to-server with an X-Access-Token header (see
            # the route below); no browser page ever fetches it, so it needs no
            # Access-Control-* headers.  An empty list attaches no cors plugin.
            cors_allow_origins=[],
            enable_defaults=True,
        ),
    )

    # Both Tikas take the same X-Access-Token, the key of the tika consumer, so a
    # client needs only the host changed.
    OLApisixRoute(
        name=f"{name}-apisix-route-{stack_info.env_suffix}",
        k8s_namespace=namespace,
        k8s_labels=application_labels,
        ingress_class_name=tika_config.get("apisix_ingress_class") or "apache-apisix",
        route_configs=[
            OLApisixRouteConfig(
                route_name=f"{name}-all",
                priority=10,
                shared_plugin_config_name=shared_plugins.resource_name,
                # Tika can take a while to process large files
                timeout_send=f"{tika_gateway_timeout_seconds}s",
                # A slow parse hits the read timeout, not the send timeout. Left
                # at the 60s default, the gateway answers 504 long before the
                # client's own timeout. Set above Tika's task timeout so the
                # client or Tika ends a slow parse, not the gateway.
                timeout_read=f"{tika_gateway_timeout_seconds}s",
                plugins=[
                    OLApisixPluginConfig(
                        name="key-auth",
                        config={
                            "header": "X-Access-Token",
                            "hide_credentials": True,
                        },
                    ),
                    # key-auth accepts any consumer's key in the cluster, e.g.
                    # learn-ai's canvas agent; only Tika's own may pass here.
                    OLApisixPluginConfig(
                        name="consumer-restriction",
                        config={"whitelist": [tika_consumer_username]},
                    ),
                ],
                hosts=[k8s_domain],
                paths=["/*"],
                backend_service_name=name,
                backend_service_port=9998,
                # With "service" granularity APISIX reuses keepalive connections
                # to the ClusterIP that conntrack has pinned to one pod, so a pod
                # that is unready or in its preStop sleep keeps getting new
                # parses. Resolving to pod IPs lets APISIX drop it from the
                # upstream.
                backend_resolve_granularity="endpoint",
            ),
        ],
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[helm_release, tika_apisix_consumer],
        ),
    )


# Batch callers (Learn's import_all_mit_edx_files and OCW; the platform's Dagster
# extraction and dlt sources) aren't coordinated. On 2026-10-20 an ~11h Dagster
# batch ran three fixed replicas at 2-3 cores each, then at their 4-core limit
# for the last ~3h; that day had 179 parser TIMEOUTs and two OOMKills. Enabling
# the chart's HPA also drops `replicas` from the Deployment, which Helm's
# three-way merge would otherwise reset on every upgrade. Utilization is relative
# to the 1-core request, so 200% is 2 cores per pod. Memory is left out: in that
# batch it rose and fell with CPU, so it adds no earlier signal. The default
# scale-down behavior (300s stabilization) is kept; the chart can't set
# `behavior`. Learn's maxReplicas 12: in the 30 days to 2026-12-01 the HPA sat at
# its old ceiling of 6 on about 9 days, with tika CPU peaking at ~14 cores. The
# platform's stacks set fewer, since its load comes in batches.
tika_release(
    "tika",
    tika_namespace,
    tika_k8s_domain,
    autoscaling={
        "enabled": True,
        "minReplicas": tika_config.get_int("min_replicas") or 3,
        "maxReplicas": tika_config.get_int("max_replicas") or 12,
        "targetCPUUtilizationPercentage": 200,
        "targetMemoryUtilizationPercentage": 0,
    },
)

# The data cluster also runs user-spawned notebooks (jupyter-data, marimo), and
# Tika itself checks no token: only the APISIX route does. So the platform's
# stacks admit traffic to Tika only from the APISIX gateway pods, whose labels
# the EKS stack sets (labelsOverride in infrastructure/aws/eks/apisix_definition.py).
# Kubelet probes come from the node, which NetworkPolicy always admits.
if tika_config.get_bool("gateway_only_ingress", default=False):
    kubernetes.networking.v1.NetworkPolicy(
        f"tika-gateway-only-ingress-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name="tika-gateway-only-ingress",
            namespace=tika_namespace,
            labels=k8s_global_labels,
        ),
        spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
            pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                match_labels={
                    "app.kubernetes.io/name": "tika",
                    "app.kubernetes.io/instance": "tika",
                },
            ),
            policy_types=["Ingress"],
            ingress=[
                kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                    from_=[
                        kubernetes.networking.v1.NetworkPolicyPeerArgs(
                            namespace_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                match_labels={
                                    "kubernetes.io/metadata.name": "operations"
                                },
                            ),
                            pod_selector=kubernetes.meta.v1.LabelSelectorArgs(
                                match_labels={
                                    "app.kubernetes.io/name": "apache-apisix",
                                    "app.kubernetes.io/component": "gateway",
                                },
                            ),
                        )
                    ],
                    ports=[kubernetes.networking.v1.NetworkPolicyPortArgs(port=9998)],
                )
            ],
        ),
    )
