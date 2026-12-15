"""The mit-learn Next.js frontend in the local k3d cluster.

Its environment is the deployed definition's (src/ol_infrastructure/
applications/mit_learn_nextjs/definition.py) with local bindings, and the
``nextjs:env_vars`` of the developer's gitignored stack file merged over it.
The Deployment and Service are local-dev's own, as decided for this app: the
deployed frontend is a raw Deployment behind Traefik and Fastly, while here it
runs ``next dev`` with hot reload behind APISIX (apisix-routes.yaml, which the
Tiltfile applies). Tilt runs this through local-dev/scripts/pulumi-app-apply.sh.
"""

import os
import sys
from pathlib import Path

import pulumi
import pulumi_kubernetes as k8s
from pulumi import ResourceOptions

from bridge.lib.magic_numbers import DEFAULT_NEXTJS_PORT
from ol_infrastructure.applications.mit_learn_nextjs import definition
from ol_infrastructure.lib.local_dev_program import (
    CA_BUNDLE_FILE,
    MANAGED_BY_LABEL,
    ROOT_DOMAIN_DEFAULT,
    await_policy,
    ca_bundle_mount,
    ca_bundle_volume,
    image_reference,
    k3d_provider,
    merged_env,
    warn_leftover_app_env_local,
)

# The app's Tilt directory, this program's parent.
APP_DIR = Path(__file__).resolve().parents[1]
# mit-learn's namespace, as deployed, where the frontend shares the namespace
# with the API. apply.env names it to pulumi-app-apply.sh.
NAMESPACE = "mit-learn"
NAME = "mitlearn-nextjs"
# `app` is the label the YAML-applied Deployment and Service carried, which
# pulumi-app-apply.sh selects this program's objects by (LOCAL_DEV_APP_SELECTOR
# in apply.env). These keys join the Deployment's immutable selector, so
# changing any of them replaces it on every developer's cluster.
LABELS = {"app": NAME} | MANAGED_BY_LABEL

root_domain = os.environ.get("LOCAL_DEV_ROOT_DOMAIN", ROOT_DOMAIN_DEFAULT)
repository, tag = image_reference("mitodl/mit-learn-nextjs-app", os.environ)
analytics_api = os.environ.get("LOCAL_DEV_ANALYTICS_API_ENABLED") == "true"
learn_ai = os.environ.get("LOCAL_DEV_LEARN_AI_ENABLED") == "true"

bindings = definition.MitLearnNextjsBindings(
    origin=f"https://learn.{root_domain}",
    api_base_url=f"https://api.learn.{root_domain}",
    mitxonline_legacy_base_url=f"https://mitxonline.{root_domain}",
    # Only while the app runs here: unset, the dashboard reports analytics as
    # unavailable rather than calling a host nothing serves.
    analytics_api_base_url=(
        f"https://analytics.learn.{root_domain}" if analytics_api else None
    ),
    # The local mit-learn leaves CSRF_COOKIE_NAME at Django's default; the local
    # learn-ai program sets its own.
    csrf_cookie_name="csrftoken",
    learn_ai_csrf_cookie_name="learn_ai_csrftoken",
    environment_variables={
        # next dev reads these; the deployed runner image sets its own.
        # NODE_ENV is deliberately not set: each image's own ENV (dev:
        # development, runner: production) must win.
        "PORT": str(DEFAULT_NEXTJS_PORT),
        "HOSTNAME": "0.0.0.0",  # noqa: S104
        # Node keeps its bundled roots and adds these: public roots plus the
        # local-dev root, for server-side fetches to the local API hosts.
        "NODE_EXTRA_CA_CERTS": CA_BUNDLE_FILE,
        # The Contact us launcher, only while learn-ai serves the support
        # endpoint the definition points it at.
        **({"NEXT_PUBLIC_FEATURE_contact_us": "True"} if learn_ai else {}),
        **(
            {
                # The dashboard's PostHog flags; the per-learner pages need
                # both. ConfiguredPostHogProvider maps only the exact string
                # "True" to true.
                "NEXT_PUBLIC_FEATURE_b2b_analytics_dashboard": "True",  # pragma: allowlist secret  # noqa: E501
                "NEXT_PUBLIC_FEATURE_b2b_learner_analytics": "True",  # pragma: allowlist secret  # noqa: E501
            }
            if analytics_api
            else {}
        ),
    },
)

# The developer's gitignored stack file, Pulumi.Dev.yaml next to this program
# (pulumi-app-apply.sh creates it on the first apply; the .example lists the
# keys).
stack_config = pulumi.Config("nextjs")
env_vars, override_keys = merged_env(
    "nextjs:env_vars",
    definition.environment_variables(bindings),
    stack_config.get_object("env_vars"),
    root_domain,
)
if override_keys:
    # Key names only, never values: the file may hold secrets.
    sys.stderr.write(f"nextjs:env_vars overrides: {', '.join(override_keys)}\n")
warn_leftover_app_env_local(APP_DIR, "nextjs:env_vars")
# Which image runs is the one input a teammate cannot see from the files.
sys.stderr.write(f"image: {repository}:{tag}\n")

opts = ResourceOptions(providers=[k3d_provider()], transforms=[await_policy])

deployment = k8s.apps.v1.Deployment(
    NAME,
    metadata=k8s.meta.v1.ObjectMetaArgs(name=NAME, namespace=NAMESPACE, labels=LABELS),
    spec=k8s.apps.v1.DeploymentSpecArgs(
        replicas=1,
        selector=k8s.meta.v1.LabelSelectorArgs(match_labels=LABELS),
        template=k8s.core.v1.PodTemplateSpecArgs(
            metadata=k8s.meta.v1.ObjectMetaArgs(labels=LABELS),
            spec=k8s.core.v1.PodSpecArgs(
                containers=[
                    k8s.core.v1.ContainerArgs(
                        name="nextjs",
                        image=f"{repository}:{tag}",
                        image_pull_policy="IfNotPresent",
                        ports=[
                            k8s.core.v1.ContainerPortArgs(
                                container_port=DEFAULT_NEXTJS_PORT, name="http"
                            )
                        ],
                        env=[
                            k8s.core.v1.EnvVarArgs(name=name, value=value)
                            for name, value in env_vars.items()
                        ],
                        resources=k8s.core.v1.ResourceRequirementsArgs(
                            requests={"cpu": "100m", "memory": "512Mi"},
                            # next dev (turbopack) needs far more headroom than
                            # the production standalone server. 4Gi OOM-killed
                            # the pod during on-demand page compiles; measured
                            # peak over ~21h of use is ~4.3Gi (avg ~3.6Gi), so
                            # 6Gi clears the transient spikes.
                            limits={
                                "memory": stack_config.get("memory_limit") or "6Gi"
                            },
                        ),
                        readiness_probe=k8s.core.v1.ProbeArgs(
                            http_get=k8s.core.v1.HTTPGetActionArgs(
                                path="/", port=DEFAULT_NEXTJS_PORT
                            ),
                            initial_delay_seconds=15,
                            period_seconds=10,
                            # The first request to `next dev` triggers an
                            # on-demand compile that can take tens of seconds;
                            # readiness failures only delay traffic until it
                            # finishes.
                            timeout_seconds=60,
                            failure_threshold=20,
                        ),
                        volume_mounts=[ca_bundle_mount()],
                    )
                ],
                volumes=[ca_bundle_volume()],
            ),
        ),
    ),
    opts=opts,
)

k8s.core.v1.Service(
    NAME,
    metadata=k8s.meta.v1.ObjectMetaArgs(name=NAME, namespace=NAMESPACE, labels=LABELS),
    spec=k8s.core.v1.ServiceSpecArgs(
        selector=LABELS,
        ports=[
            k8s.core.v1.ServicePortArgs(
                name="http", port=DEFAULT_NEXTJS_PORT, target_port="http"
            )
        ],
    ),
    opts=opts,
)
