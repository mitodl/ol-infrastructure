"""Create the resources needed to run a codejail service.  # noqa: D200"""

import json
import os

import pulumi_kubernetes as kubernetes
from pulumi import Config

from bridge.lib.magic_numbers import CODEJAIL_SERVICE_PORT
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import (
    cached_image_uri,
    check_cluster_namespace,
    setup_k8s_provider,
)
from ol_infrastructure.lib.ol_types import (
    AlertTier,
    BusinessUnit,
    Component,
    K8sGlobalLabels,
    Services,
)
from ol_infrastructure.lib.pulumi_helper import (
    make_stack_reference,
    parse_stack,
)

stack_info = parse_stack()
codejail_config = Config("codejail")

target_cluster = codejail_config.require("target_cluster")
cluster_stack = make_stack_reference(
    projects.EKS, f"{target_cluster}.{stack_info.name}"
)
edxapp_stack = make_stack_reference(
    projects.EDXAPP, f"{stack_info.env_prefix}.{stack_info.name}"
)

env_name = f"{stack_info.env_prefix}-{stack_info.env_suffix}"

codejail_labels = K8sGlobalLabels(
    service=Services.codejail,
    ou=BusinessUnit(codejail_config.require("business_unit")),
    stack=stack_info,
)
k8s_global_labels = codejail_labels.model_dump()

# Runs a trivial program through the service's own code-exec endpoint, the same
# path edxapp uses, and fails unless it comes back with the right result. A pod
# that can't run jailed code (e.g. leftover sandbox processes hold its whole
# process quota) gets restarted instead of failing every request sent to it.
LIVENESS_PROBE_PAYLOAD = json.dumps(
    {
        "code": "x = 1",
        "globals_dict": {},
        "python_path": [],
        "limit_overrides_context": None,
        "slug": "liveness-probe",
        # Images built before codejailservice's unsafely key was made optional
        # reject a request without it.
        "unsafely": False,
    }
)
LIVENESS_PROBE_SCRIPT = f"""\
import json, urllib.parse, urllib.request
body = urllib.parse.urlencode({{"payload": {LIVENESS_PROBE_PAYLOAD!r}}}).encode()
result = json.load(urllib.request.urlopen(
    "http://localhost:{CODEJAIL_SERVICE_PORT}/api/v0/code-exec", body, timeout=9
))
raise SystemExit(result["emsg"] is not None or result["globals_dict"].get("x") != 1)
"""

setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

# Figure out the namespace and ensure it exists in the cluster
namespace = f"{stack_info.env_prefix}-openedx"
cluster_stack.require_output("namespaces").apply(
    lambda ns: check_cluster_namespace(namespace, ns)
)

# Ensure that the docker image digest is set in the environment
if "CODEJAIL_DOCKER_IMAGE_DIGEST" not in os.environ:
    msg = "Environment variable CODEJAIL_DOCKER_IMAGE_DIGEST is not set. "
    raise OSError(msg)
CODEJAIL_DOCKER_IMAGE_DIGEST = os.environ["CODEJAIL_DOCKER_IMAGE_DIGEST"]
codejail_image = cached_image_uri(f"mitodl/codejail@{CODEJAIL_DOCKER_IMAGE_DIGEST}")

app_labels = k8s_global_labels | {
    "ol.mit.edu/application": "codejail",
}
# app_labels is the Deployment and Service selector, and a Deployment selector is
# immutable, so the component and alert tier go on the Deployment's metadata and
# pod template only. Code problems cannot be graded while codejail is down, so it
# pages.
workload_labels = (
    app_labels
    | codejail_labels.model_copy(
        update={"component": Component.api, "alert_tier": AlertTier.page}
    ).model_dump()
)

codejail_deployment = kubernetes.apps.v1.Deployment(
    f"codejail-deployment-{env_name}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="codejail",
        labels=workload_labels,
        namespace=namespace,
    ),
    spec=kubernetes.apps.v1.DeploymentSpecArgs(
        replicas=codejail_config.get_int("replicas") or 1,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels=app_labels,
        ),
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels=workload_labels,
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                # Jailed code runs in this pod, and a mounted token is readable
                # by every user in it. codejail never calls the Kubernetes API.
                automount_service_account_token=False,
                # A user namespace per pod gives its UIDs their own host range,
                # so the per-UID process limit on jailed code (RLIMIT_NPROC)
                # counts only this pod's processes, not every codejail pod's on
                # the node.
                host_users=False,
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="codejail",
                        image=codejail_image,
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={
                                "cpu": "100m",
                                "memory": "256Mi",
                            },
                            limits={
                                "memory": "265Mi",
                            },
                        ),
                        env=[
                            kubernetes.core.v1.EnvVarArgs(
                                name="FLASK_CODEJAILSERVICE_HOST",
                                value="0.0.0.0",  # noqa: S104
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="FLASK_CODEJAILSERVICE_PORT",
                                value=str(CODEJAIL_SERVICE_PORT),
                            ),
                        ],
                        ports=[
                            kubernetes.core.v1.ContainerPortArgs(
                                container_port=CODEJAIL_SERVICE_PORT,
                                name="http",
                            ),
                        ],
                        liveness_probe=kubernetes.core.v1.ProbeArgs(
                            exec_=kubernetes.core.v1.ExecActionArgs(
                                command=["python", "-c", LIVENESS_PROBE_SCRIPT],
                            ),
                            initial_delay_seconds=30,
                            period_seconds=30,
                            # Both gunicorn workers may be busy with runs of up
                            # to REALTIME (4 s) when the probe arrives.
                            timeout_seconds=10,
                            failure_threshold=3,
                        ),
                    ),
                ],
            ),
        ),
    ),
)

# The service only answers code-exec requests from edxapp in its own namespace
# and never opens connections of its own, so the pod gets no egress. Jailed code
# shares the pod's network, so this also keeps it off the network. Enforced only
# on clusters with eks:enable_network_policy.
codejail_network_policy = kubernetes.networking.v1.NetworkPolicy(
    f"codejail-network-policy-{env_name}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="codejail",
        labels=app_labels,
        namespace=namespace,
    ),
    spec=kubernetes.networking.v1.NetworkPolicySpecArgs(
        pod_selector=kubernetes.meta.v1.LabelSelectorArgs(match_labels=app_labels),
        policy_types=["Ingress", "Egress"],
        ingress=[
            kubernetes.networking.v1.NetworkPolicyIngressRuleArgs(
                from_=[
                    kubernetes.networking.v1.NetworkPolicyPeerArgs(
                        pod_selector=kubernetes.meta.v1.LabelSelectorArgs(),
                    )
                ],
                ports=[
                    kubernetes.networking.v1.NetworkPolicyPortArgs(
                        port=CODEJAIL_SERVICE_PORT,
                        protocol="TCP",
                    )
                ],
            )
        ],
        egress=[],
    ),
)

codejail_service = kubernetes.core.v1.Service(
    f"codejail-service-{env_name}",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name="codejail",
        labels=app_labels,
        namespace=namespace,
    ),
    spec=kubernetes.core.v1.ServiceSpecArgs(
        type="ClusterIP",
        selector=app_labels,
        ports=[
            kubernetes.core.v1.ServicePortArgs(
                port=CODEJAIL_SERVICE_PORT,
                target_port=CODEJAIL_SERVICE_PORT,
                name="http",
            ),
        ],
    ),
)
