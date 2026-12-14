"""RustFS S3-compatible object storage for the local-dev infra stack.

Deployed only when an app that needs object storage is enabled (see
OBJECT_STORE_APPS) — it is the one shared service heavy enough that running
it for developers who don't need it is worth avoiding.

RustFS rather than MinIO: MinIO's community server is effectively frozen and
RustFS is the drop-in S3-compatible replacement we are standardising on. The
S3 surface ocw-studio exercises (canned public-read ACLs on upload, bucket
policies, versioning, presigned URLs, anonymous path-style GETs) was verified
against rustfs 1.0.0-rc.6 before this module was written, and again on 1.0.0.

One deliberate difference from the compose setup it replaces: ocw-studio's
buckets are made world-readable with a bucket policy, not `mc anonymous set public`.
RustFS does not implement S3 ACLs at all — it accepts the canned ACL header
boto3 sends and ignores it — so a policy is the only grant that actually takes
effect. The draft/live/test site routes read from the object store with no
credentials, so without that grant every published page would 403.
"""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import pulumi_kubernetes as k8s
from pulumi import ResourceOptions

from bridge.lib.versions import AWS_CLI_VERSION, RUSTFS_VERSION

RUSTFS_IMAGE = f"rustfs/rustfs:{RUSTFS_VERSION}"

# Local-dev credentials. These are not secret in any meaningful sense: the
# whole cluster is local and every app manifest carries the same literal pair.
# They are duplicated in local-dev/apps/ocw-studio/secrets.yaml.
ACCESS_KEY = "localdevaccess"
SECRET_KEY = "localdevsecret123"  # noqa: S105  # pragma: allowlist secret

# ocw-studio's buckets, mirroring its .env.example names so a developer's
# existing local settings keep working. Every one is granted
# anonymous read; ocw-studio's published output is public content.
OCW_STUDIO_BUCKETS = (
    "ol-ocw-studio-app-local",
    "ocw-content-draft-local",
    "ocw-content-live-local",
    "ocw-content-test",
    "ocw-content-offline-draft-local",
    "ocw-content-offline-live-local",
    "ocw-content-offline-test",
    "ol-eng-artifacts-local",
    # Source bucket for the storage import/sync pipeline.
    "ol-ocw-studio-app-import-local",
)

# Concourse resource versioning reads this bucket's object versions, so it
# needs versioning turned on the way the real artifacts bucket does.
VERSIONED_BUCKETS = ("ol-eng-artifacts-local",)

# mit-learn's default file storage: figures cropped from OCR'd PDFs, which the
# browser loads straight from the bucket as problem images. Public because
# the URLs mit-learn hands out are unsigned, as they are from S3 deployed.
MIT_LEARN_BUCKETS = ("ol-mitlearn-app-local",)

# Warehouse bucket for the local data lake (lakehouse.py). Not public: every
# reader goes through StarRocks or the Iceberg catalog with the keys above.
LAKE_BUCKET = "ol-data-lake-local"


@dataclass(frozen=True)
class AppBuckets:
    """Buckets one app needs, by how the bootstrap Job treats them."""

    public: tuple[str, ...] = ()
    private: tuple[str, ...] = ()
    versioned: tuple[str, ...] = ()


# Apps whose manifests expect an in-cluster S3 endpoint. Adding an app here is
# what causes RustFS to be deployed; see create_object_store's callers.
# odl-video-service is a candidate — its app-env.yaml currently carries stub
# AWS values and a "no real S3 in local dev" note — but it has not been
# switched over, so it is deliberately not listed yet.
OBJECT_STORE_BUCKETS = {
    "ocw-studio": AppBuckets(public=OCW_STUDIO_BUCKETS, versioned=VERSIONED_BUCKETS),
    "data-platform": AppBuckets(private=(LAKE_BUCKET,)),
    "mit-learn": AppBuckets(public=MIT_LEARN_BUCKETS),
}
OBJECT_STORE_APPS = tuple(OBJECT_STORE_BUCKETS)

# Idempotent: re-running it on an existing store re-asserts the policies and
# leaves the objects alone, so the Job can be replayed after a config change.
_BOOTSTRAP_SCRIPT = """#!/bin/sh
set -eu

s3api() {
    aws --endpoint-url "${S3_ENDPOINT}" s3api "$@"
}

public_read_policy() {
    cat <<JSON
{"Version":"2012-10-17","Statement":[{"Sid":"AnonymousRead","Effect":"Allow","Principal":{"AWS":["*"]},"Action":["s3:GetObject"],"Resource":["arn:aws:s3:::$1/*"]}]}
JSON
}

ensure_bucket() {
    if s3api head-bucket --bucket "$1" >/dev/null 2>&1; then
        echo "==> bucket exists: $1"
    else
        echo "==> creating bucket: $1"
        s3api create-bucket --bucket "$1" >/dev/null
    fi
}

echo "==> waiting for the object store to answer"
until aws --endpoint-url "${S3_ENDPOINT}" s3api list-buckets >/dev/null 2>&1; do
    sleep 2
done

for bucket in ${PUBLIC_BUCKETS:-}; do
    ensure_bucket "${bucket}"
    s3api put-bucket-policy --bucket "${bucket}" \
        --policy "$(public_read_policy "${bucket}")"
    echo "    anonymous read granted"
done

for bucket in ${PRIVATE_BUCKETS:-}; do
    ensure_bucket "${bucket}"
done

for bucket in ${VERSIONED_BUCKETS:-}; do
    echo "==> enabling versioning: ${bucket}"
    s3api put-bucket-versioning --bucket "${bucket}" \
        --versioning-configuration Status=Enabled
done

echo "==> object storage bootstrap complete"
"""


@dataclass
class ObjectStoreResources:
    stateful_set: k8s.apps.v1.StatefulSet
    service: k8s.core.v1.Service
    credentials: k8s.core.v1.Secret
    bootstrap_job: k8s.batch.v1.Job


def create_object_store(
    _k8s: Callable[..., ResourceOptions],
    local_infra_ns: k8s.core.v1.Namespace,
    apisix_release: k8s.helm.v3.Release,
    tls_secret: k8s.core.v1.Secret,
    s3_hostname: str,
    apps: Iterable[str],
) -> ObjectStoreResources:
    """Deploy RustFS plus a Job that creates the buckets of the given apps.

    `apps` are the enabled apps listed in OBJECT_STORE_BUCKETS.

    The S3 API is reachable in-cluster at
    rustfs.local-infra.svc.cluster.local:9000 and from the browser at
    https://{s3_hostname} — apps need both, because pod-side boto3 calls and
    the URLs handed to a browser cannot use the same address.
    """
    app_buckets = [OBJECT_STORE_BUCKETS[app] for app in apps]

    def _bucket_list(kind: str) -> str:
        return " ".join(
            bucket for buckets in app_buckets for bucket in getattr(buckets, kind)
        )

    credentials = k8s.core.v1.Secret(
        "rustfs-credentials",
        metadata={"name": "rustfs-credentials", "namespace": "local-infra"},
        string_data={
            "RUSTFS_ACCESS_KEY": ACCESS_KEY,
            "RUSTFS_SECRET_KEY": SECRET_KEY,
        },
        opts=_k8s(parent=local_infra_ns),
    )

    stateful_set = k8s.apps.v1.StatefulSet(
        "rustfs",
        metadata={"name": "rustfs", "namespace": "local-infra"},
        spec={
            "replicas": 1,
            "selector": {"matchLabels": {"app": "rustfs"}},
            "serviceName": "rustfs",
            "template": {
                "metadata": {"labels": {"app": "rustfs"}},
                "spec": {
                    "containers": [
                        {
                            "name": "rustfs",
                            "image": RUSTFS_IMAGE,
                            # The image's entrypoint takes the data directory
                            # as a positional argument.
                            "args": ["/data"],
                            "env": [
                                {"name": "RUSTFS_ADDRESS", "value": ":9000"},
                                # The embedded console is a second listener we
                                # have no route for; the S3 API is the whole
                                # reason this is here.
                                {
                                    "name": "RUSTFS_CONSOLE_ENABLE",
                                    "value": "false",
                                },
                                {
                                    "name": "RUSTFS_OBS_LOGGER_LEVEL",
                                    "value": "warn",
                                },
                            ],
                            "envFrom": [
                                {"secretRef": {"name": "rustfs-credentials"}},
                            ],
                            "ports": [{"containerPort": 9000, "name": "s3"}],
                            "volumeMounts": [
                                {"name": "data", "mountPath": "/data"},
                            ],
                            "readinessProbe": {
                                "httpGet": {"path": "/health", "port": 9000},
                                "initialDelaySeconds": 3,
                                "periodSeconds": 5,
                            },
                            "livenessProbe": {
                                "httpGet": {"path": "/health", "port": 9000},
                                "initialDelaySeconds": 15,
                                "periodSeconds": 30,
                                "failureThreshold": 6,
                            },
                            # 1Gi was not enough: RustFS sits around 850Mi
                            # idle, so it was OOMKilled the moment a mass build
                            # put concurrent reads through it. Hugo's instructor
                            # fetches then stalled and its 30s partial timeout
                            # failed the builds. Headroom matters more than
                            # thrift here; the node has plenty spare.
                            "resources": {
                                "requests": {"cpu": "200m", "memory": "512Mi"},
                                "limits": {"memory": "4Gi"},
                            },
                        }
                    ],
                },
            },
            "volumeClaimTemplates": [
                {
                    "metadata": {"name": "data"},
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "resources": {"requests": {"storage": "20Gi"}},
                    },
                }
            ],
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[credentials]),
    )

    service = k8s.core.v1.Service(
        "rustfs-svc",
        metadata={"name": "rustfs", "namespace": "local-infra"},
        spec={
            "selector": {"app": "rustfs"},
            "ports": [{"name": "s3", "port": 9000, "targetPort": 9000}],
        },
        opts=_k8s(parent=stateful_set),
    )

    script = k8s.core.v1.ConfigMap(
        "rustfs-bootstrap-script",
        metadata={
            "name": "rustfs-bootstrap-script",
            "namespace": "local-infra",
        },
        data={"bootstrap.sh": _BOOTSTRAP_SCRIPT},
        opts=_k8s(parent=local_infra_ns),
    )
    # On the Job's pod template, so an edit to the script replaces the Job and
    # runs it again instead of only updating the ConfigMap.
    script_checksum = hashlib.sha256(_BOOTSTRAP_SCRIPT.encode()).hexdigest()

    bootstrap_job = k8s.batch.v1.Job(
        "rustfs-bootstrap-buckets",
        metadata={
            "name": "rustfs-bootstrap-buckets",
            "namespace": "local-infra",
        },
        spec={
            # The Job body is idempotent but its spec is immutable, so bumping
            # the bucket list or the script means Pulumi replaces the Job
            # rather than patching it.
            #
            # No ttlSecondsAfterFinished: the finished Job stays in the
            # cluster. With a TTL, Kubernetes deleted it after it succeeded,
            # every refresh (each Tilt start) dropped it from the state, and
            # every `pulumi up` created it again and waited for it to finish.
            "backoffLimit": 6,
            "template": {
                "metadata": {
                    "labels": {"app": "rustfs-bootstrap"},
                    "annotations": {"checksum/bootstrap": script_checksum},
                },
                "spec": {
                    "restartPolicy": "OnFailure",
                    "containers": [
                        {
                            "name": "bootstrap",
                            "image": f"amazon/aws-cli:{AWS_CLI_VERSION}",
                            "command": ["/bin/sh", "/scripts/bootstrap.sh"],
                            "env": [
                                {
                                    "name": "S3_ENDPOINT",
                                    "value": (
                                        "http://rustfs.local-infra"
                                        ".svc.cluster.local:9000"
                                    ),
                                },
                                {
                                    "name": "AWS_ACCESS_KEY_ID",
                                    "value": ACCESS_KEY,
                                },
                                {
                                    "name": "AWS_SECRET_ACCESS_KEY",
                                    "value": SECRET_KEY,
                                },
                                {
                                    "name": "AWS_DEFAULT_REGION",
                                    "value": "us-east-1",
                                },
                                {
                                    "name": "PUBLIC_BUCKETS",
                                    "value": _bucket_list("public"),
                                },
                                {
                                    "name": "PRIVATE_BUCKETS",
                                    "value": _bucket_list("private"),
                                },
                                {
                                    "name": "VERSIONED_BUCKETS",
                                    "value": _bucket_list("versioned"),
                                },
                            ],
                            "volumeMounts": [
                                {"name": "scripts", "mountPath": "/scripts"},
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "scripts",
                            "configMap": {"name": "rustfs-bootstrap-script"},
                        }
                    ],
                },
            },
        },
        # delete_before_replace because a Job's spec is immutable: changing
        # the bucket list makes Pulumi replace it, and without this it
        # tries to create the new one first and fails with "already
        # exists", leaving the stack wedged until the Job is deleted by
        # hand.
        opts=_k8s(
            parent=stateful_set,
            depends_on=[service, script],
            delete_before_replace=True,
        ),
    )

    # Browser-facing S3 endpoint. Apps hand the browser URLs under this host
    # (django-storages' AWS_S3_CUSTOM_DOMAIN); pod-side boto3 keeps using the
    # in-cluster Service address instead.
    k8s.apiextensions.CustomResource(
        "rustfs-apisix-route",
        api_version="apisix.apache.org/v2",
        kind="ApisixRoute",
        metadata={"name": "rustfs-route", "namespace": "local-infra"},
        spec={
            "ingressClassName": "apache-apisix",
            "http": [
                {
                    "name": "rustfs",
                    "match": {"hosts": [s3_hostname], "paths": ["/*"]},
                    "backends": [{"serviceName": "rustfs", "servicePort": 9000}],
                    "plugins": [
                        {
                            "name": "cors",
                            "enable": True,
                            "config": {
                                "allow_origins": "**",
                                "allow_methods": "GET,HEAD,OPTIONS",
                                "allow_headers": "*",
                            },
                        }
                    ],
                }
            ],
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[apisix_release, service]),
    )

    k8s.apiextensions.CustomResource(
        "rustfs-apisix-tls",
        api_version="apisix.apache.org/v2",
        kind="ApisixTls",
        metadata={"name": "rustfs-tls", "namespace": "local-infra"},
        spec={
            "ingressClassName": "apache-apisix",
            "hosts": [s3_hostname],
            "secret": {"name": "local-dev-tls", "namespace": "local-infra"},
        },
        opts=_k8s(parent=local_infra_ns, depends_on=[apisix_release, tls_secret]),
    )

    return ObjectStoreResources(
        stateful_set=stateful_set,
        service=service,
        credentials=credentials,
        bootstrap_job=bootstrap_job,
    )
