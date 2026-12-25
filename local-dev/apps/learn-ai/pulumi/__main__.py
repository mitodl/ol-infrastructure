"""learn-ai in the local k3d cluster, from the deployed definition.

The same ``definition.*`` calls as src/ol_infrastructure/applications/learn_ai/
__main__.py, with bindings for k3d: environment from LOCAL_ENV_DEFAULTS with
the ``env_vars`` of the developer's gitignored stack file merged over it, a
Secret with local values (secrets.yaml) for variables deployed stacks read from
Vault, the image Tilt built (or the published one without a checkout),
laptop sizing with the memory limits from that stack file, a pre-deploy Job
that migrates and creates the cache tables, and the gateway's OIDC resources,
shared plugins, routes and canvas-agent consumer. Local only: that Secret, and
a model stub (../llm-stub/server.py, with its Deployment, Service and
ConfigMap) learn-ai calls until the stack file picks a model backend. Tilt runs
this through local-dev/scripts/pulumi-app-apply.sh.
"""

import hashlib
import json
import os
import sys
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

import pulumi
import pulumi_kubernetes as k8s
from pulumi import ResourceOptions
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

from local_dev.program import (
    LOCAL_CA_ISSUER,
    MANAGED_BY_LABEL,
    ROOT_DOMAIN_DEFAULT,
    await_policy,
    ca_bundle_env,
    ca_bundle_mount,
    ca_bundle_volume,
    frontend_slot_origins,
    image_reference,
    k3d_provider,
    manifest,
    merged_env,
    secrets_hash,
    start_after_live_update,
    warn_leftover_app_env_local,
)
from ol_infrastructure.applications.learn_ai import definition
from ol_infrastructure.applications.learn_ai.vault_secrets import secret_env_names
from ol_infrastructure.components.services.apisix import (
    OLApisixOIDCResources,
    OLApisixRoute,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.k8s import OLApplicationK8s
from ol_infrastructure.lib.ol_types import BusinessUnit, K8sGlobalLabels, Services
from ol_infrastructure.lib.pulumi_helper import parse_stack
from ol_infrastructure.lib.secret_env import local_secret_data

# The app's Tilt directory (secrets.yaml), this program's parent.
APP_DIR = Path(__file__).resolve().parents[1]
SECRET_NAME = "learn-ai-secrets"  # noqa: S105  # pragma: allowlist secret
ENV_SUFFIX = "dev"
IMAGE_REPOSITORY = "mitodl/learn-ai-app"
# The deployed label set (environment comes out as the stack's "dev"), plus
# MANAGED_BY_LABEL. These keys join every Deployment's immutable selector, so
# changing any of them replaces every Deployment on every developer's cluster.
LABELS = (
    K8sGlobalLabels(
        ou=BusinessUnit.mit_learn, service=Services.mit_learn, stack=parse_stack()
    ).model_dump()
    | MANAGED_BY_LABEL
)

LLM_STUB_NAME = "learn-ai-llm-stub"
LLM_STUB_PORT = 8099
# The org's Python base, which learn-ai's own image starts from. Not learn-ai's
# image: with a checkout, every rebuild would roll the stub for nothing.
LLM_STUB_IMAGE = (
    "mitodl/ol-python-base:3.14"
    "@sha256:dc53d5c041fec52b30cd9be8a8fdbb777730773d1f3eb3d0bd9ca7d832268b62"
)
# The base image's mitodl user; the image itself runs as root.
LLM_STUB_USER = 1000
LLM_STUB_URL = (
    f"http://{LLM_STUB_NAME}.{definition.NAMESPACE}.svc.cluster.local:"
    f"{LLM_STUB_PORT}/v1"
)
LLM_STUB_LABELS = LABELS | {
    "ol.mit.edu/application": "learn-ai",
    "ol.mit.edu/component": "llm-stub",
}


def model_backend(env_vars: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    """Return a name for learn-ai's model backend and the variables it needs.

    ``env_vars`` is the stack file's ``learn_ai:env_vars``. LiteLLM sends every
    ``openai/`` model to OPENAI_BASE_URL when it is set, so the stub needs only
    that; the Secret's placeholder OPENAI_API_KEY satisfies LiteLLM, which
    refuses an empty key whatever the URL. LiteLLM reads OPENAI_BASE_URL before
    OPENAI_API_BASE, so a developer's OPENAI_API_BASE also keeps the stub's URL
    out. learn-ai's proxy (AI_PROXY_CLASS) passes its own URL on every call.

    An empty value for any of these keys stops the apply. An empty
    OPENAI_API_KEY would override the Secret's placeholder, so LiteLLM would
    refuse every call; an empty backend key would turn the stub off while
    LiteLLM and learn-ai read it as unset, sending the placeholder key to
    OpenAI.
    """
    backend_keys = ("OPENAI_BASE_URL", "OPENAI_API_BASE", "AI_PROXY_CLASS")
    for key in ("OPENAI_API_KEY", *backend_keys):
        if key in env_vars and not env_vars[key]:
            msg = (
                f"{key} in learn_ai:env_vars is empty; remove it to use the "
                "local model stub, or set a value"
            )
            raise ValueError(msg)
    for key in backend_keys:
        if key in env_vars:
            return f"{key} from env_vars", {}
    if "OPENAI_API_KEY" in env_vars:
        return "OpenAI", {}
    return (
        "local stub (set OPENAI_API_KEY in learn_ai:env_vars for OpenAI)",
        {"OPENAI_BASE_URL": LLM_STUB_URL},
    )


root_domain = os.environ.get("LOCAL_DEV_ROOT_DOMAIN", ROOT_DOMAIN_DEFAULT)
repository, tag = image_reference(IMAGE_REPOSITORY, os.environ)
# The developer's gitignored stack file, Pulumi.Dev.yaml next to this program
# (pulumi-app-apply.sh creates it on the first apply; the .example lists the
# keys). `env_vars` is the deployed stacks' key; the four memory limits are
# local keys in the same style.
stack_config = pulumi.Config("learn_ai")
developer_env = stack_config.get_object("env_vars") or {}
backend, backend_env = model_backend(developer_env)
# Values for a developer's cluster, applied over definition.LOCAL_AND_DEPLOYED_ENV
# and under the stack file's `learn_ai:env_vars`; `env_vars` means the same in
# the deployed stacks' files.
LOCAL_ENV_DEFAULTS = {
    "DJANGO_SETTINGS_MODULE": "main.settings",
    "MITOL_APP_BASE_URL": f"https://ai.learn.{root_domain}",
    # learn-ai's system checks refuse to run, migrate included, without the
    # keyring anonymous users' trace ids hash under. A local-only placeholder.
    "OL_LLM_ANONYMOUS_ID_KEYRING": json.dumps(
        {"current": "1", "keys": {"1": "local-dev-anonymous-id-key"}}
    ),  # pragma: allowlist secret
    "MITOL_DB_DISABLE_SSL": "True",
    "MITOL_USE_S3": "False",
    "USE_X_FORWARDED_HOST": "True",
    "USE_X_FORWARDED_PORT": "True",
    # The ca_bundle_mount() below: public roots plus the local-dev root, so
    # inter-pod HTTPS to the local TLS endpoints verifies.
    **ca_bundle_env(),
    # Keycloak/OIDC
    "KEYCLOAK_BASE_URL": f"https://sso.ol.{root_domain}",
    "KEYCLOAK_REALM_NAME": "olapps",
    # Valkey: this app's logical DBs are 8 and 9. Each app needs its own, or
    # Celery and RedBeat pick up another app's tasks; the allocation is listed
    # under Shared Valkey in local-dev/ARCHITECTURE.md.
    "REDIS_URL": "redis://valkey.local-infra.svc.cluster.local:6379/8",
    "REDIS_DOMAIN": "redis://valkey.local-infra.svc.cluster.local:6379/8",
    "CELERY_BROKER_URL": "redis://valkey.local-infra.svc.cluster.local:6379/9",
    # mit-learn API (for AI to call back)
    "MIT_LEARN_API_PROXY_BASE_URL": (
        "http://mitlearn-webapp.mit-learn.svc.cluster.local:8060/api/"
    ),
    # Email (Mailpit); settings reads the MITOL_EMAIL_* prefix
    "MITOL_EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
    "MITOL_EMAIL_HOST": "mailpit.local-infra.svc.cluster.local",
    "MITOL_EMAIL_PORT": "1025",
    "MITOL_EMAIL_TLS": "False",
    # settings.py requires the Mailgun settings unconditionally, even when
    # sending through SMTP. Stub values: Mailpit handles all email locally.
    # MAILGUN_KEY is in secrets.yaml.
    "MAILGUN_SENDER_DOMAIN": f"ol.{root_domain}",
    "MAILGUN_FROM_EMAIL": f"MIT Learn AI <noreply@ol.{root_domain}>",
    # The support agent files a stub ticket instead of calling Zendesk, whose
    # OAuth client is unset in secrets.yaml.
    "AI_ZENDESK_STUB_MODE": "True",
    "MITOL_COOKIE_NAME": "learn-ai-auth",
    "MITOL_COOKIE_DOMAIN": f".{root_domain}",
    # learn-ai is also served at api.learn.<root>/ai/*, the host where mit-learn
    # sets sessionid/csrftoken on .learn.<root>. Own names keep the two apps'
    # Django cookies apart, as in RC and production. The CSRF cookie sits on
    # .learn.<root> so the frontend on learn.<root> can read it.
    "SESSION_COOKIE_NAME": "session_learn_ai",
    "CSRF_COOKIE_NAME": "learn_ai_csrftoken",
    "CSRF_COOKIE_DOMAIN": f".learn.{root_domain}",
    "CSRF_TRUSTED_ORIGINS": json.dumps(
        [
            f"https://ai.learn.{root_domain}",
            f"https://learn.{root_domain}",
            f"https://api.learn.{root_domain}",
            f"https://ai-sandbox.learn.{root_domain}",
            *frontend_slot_origins(root_domain),
        ]
    ),
    # Hosts /http/login/?next= may return to; the setting's default is the
    # production hosts. The local counterparts of QA's list (sandbox, Learn, Open
    # edX, MITx Online), plus ai.learn itself and Learn's worktree slots.
    "LOGIN_REDIRECT_ALLOWED_HOSTS": json.dumps(
        [
            f"ai.learn.{root_domain}",
            f"ai-sandbox.learn.{root_domain}",
            f"learn.{root_domain}",
            f"lms.{root_domain}",
            f"mitxonline.{root_domain}",
            *(
                origin.removeprefix("https://")
                for origin in frontend_slot_origins(root_domain)
            ),
        ]
    ),
    **backend_env,
}
env_vars, override_keys = merged_env(
    "learn_ai:env_vars", LOCAL_ENV_DEFAULTS, developer_env, root_domain
)
if override_keys:
    # Key names only, never values: the file may hold secrets.
    sys.stderr.write(f"learn_ai:env_vars overrides: {', '.join(override_keys)}\n")
warn_leftover_app_env_local(APP_DIR, "learn_ai:env_vars")
# Which image runs is the one input a teammate cannot see from the files.
sys.stderr.write(f"image: {repository}:{tag}\n")
sys.stderr.write(f"model: {backend}\n")

provider = k3d_provider()
opts = ResourceOptions(providers=[provider])

# The stub exists whichever backend is chosen, so switching changes only
# OPENAI_BASE_URL. Its labels add a component of its own: LABELS alone is on
# every learn-ai pod, and a selector on it would match them all.
llm_stub_source = (APP_DIR / "llm-stub" / "server.py").read_text()
llm_stub_opts = ResourceOptions(providers=[provider], transforms=[await_policy])
llm_stub_metadata = ObjectMetaArgs(
    name=LLM_STUB_NAME, namespace=definition.NAMESPACE, labels=LLM_STUB_LABELS
)
k8s.core.v1.ConfigMap(
    LLM_STUB_NAME,
    metadata=llm_stub_metadata,
    data={"server.py": llm_stub_source},
    opts=llm_stub_opts,
)
k8s.apps.v1.Deployment(
    LLM_STUB_NAME,
    metadata=llm_stub_metadata,
    spec=k8s.apps.v1.DeploymentSpecArgs(
        replicas=1,
        selector=k8s.meta.v1.LabelSelectorArgs(match_labels=LLM_STUB_LABELS),
        template=k8s.core.v1.PodTemplateSpecArgs(
            metadata=ObjectMetaArgs(
                labels=LLM_STUB_LABELS,
                # A server.py edit changes only the ConfigMap; this rolls the pod.
                annotations={
                    "ol.mit.edu/config-hash": hashlib.sha256(
                        llm_stub_source.encode()
                    ).hexdigest()
                },
            ),
            spec=k8s.core.v1.PodSpecArgs(
                security_context=k8s.core.v1.PodSecurityContextArgs(
                    run_as_user=LLM_STUB_USER,
                    run_as_group=LLM_STUB_USER,
                    run_as_non_root=True,
                ),
                containers=[
                    k8s.core.v1.ContainerArgs(
                        name="llm-stub",
                        image=LLM_STUB_IMAGE,
                        command=["python", "/stub/server.py"],
                        ports=[
                            k8s.core.v1.ContainerPortArgs(
                                name="http", container_port=LLM_STUB_PORT
                            )
                        ],
                        readiness_probe=k8s.core.v1.ProbeArgs(
                            http_get=k8s.core.v1.HTTPGetActionArgs(
                                path="/health", port="http"
                            )
                        ),
                        resources=k8s.core.v1.ResourceRequirementsArgs(
                            requests={"cpu": "10m", "memory": "32Mi"},
                            limits={"memory": "64Mi"},
                        ),
                        volume_mounts=[
                            k8s.core.v1.VolumeMountArgs(
                                name="server", mount_path="/stub", read_only=True
                            )
                        ],
                    )
                ],
                volumes=[
                    k8s.core.v1.VolumeArgs(
                        name="server",
                        config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                            name=LLM_STUB_NAME
                        ),
                    )
                ],
            ),
        ),
    ),
    opts=llm_stub_opts,
)
k8s.core.v1.Service(
    LLM_STUB_NAME,
    metadata=llm_stub_metadata,
    spec=k8s.core.v1.ServiceSpecArgs(
        selector=LLM_STUB_LABELS,
        ports=[
            k8s.core.v1.ServicePortArgs(
                name="http", port=LLM_STUB_PORT, target_port="http"
            )
        ],
    ),
    opts=llm_stub_opts,
)

# Deployed stacks get these variables from Vault through VSO. Here one plain
# Secret carries the same names, with the values secrets.yaml gives them.
local_secrets = manifest(APP_DIR / "secrets.yaml", root_domain)
secret_data = local_secret_data(
    secret_env_names(), local_secrets["values"], local_secrets["unset"]
)
# The canvas consumer's key is the gateway's, not a pod variable, so it stays out
# of the Secret.
canvas_key = local_secrets["canvas_syllabus_token"]
secret = k8s.core.v1.Secret(
    SECRET_NAME,
    metadata=k8s.meta.v1.ObjectMetaArgs(
        name=SECRET_NAME, namespace=definition.NAMESPACE, labels=LABELS
    ),
    string_data=secret_data,
    opts=opts,
)


# Laptop-sized; the definition's defaults are sized for production nodes. The
# memory limit of each workload is stack config; the requests stay as written
# here. A web_memory_limit under 1335Mi fails: Granian's derived RSS cap,
# 0.9 * limit less the definition's GRANIAN_WORKER_STARTUP_RSS, would sit at or
# below that startup RSS and respawn the worker continuously.
def _workload(cpu: str, memory: str, limit_key: str, limit: str):
    return definition.WorkloadResources(
        requests={"cpu": cpu, "memory": memory},
        limits={"memory": stack_config.get(limit_key) or limit},
    )


sizing = definition.LearnAiSizing(
    web=_workload("100m", "512Mi", "web_memory_limit", "2Gi"),
    celery_beat=_workload("10m", "256Mi", "beat_memory_limit", "1Gi"),
    # One merged worker locally; the definition sizes it from the largest queue.
    celery_queues=dict.fromkeys(
        definition.CELERY_QUEUE_NAMES,
        _workload("50m", "512Mi", "worker_memory_limit", "1536Mi"),
    ),
)
pre_deploy = _workload("100m", "512Mi", "pre_deploy_memory_limit", "1Gi")

bindings = definition.LearnAiBindings(
    env_suffix=ENV_SUFFIX,
    hostnames=definition.LearnAiHostnames(
        api=f"ai.learn.{root_domain}",
        frontend=f"ai-sandbox.learn.{root_domain}",
        learn_api=f"api.learn.{root_domain}",
    ),
    environment_variables=env_vars,
    cors_frontend_origins=[
        f"https://learn.{root_domain}",
        f"https://lms.{root_domain}",
        *frontend_slot_origins(root_domain),
    ],
    k8s_labels=LABELS,
    secret_names=[SECRET_NAME],
    # The shared mit-learn client (sso/mitlearn), for both route groups. Deployed,
    # the direct group uses ol-learn-ai-client instead. apps-infra writes this
    # Secret into the learn-ai namespace.
    oidc_secret_name="ol-mitlearn-oidc",  # noqa: S106  # pragma: allowlist secret
    application_docker_tag=tag,
    cluster=definition.ClusterCapabilities(
        registry="direct",
        autoscalers=False,
        pod_monitors=False,
        webapp_ingress=None,
    ),
    image_repository=repository,
    min_replicas=1,
    sizing=sizing,
    celery_topology="merged",
    # Bindings here, not a model_copy: the deployed program needs these fields
    # for its Azure token mount, so the definition passes them through.
    extra_volumes=[ca_bundle_volume()],
    extra_volume_mounts=[ca_bundle_mount()],
)

config_hash = secrets_hash(secret_data)
app_config = definition.application_config(bindings).model_copy(
    update={
        # The definition creates no cache tables (see its init_collectstatic
        # comment). The Job creates them before every Deployment starts, because
        # features.is_enabled reads the durable cache in every process.
        "pre_deploy_commands": [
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
        "pre_deploy_resource_requests": pre_deploy.requests,
        "pre_deploy_resource_limits": pre_deploy.limits,
        # Env is in env:, so an env edit changes the pod template; a secrets.yaml
        # edit changes only the Secret, and pods must roll for that too.
        "config_hash_inputs": {"secrets.yaml": config_hash},
    }
)

OLApplicationK8s(
    ol_app_k8s_config=app_config,
    opts=ResourceOptions(
        providers=[provider],
        depends_on=[secret],
        # The same hash on the Job's pod template: a secrets.yaml edit
        # (DATABASE_URL, say) then replaces the Job and re-runs migrate, which
        # the Deployments' pod-template hash alone would not.
        transforms=[
            partial(
                await_policy, job_annotations={"ol.mit.edu/config-hash": config_hash}
            ),
            partial(start_after_live_update, environ=os.environ),
        ],
    ),
)

# The gateway objects, built as the deployed __main__.py builds them. Locally both
# route groups read the shared mit-learn client's Secret (bindings.oidc_secret_name).
direct_oidc = OLApisixOIDCResources(
    f"learn-ai-{ENV_SUFFIX}-oidc-resources",
    oidc_config=definition.direct_oidc_config(bindings),
    opts=opts,
)
prefixed_oidc = OLApisixOIDCResources(
    f"learn-ai-mit-learn-{ENV_SUFFIX}-oidc-resources",
    oidc_config=definition.prefixed_oidc_config(bindings),
    opts=opts,
)
# The deployed program's certificate, from local-dev's CA instead of Let's
# Encrypt. api.learn, which also serves learn-ai's /ai/* routes, gets its
# ApisixTls from mit-learn's apisix-routes.yaml, and the sandbox host from
# sandbox.yaml.
OLCertManagerCert(
    f"learn-ai-{ENV_SUFFIX}-https-cert",
    cert_config=OLCertManagerCertConfig(
        application_name="learn-ai",
        k8s_namespace=definition.NAMESPACE,
        k8s_labels=LABELS,
        create_apisixtls_resource=True,
        apisixtls_ingress_class="apache-apisix",
        dest_secret_name="learn-ai-https-cert",  # noqa: S106  # pragma: allowlist secret
        dns_names=[bindings.hostnames.api],
        issuer_name=LOCAL_CA_ISSUER,
        issuer_kind="ClusterIssuer",
    ),
    opts=opts,
)
shared_plugins = OLApisixSharedPlugins(
    f"learn-ai-{ENV_SUFFIX}-ol-shared-plugins",
    plugin_config=OLApisixSharedPluginsConfig(
        application_name="learn-ai",
        resource_suffix="ol-shared-plugins",
        k8s_namespace=definition.NAMESPACE,
        k8s_labels=LABELS,
        enable_defaults=True,
        # Local Alloy has no trace backend.
        enable_opentelemetry=False,
        cors_allow_origins=definition.cors_allow_origins(bindings),
        plugins=list(definition.shared_plugins(bindings)),
    ),
    opts=opts,
)
OLApisixRoute(
    f"learn-ai-{ENV_SUFFIX}-https-olapisixroute",
    k8s_namespace=definition.NAMESPACE,
    k8s_labels=LABELS,
    route_configs=definition.direct_route_configs(
        bindings,
        direct_oidc,
        shared_plugin_config_name=shared_plugins.resource_name,
    ),
    opts=ResourceOptions(providers=[provider], delete_before_replace=True),
)
OLApisixRoute(
    f"mit-learn-learn-ai-{ENV_SUFFIX}-https-olapisixroute",
    k8s_namespace=definition.NAMESPACE,
    k8s_labels=LABELS,
    route_configs=definition.prefixed_route_configs(
        bindings,
        prefixed_oidc,
        shared_plugin_config_name=shared_plugins.resource_name,
    ),
    opts=ResourceOptions(providers=[provider], delete_before_replace=True),
)
# The key-auth consumer for the /http/canvas_* routes, with the key from
# secrets.yaml.
k8s.apiextensions.CustomResource(
    f"learn-ai-{ENV_SUFFIX}-https-apisix-consumer",
    api_version="apisix.apache.org/v2",
    kind="ApisixConsumer",
    metadata=ObjectMetaArgs(
        name=definition.CANVAS_AGENT_CONSUMER_NAME,
        namespace=definition.NAMESPACE,
        labels=LABELS,
    ),
    spec=definition.canvas_agent_consumer_spec(pulumi.Output.secret(canvas_key)),
    opts=opts,
)
