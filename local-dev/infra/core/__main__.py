"""
MIT Learn Local Dev — Core Infrastructure Pulumi Stack.

Provisions the foundational layer for the local k3d development environment:
  - Namespaces
  - TLS/cert-manager
  - APISIX ingress controller (Helm)
  - CNPG operator + cluster (database)
  - Keycloak operator and instance
  - Cache (Valkey StatefulSet)
  - Search (OpenSearch Helm)
  - AI services (Qdrant, Tika, LiteLLM)
  - Messaging (Mailpit)
  - Observability (Loki, Alloy, Grafana) — optional, see observability_enabled
  - Object store (RustFS) and data lake (Gravitino, StarRocks) — optional,
    see enabled_apps

The apps-infra stack depends on this core stack being deployed first.
It provisions the Keycloak realm and any other app-specific resources.
"""

import os
import sys
from pathlib import Path
from typing import Any

import pulumi
import pulumi_kubernetes as k8s

# Add parent directory to sys.path to import shared modules
sys.path.insert(0, str(Path(__file__).parent.parent))

from modules.ai import create_ai_services
from modules.cache import create_cache
from modules.database import create_database
from modules.helpers import make_resource_opts
from modules.identity_core import create_identity_core
from modules.ingress import create_ingress
from modules.lakehouse import (
    CATALOG,
    DATA_PLATFORM_APP,
    ICEBERG_REST_URL,
    STARROCKS_HOST,
    STARROCKS_QUERY_PORT,
    create_lakehouse,
)
from modules.messaging import create_messaging
from modules.namespaces import create_namespaces
from modules.objectstore import OBJECT_STORE_APPS, create_object_store
from modules.observability import create_observability
from modules.search import create_search
from modules.tls import create_tls_resources, read_mkcert_root
from pulumi import Config

from bridge.lib.versions import (
    APISIX_CHART_VERSION,
    CERT_MANAGER_CHART_VERSION,
    CNPG_CHART_VERSION,
    CNPG_POSTGRES_VERSION,
    KEYCLOAK_OPERATOR_CRD_VERSION,
    LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST,
)
from local_dev.ca import default_caroot, load_local_ca
from local_dev.valkey import VALKEY_HOST

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

config = Config()

kubeconfig_path = config.get("kubeconfig") or ""
tls_cert_path = config.get("tls_cert_path") or "local-dev/certs/local-dev.pem"
tls_key_path = config.get("tls_key_path") or "local-dev/certs/local-dev-key.pem"
mkcert_ca_cert_path = config.get("mkcert_ca_cert_path") or "local-dev/certs/rootCA.pem"

# Root domain for all local-dev hostnames.
root_domain = config.get("root_domain") or os.environ.get(
    "LOCAL_DEV_ROOT_DOMAIN", "mit.test"
)

keycloak_hostname = config.get("keycloak_hostname") or f"sso.ol.{root_domain}"
keycloak_url = config.get("keycloak_url") or f"https://{keycloak_hostname}"

apisix_admin_key = config.require_secret("apisix_admin_key")
apisix_viewer_key = config.require_secret("apisix_viewer_key")

# Observability (Grafana + Loki + Alloy). Roughly 2.9GB of workloads, so it is
# opt-out for developers on a constrained Docker VM.
observability_enabled = config.get_bool("observability_enabled") is not False

# How long Loki keeps logs. A developer overrides it in their gitignored copy
# of Pulumi.local-dev.core.Dev.yaml.
log_retention_period = config.get("log_retention_period") or "168h"

# The shared Postgres serves every app Tilt runs plus the test suites run by
# local-dev/scripts/test-in-pod.py. The defaults fit two `-n 4` runs at once;
# raise these in the gitignored stack file to run more.
postgres_memory_limit = config.get("postgres_memory_limit") or "512Mi"
postgres_max_connections = config.get_int("postgres_max_connections") or 100

# Which apps the developer has switched on, forwarded by the Tiltfile from
# tilt_config.json's enabled_apps. Only the app-specific resources added since
# per-app gating existed consult this -- the four original apps' namespaces and
# databases are still provisioned unconditionally, so an existing stack does
# not churn when this is set. Not pinned in Pulumi.local-dev.core.Dev.yaml:
# Pulumi config wins over the environment here, so a value there would
# silently override the Tiltfile's.
# Unset is not the same as empty here. Empty means "no optional apps", which
# is what most developers want. Unset means nobody said, and guessing "none"
# destroys whatever optional resources the stack already has: a hand-run
# `pulumi up` without the variable would delete the ocw-studio namespace and
# the object store. Tilt always sets it, so only hand-runs can land here.
_enabled_apps = config.get("enabled_apps")
if _enabled_apps is None:
    _enabled_apps = os.environ.get("LOCAL_DEV_ENABLED_APPS")
if _enabled_apps is None:
    msg = (
        "enabled_apps is not set. Tilt passes LOCAL_DEV_ENABLED_APPS on every "
        "run; a hand-run `pulumi up` has to say so itself, because defaulting "
        "to none would destroy the resources of any optional app you have "
        "enabled (the ocw-studio namespace, the RustFS object store, the data "
        "lake).\n"
        "  LOCAL_DEV_ENABLED_APPS=mit-learn,ocw-studio pulumi up --stack "
        "local-dev.core.Dev\n"
        "Pass an empty value if you really do run no optional apps:\n"
        "  LOCAL_DEV_ENABLED_APPS= pulumi up --stack local-dev.core.Dev"
    )
    raise ValueError(msg)

enabled_apps = tuple(app.strip() for app in _enabled_apps.split(",") if app.strip())

# How a pod reaches the developer's machine, forwarded by the Tiltfile, which
# asks Docker for it. Used for the host.k3d.internal CoreDNS entry below.
host_gateway = (
    config.get("host_gateway") or os.environ.get("LOCAL_DEV_HOST_GATEWAY") or ""
)

# Keycloak server image. The default is the published image, pinned by the
# Renovate-managed LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST in bridge.lib.versions;
# local-dev/scripts/kc-theme-image.sh builds a theme image on the same digest and
# sets it here with `pulumi config set keycloak_image`.
keycloak_image = (
    config.get("keycloak_image") or f"mitodl/keycloak@{LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST}"
)

_infra_dir = Path(__file__).parent.parent
_repo_root = _infra_dir.parent.parent
_cert_path = _repo_root / tls_cert_path
_key_path = _repo_root / tls_key_path
_ca_cert_path = _repo_root / mkcert_ca_cert_path

# The root CA setup.sh created, which cert-manager signs with. setup.sh also
# copies it to rootCA.pem for the CA bundles below; an older copy there means
# bundles that don't trust the certificates. Checked before any resource is
# registered, so a stale root changes nothing in the cluster.
local_ca = load_local_ca(default_caroot(), root_domain)
if read_mkcert_root(_ca_cert_path) != local_ca.cert_pem:
    msg = (
        f"{_ca_cert_path} is not local-dev's root CA. Run "
        f"LOCAL_DEV_ROOT_DOMAIN={root_domain} ./local-dev/scripts/setup.sh "
        "--skip-hosts to copy it there."
    )
    raise SystemExit(msg)

# ---------------------------------------------------------------------------
# Kubernetes provider
# ---------------------------------------------------------------------------

k8s_provider_opts: dict[str, Any] = {}
# Always an explicit path. Tilt hands the commands it runs a KUBECONFIG under
# ~/Library/Application Support/tilt-dev that exists only while Tilt runs, and
# the provider records whatever kubeconfig it was given as a provider input, so
# a later pulumi run outside Tilt (tilt down's delete command, teardown.sh) would
# try to read a file that is gone and fail to reach the cluster.
k8s_provider_opts["kubeconfig"] = str(
    Path(kubeconfig_path or "~/.kube/config").expanduser()
)

k8s_provider = k8s.Provider("k3d-local", context="local-dev", **k8s_provider_opts)
_k8s = make_resource_opts(k8s_provider)

# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

namespaces = create_namespaces(_k8s, enabled_apps=enabled_apps)

tls = create_tls_resources(
    _k8s,
    namespaces=namespaces,
    cert_path=_cert_path,
    key_path=_key_path,
    ca_cert_path=_ca_cert_path,
    enabled_apps=enabled_apps,
)

ingress = create_ingress(
    _k8s,
    namespaces=namespaces,
    apisix_admin_key=apisix_admin_key,
    apisix_viewer_key=apisix_viewer_key,
    cert_manager_version=CERT_MANAGER_CHART_VERSION,
    apisix_version=APISIX_CHART_VERSION,
    trusted_ca_secret=tls.apisix_trusted_ca,
    trusted_ca_checksum=tls.apisix_trusted_ca_checksum,
    local_ca=local_ca,
)

# ---------------------------------------------------------------------------
# In-cluster DNS override
#
# Public hostnames (sso.ol.<domain>, api.learn.<domain>, etc.) only exist in
# the developer's /etc/hosts, where they point at 127.0.0.1. Inside a pod that
# resolves to the pod's own loopback, so server-to-server calls over those
# hostnames -- APISIX fetching the Keycloak discovery/token endpoints, and
# cross-app API calls -- fail with "connection refused".
#
# k3s mounts a `coredns-custom` ConfigMap into CoreDNS and imports `*.server`
# files as sibling server blocks. We answer every name in the root domain zone
# with the APISIX gateway ClusterIP so in-cluster traffic enters through the
# same ingress the browser uses (TLS + routing handled by APISIX).
# ---------------------------------------------------------------------------
apisix_gateway = k8s.core.v1.Service.get(
    "apisix-gateway-lookup",
    id="operations/apache-apisix-gateway",
    opts=_k8s(depends_on=[ingress.apisix]),
)

k8s.core.v1.ConfigMap(
    "coredns-custom",
    metadata={"name": "coredns-custom", "namespace": "kube-system"},
    data={
        f"{root_domain}.server": apisix_gateway.spec.cluster_ip.apply(
            lambda ip: (
                f"{root_domain}:53 {{\n"
                "    errors\n"
                "    cache 30\n"
                "    template IN A {\n"
                f'        answer "{{{{ .Name }}}} 60 IN A {ip}"\n'
                "    }\n"
                # Answer AAAA with NODATA (NOERROR, no answer) instead of
                # letting the query fall through to SERVFAIL. glibc
                # getaddrinfo issues parallel A+AAAA lookups; a SERVFAIL on
                # the AAAA leg surfaces as EAI_AGAIN even when A succeeds.
                "    template IN AAAA {\n"
                "        rcode NOERROR\n"
                "    }\n"
                "}\n"
            )
        ),
        # host.k3d.internal is how a pod reaches a process on the developer's
        # machine, which the OCW hugo dev server relies on. k3d does define it,
        # but only at cluster creation, writing it to the node container's
        # /etc/hosts and to CoreDNS's NodeHosts key. Docker regenerates
        # /etc/hosts from HostConfig.ExtraHosts (empty) on every container
        # start and k3s regenerates NodeHosts, so both copies disappear the
        # first time the cluster is stopped and started. Registering it here
        # puts it in cluster state that nothing else rewrites.
        #
        # The address comes from Docker's own `host-gateway` alias rather than
        # a bridge gateway, because those are not the same thing everywhere:
        # under Docker Desktop the bridge gateway is the VM's gateway and does
        # not reach the machine.
        **(
            {
                "hostk3d.server": (
                    "host.k3d.internal:53 {\n"
                    "    errors\n"
                    "    cache 30\n"
                    "    template IN A {\n"
                    f'        answer "{{{{ .Name }}}} 60 IN A {host_gateway}"\n'
                    "    }\n"
                    "    template IN AAAA {\n"
                    "        rcode NOERROR\n"
                    "    }\n"
                    "}\n"
                )
            }
            if host_gateway
            else {}
        ),
    },
    opts=_k8s(depends_on=[ingress.apisix]),
)

create_cache(_k8s, namespaces["local-infra"], local_ca, ingress.local_ca_issuer)

search = create_search(
    _k8s,
    namespaces["local-infra"],
    apisix_release=ingress.apisix,
    tls_secret=tls.tls_secret,
    qdrant_hostname=f"qdrant.{root_domain}",
)

messaging = create_messaging(
    _k8s,
    namespaces["local-infra"],
    apisix_release=ingress.apisix,
    tls_secret=tls.tls_secret,
    mail_hostname=f"mail.{root_domain}",
)

# Logging pipeline: Alloy tails every pod's stdout into Loki, browsable in
# Grafana. Nothing else depends on it, so it can be switched off wholesale.
if observability_enabled:
    create_observability(
        _k8s,
        namespaces["operations"],
        apisix_release=ingress.apisix,
        tls_secret_ops=tls.tls_secret_ops,
        grafana_hostname=f"grafana.{root_domain}",
        log_retention_period=log_retention_period,
    )

# Create database cluster (needed by Keycloak, LiteLLM)
db = create_database(
    _k8s,
    namespaces["local-infra"],
    CNPG_CHART_VERSION,
    CNPG_POSTGRES_VERSION,
    memory_limit=postgres_memory_limit,
    max_connections=postgres_max_connections,
)

create_ai_services(_k8s, namespaces["local-infra"], db.cluster, _infra_dir)

# S3-compatible object storage (RustFS). Roughly a 1GB workload with a 20Gi
# volume, so it is deployed only while an enabled app needs it rather than
# as unconditional shared infrastructure. mit-learn is one of those apps and
# is enabled by default, so a default setup runs it.
object_store_apps = [app for app in OBJECT_STORE_APPS if app in enabled_apps]
if object_store_apps:
    object_store = create_object_store(
        _k8s,
        namespaces["local-infra"],
        apisix_release=ingress.apisix,
        tls_secret=tls.tls_secret,
        s3_hostname=f"s3.{root_domain}",
        apps=object_store_apps,
    )

# Local data lake: Gravitino (Iceberg REST catalog) and StarRocks, about 2GB
# resident and a 3GB image, so opt-in. It needs the object store, which
# enabling data-platform brings up if no other app already has.
data_platform_enabled = DATA_PLATFORM_APP in enabled_apps
if data_platform_enabled:
    create_lakehouse(
        _k8s,
        namespaces["local-infra"],
        db_cluster=db.cluster,
        object_store_bootstrap=object_store.bootstrap_job,
        postgres_version=CNPG_POSTGRES_VERSION,
    )

# Deploy Keycloak operator and instance (but not realm — that's in apps-infra)
identity = create_identity_core(
    _k8s=_k8s,
    k8s_provider=k8s_provider,
    local_infra_ns=namespaces["local-infra"],
    apisix_release=ingress.apisix,
    tls_secret=tls.tls_secret,
    keycloak_operator_version=KEYCLOAK_OPERATOR_CRD_VERSION,
    keycloak_image=keycloak_image,
    keycloak_hostname=keycloak_hostname,
    keycloak_url=keycloak_url,
    root_domain=root_domain,
    db_cluster=db.cluster,
)

# ---------------------------------------------------------------------------
# Stack outputs (consumed by app Tiltfiles and apps-infra stack)
# ---------------------------------------------------------------------------

pulumi.export("keycloak_url", keycloak_url)
pulumi.export("keycloak_hostname", keycloak_hostname)
pulumi.export("postgres_host", "local-pg-rw.local-infra.svc.cluster.local")
pulumi.export("valkey_host", VALKEY_HOST)
pulumi.export("qdrant_url", "http://qdrant.local-infra.svc.cluster.local:6333")
pulumi.export("qdrant_dashboard_url", f"https://qdrant.{root_domain}/dashboard")
pulumi.export(
    "opensearch_url",
    "http://opensearch-cluster-master.local-infra.svc.cluster.local:9200",
)
pulumi.export("tika_url", "http://tika.local-infra.svc.cluster.local:9998")
pulumi.export("litellm_url", "http://litellm.local-infra.svc.cluster.local:4000")
pulumi.export("mailpit_ui_url", "http://mailpit.local-infra.svc.cluster.local:8025")

if data_platform_enabled:
    pulumi.export("iceberg_rest_url", ICEBERG_REST_URL)
    pulumi.export("starrocks_host", STARROCKS_HOST)
    pulumi.export("starrocks_query_port", STARROCKS_QUERY_PORT)
    pulumi.export("lake_catalog", CATALOG)

if observability_enabled:
    pulumi.export("grafana_url", f"https://grafana.{root_domain}")
    pulumi.export("loki_url", "http://loki.operations.svc.cluster.local:3100")
    pulumi.export("otlp_endpoint", "http://alloy.operations.svc.cluster.local:4318")
    pulumi.export("log_retention_period", log_retention_period)
