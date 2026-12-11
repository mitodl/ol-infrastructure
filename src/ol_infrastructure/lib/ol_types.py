from enum import StrEnum, unique
from re import compile as re_compile

from pydantic import BaseModel, field_validator

from ol_infrastructure.lib.aws.ec2_helper import aws_regions
from ol_infrastructure.lib.pulumi_helper import StackInfo

REQUIRED_TAGS = {"OU", "Environment"}
RECOMMENDED_TAGS = {"Application", "Owner"}


@unique
class Product(StrEnum):
    data = "data"
    infrastructure = "infrastructure"
    mitlearn = "mit-learn"
    odl_video = "odl-video"
    residential = "residential"
    xpro = "mitxpro"


@unique
class BusinessUnit(StrEnum):
    """Canonical source of truth for defining valid OU tags.

    We rely on tagging AWS resources with a valid OU to allow for cost allocation to
    different business units.
    """

    data = "data"
    digital_credentials = "digital-credentials"
    micromasters = "micromasters"
    mit_learn = "mit-learn"
    mit_open = "mit-open"
    mitx = "mitx"
    mitx_online = "mitxonline"
    ocw = "open-courseware"
    operations = "operations"
    ovs = "odl-video"
    residential = "residential"
    residential_staging = "residential-staging"
    xpro = "mitxpro"


@unique
class Environment(StrEnum):
    """The AWS network a resource lives in -- the `Environment` tag.

    Names a VPC and the account-level grouping around it, not a deployment
    stage: `applications-qa` and `applications-production` are both
    `Environment.applications`. For the stage, see `DeploymentEnvironment`.
    """

    applications = "applications"
    data = "data"
    mitx = "mitx"
    mitx_online = "mitxonline"
    mitx_staging = "mitx-staging"
    operations = "operations"
    xpro = "xpro"


@unique
class DeploymentEnvironment(StrEnum):
    """Deployment stage of a workload -- the `ol.mit.edu/environment` label.

    What a change is promoted through, and what alert routing reads to decide
    whether a failure is allowed to page. Distinct from `Environment`, which
    names a network.

    Normally this is the stack's `env_suffix` and nothing needs to say it. The
    field exists for the workload whose stage differs from its cluster's --
    the `mitx-staging` deployments that run in `residential-production` -- which
    otherwise inherits `production` from the cluster and pages as production.

    `rc` is the release-candidate spelling of `qa` used by ODL Video and by the
    Pingdom checks in `grafana_alerting/pingdom_checks.py`; it is a stage, not a
    fourth environment.
    """

    ci = "ci"
    dev = "dev"
    production = "production"
    qa = "qa"
    rc = "rc"
    staging = "staging"


@unique
class Services(StrEnum):
    """The deployable unit a workload belongs to -- the `ol.mit.edu/service` label.

    The operational axis: what you page about, what a Rootly service maps to,
    what shares a namespace and a deploy. Deliberately NOT reconciled against
    `Application`, which is a different axis -- see that enum's docstring. The
    two overlap heavily by nature and drift between them is expected, not a
    defect to fix.
    """

    airbyte = "airbyte"
    superset = "superset"
    # Cluster addons. They are deployable units we page about the same way an
    # application is, even though nobody here wrote the code: an unlabeled
    # addon is exactly the workload whose alert cannot be routed.
    apisix = "apisix"
    aws_ebs_csi_driver = "aws-ebs-csi-driver"
    aws_efs_csi_driver = "aws-efs-csi-driver"
    aws_load_balancer_controller = "aws-load-balancer-controller"
    aws_node_termination_handler = "aws-node-termination-handler"
    aws_vpc_cni = "vpc-cni"
    cert_manager = "cert-manager"
    coredns = "coredns"
    dcgm_exporter = "dcgm-exporter"
    external_dns = "external-dns"
    grafana_k8s_monitoring = "grafana-k8s-monitoring"
    karpenter = "karpenter"
    keda = "keda"
    kube_proxy = "kube-proxy"
    metrics_server = "metrics-server"
    traefik = "traefik"
    vantage_agent = "vantage-agent"
    vault_secrets_operator = "vault-secrets-operator"  # pragma: allowlist secret
    vertical_pod_autoscaler = "vertical-pod-autoscaler"
    celery_monitoring = "celery-monitoring"
    clickhouse = "clickhouse"
    codejail = "codejail"
    dagster = "dagster"
    digital_credentials = "digital-credentials"
    edx_notes = "edx-notes"
    edxapp = "edxapp"
    gwarek = "gwarek"
    hindsight = "hindsight"
    jupyterhub = "jupyterhub"
    gravitino = "gravitino"
    keycloak = "keycloak"
    kubewatch = "kubewatch"
    label_studio = "label-studio"
    micromasters = "micromasters"
    notebooks = "notebooks"
    ol_analytics_api = "ol-analytics-api"
    opik = "opik"
    learn_ai = "learn-ai"
    mit_learn = "mit-learn"
    mit_open = "open"
    mitx_edx = "mitx-edx"
    mitxonline = "mitxonline"
    mitxonline_edx = "mitxonline-edx"
    mitxpro_edx = "xpro-edx"
    ocw_build = "ocw-build"
    ocw_studio = "ocw-studio"
    odl_video_service = "ovs"
    open_metadata = "open-metadata"
    openedx = "openedx"
    paypal_adapter = "paypal-adapter"
    starrocks = "starrocks"
    telemetry_archive = "telemetry-archive"
    tika = "tika"
    toolhive = "toolhive"
    omnigraph = "omnigraph"
    vuln_scanner = "vuln-scanner"
    witan = "witan"
    vector_log_proxy = "vector-log-proxy"
    xpro = "xpro"
    xqwatcher = "xqwatcher"


@unique
class Application(StrEnum):
    """The codebase a workload runs -- the `ol.mit.edu/application` label.

    The provenance axis: which repository built the image, which team's release
    ships it. One `Application` can appear in several `Services` (an Open edX
    codebase runs as separate residential, MITx Online and xPro services), and
    one `Service` can compose more than one `Application`. Kept separate from
    `Services` on purpose -- neither is derived from the other.
    """

    airbyte = "airbyte"
    superset = "superset"
    celery_monitoring = "celery-monitoring"
    clickhouse = "clickhouse"
    codejail = "codejail"
    dagster = "dagster"
    digital_credentials = "digital-credentials"
    edx_notes = "edx-notes"
    edxapp = "edxapp"
    hindsight = "hindsight"
    jupyterhub = "jupyterhub"
    gravitino = "gravitino"
    keycloak = "keycloak"
    kubewatch = "kubewatch"
    label_studio = "label-studio"
    micromasters = "micromasters"
    learn_ai = "learn-ai"
    mit_learn = "mit-learn"
    mit_learn_nextjs = "mit-learn-nextjs"
    mit_open = "open"
    mitx_edx = "mitx-edx"
    mitxonline = "mitxonline"
    mitxonline_edx = "mitxonline-edx"
    mitxpro_edx = "xpro-edx"
    ocw_build = "ocw-build"
    ocw_studio = "ocw-studio"
    odl_video_service = "ovs"
    openedx_platform = "openedx-platform"
    open_metadata = "open-metadata"
    paypal_adapter = "paypal-adapter"
    starrocks = "starrocks"
    tika = "tika"
    toolhive = "toolhive"
    omnigraph = "omnigraph"
    witan = "witan"
    vector_log_proxy = "vector-log-proxy"
    xpro = "xpro"
    xqwatcher = "xqwatcher"


@unique
class AlertTier(StrEnum):
    """How far an alert about this workload is allowed to escalate.

    The workload declares its own paging eligibility, so that an alert rule
    does not have to encode which namespaces matter. Rootly reads the tier;
    the rule only reports what broke.
    """

    page = "page"  # wake someone: user-facing or data-integrity impact
    notify = "notify"  # business hours: degraded, self-healing, or redundant
    ticket = "ticket"  # record only, never notifies


@unique
class Component(StrEnum):
    """Functional role of a workload within its service.

    The discriminator for paging decisions: a Celery worker and a Postgres
    StatefulSet fail differently and should not share an alert tier.

    Also the vocabulary for Rootly's `ol_component` routing key, which has two
    producers -- this label, surfaced as `ol.mit.edu/component`, and
    `metric_rules/synthetic_monitoring.py`'s `_Check` -- so both are typed
    against this enum rather than agreeing by coincidence.

    Note the two spellings are deliberate and not interchangeable: the
    Kubernetes label is `ol.mit.edu/component`, while what reaches Rootly is
    `ol_component`. Alert rules rename it at the boundary so a routing
    condition never has to read `label_ol_mit_edu_component`, and so the key
    cannot collide with a bare `component` set by a vendor integration.
    """

    agent = "agent"
    api = "api"
    beat = "beat"
    cache = "cache"
    celery = "celery"
    controller = "controller"
    database = "database"
    dns = "dns"
    exporter = "exporter"
    frontend = "frontend"
    gateway = "gateway"
    ingress = "ingress"
    keycloak = "keycloak"
    nextjs = "nextjs"
    pgbouncer = "pgbouncer"
    queue = "queue"
    search = "search"
    webapp = "webapp"
    webhook = "webhook"
    worker = "worker"


@unique
class KubernetesServiceAppProtocol(StrEnum):
    """Kubernetes Standard Application Protocols for Service appProtocol field.

    These constants are defined in KEP-3726 and supported by Gateway API v1.2+.
    The appProtocol field is an optional hint to ingress controllers/gateways
    about the L7 protocol supported by a Service port. Setting this does NOT
    restrict traffic - regular HTTP requests work alongside WebSocket on the
    same port.

    Reference: https://github.com/kubernetes/enhancements/tree/master/keps/sig-network/3726-standard-application-protocols
    Gateway API: https://gateway-api.sigs.k8s.io/geps/gep-1911/
    """

    H2C = "kubernetes.io/h2c"  # HTTP/2 over cleartext (RFC 7540)
    WS = "kubernetes.io/ws"  # WebSocket over cleartext (RFC 6455)
    WSS = "kubernetes.io/wss"  # WebSocket over TLS (RFC 6455)


class K8sGlobalLabels(BaseModel):
    """Base class for Kubernetes resource labels."""

    ou: BusinessUnit
    # There are projects that may not be attached to a product -
    # like data platform e.g. airbyte
    service: Services
    stack: StackInfo
    # Optional here and required on K8sAppLabels. Most workloads label with the
    # base class, and one that cannot name its product or its alert tier cannot
    # be rolled up or routed on -- which is the gap this whole hierarchy exists
    # to close.
    product: Product | None = None
    application: Application | None = None
    component: Component | None = None
    alert_tier: AlertTier | None = None
    # Overrides the stage derived from stack.env_suffix in model_dump.
    environment: DeploymentEnvironment | None = None

    @staticmethod
    def _sanitize_label_value(value: str) -> str:
        """Sanitize a string to be a valid Kubernetes label value.

        Kubernetes label values must be 63 characters or less, consist of
        alphanumeric characters, '-', '_' or '.', and must start and end
        with an alphanumeric character.
        """
        sanitized = value.replace("https://", "").replace("http://", "")
        sanitized = sanitized.replace("/", "_").replace(":", "-")
        sanitized = sanitized[:63]
        return sanitized.strip("-_.") or "unknown"

    def model_dump(self, *args, **kwargs):
        kwargs["exclude_none"] = True

        model_dict = super().model_dump(*args, **kwargs)
        new_dict = {}
        for key in model_dict:
            value = model_dict[key]
            if key == "source_repository" and isinstance(value, str):
                value = self._sanitize_label_value(value)
            new_dict[f"ol.mit.edu/{key}"] = value
        new_dict["ol.mit.edu/stack"] = self._sanitize_label_value(self.stack.k8s_name)
        new_dict["ol.mit.edu/environment"] = self.environment or self.stack.env_suffix
        return new_dict

    def workload_labels(
        self, *, alert_tier: AlertTier, component: Component | None = None
    ) -> dict[str, str]:
        """Dump these labels for one workload, adding its alert tier and role.

        For a stack whose workloads share one label model but not one role. The
        result belongs on a pod template, never in a `spec.selector` or a
        `volumeClaimTemplate`: both are immutable, so a label added there
        replaces a Pulumi-managed workload and fails the upgrade of a Helm one.

        :param alert_tier: How far an alert about the workload may escalate.
        :param component: Its functional role. Omit it for a label key that
            reaches workloads which do not share one, and the model's own
            component, if it has one, is kept.
        :returns: The label dict, keyed by `ol.mit.edu/<field>`.
        :rtype: dict[str, str]
        """
        update: dict[str, StrEnum] = {"alert_tier": alert_tier}
        if component:
            update["component"] = component
        return self.model_copy(update=update).model_dump()


class K8sAppLabels(K8sGlobalLabels):
    """Labels for a workload that is part of a deployed application.

    Narrows the base class rather than extending it: product, application and
    source_repository are required here.
    """

    # Narrowing a mutable field breaks substitutability for writes, which ty
    # reports; nothing assigns these after construction.
    product: Product  # ty: ignore[incompatible-mutable-override]
    application: Application  # ty: ignore[incompatible-mutable-override]
    source_repository: str
    pod_security_group: str | None = None
    commit_sha: str | None = None
    release_tag: str | None = None


def cluster_addon_labels(
    *,
    base_labels: dict[str, str],
    stack_info: StackInfo,
    service: Services,
    component: Component | None = None,
    alert_tier: AlertTier | None = None,
) -> dict[str, str]:
    """Label a cluster addon's workloads so its alerts can be routed.

    Addons are installed from third-party Helm charts, so they never construct a
    label model of their own and land in the alerting hierarchy as unlabeled --
    which is how APISIX, cert-manager and the shared ingress, the widest blast
    radius in the estate, ended up with nothing for Rootly to route on.

    The base labels win on conflict: `k8s_global_labels` already carries a
    stack identity in some programs, and rewriting it would churn every pod
    template for a value that means the same thing.

    Which Helm value to feed the result to is chart-specific and has to be one
    that does NOT reach `spec.selector` -- a Deployment selector is immutable,
    so a label that lands there forces a delete-and-recreate of the addon.

    `component` and `alert_tier` are optional because several charts expose a
    single label key covering workloads that do not share a role: one
    `commonLabels` for all three VPA Deployments, for instance. Omit whichever
    of the two is not true of every workload the key reaches. A missing tier
    routes on the `severity` catch-all, i.e. today's behaviour; a wrong tier
    routes confidently to the wrong place.

    :param base_labels: The program's shared label dict, merged in last.
    :param stack_info: Supplies the stack and environment labels.
    :param service: The addon, as its own deployable unit.
    :param component: Its functional role, the paging discriminator.
    :param alert_tier: How far an alert about it may escalate.
    """
    return (
        K8sGlobalLabels(
            # Platform engineering owns the addons in every cluster, so the OU
            # is not the tenant whose cluster the addon happens to run in.
            ou=BusinessUnit.operations,
            service=service,
            stack=stack_info,
            component=component,
            alert_tier=alert_tier,
        ).model_dump()
        | base_labels
    )


class AWSBase(BaseModel):
    """Base class for configuration objects to pass to AWS component resources."""

    tags: dict[str, str]
    region: str = "us-east-1"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.tags.update({"pulumi_managed": "true"})

    @field_validator("tags")
    @classmethod
    def enforce_tags(cls, tags: dict[str, str]) -> dict[str, str]:
        if not REQUIRED_TAGS.issubset(tags.keys()):
            msg = f"Not all required tags have been specified. Missing tags: {REQUIRED_TAGS.difference(tags.keys())}"  # noqa: E501
            raise ValueError(msg)
        try:
            BusinessUnit(tags["OU"])
        except ValueError as exc:
            msg = "The OU tag specified is not a valid business unit"
            raise ValueError(msg) from exc
        return tags

    @field_validator("region")
    @classmethod
    def check_region(cls, region: str) -> str:
        if region not in aws_regions():
            msg = "The specified region does not exist"
            raise ValueError(msg)
        return region

    def merged_tags(self, *new_tags: dict[str, str]) -> dict[str, str]:
        """Return a dictionary of existing tags with the ones passed in.

        This generates a new dictionary of tags in order to allow for a broadly
        applicable set of tags to then be updated with specific tags to be set on child
        resources in a ComponentResource class.

        :param *new_tags: One or more dictionaries of specific tags to be set on
                            a child resource.
        :type new_tags: Dict[Text, Text]

        :returns: Merged dictionary of base tags and specific tags to be set on a child
                  resource.

        :rtype: Dict[Text, Text]
        """
        tag_dict = self.tags.copy()
        for tags in new_tags:
            tag_dict.update(tags)
        return tag_dict


GCP_LABEL_KEY_PATTERN = re_compile(r"^[a-z][a-z0-9_-]{0,62}$")
GCP_LABEL_VALUE_PATTERN = re_compile(r"^[a-z0-9_-]{0,63}$")
REQUIRED_LABELS = {"ou", "environment"}


class GCPBase(BaseModel):
    """Base class for configuration objects passed to GCP component resources.

    The GCP analogue of :class:`AWSBase`. GCP labels are the equivalent of AWS
    tags, but the accepted character set is far narrower: keys and values are
    limited to lowercase letters, digits, ``-`` and ``_``, at most 63
    characters, and a key must start with a letter. ``OU``/``Environment``
    therefore become ``ou``/``environment`` here, and both keys and values are
    lowercased before validation so callers can keep passing ``BusinessUnit``
    members and ``StackInfo.name`` unchanged.
    """

    project_id: str
    labels: dict[str, str]
    region: str = "us-east1"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.labels.update({"pulumi_managed": "true"})

    @field_validator("labels")
    @classmethod
    def enforce_labels(cls, labels: dict[str, str]) -> dict[str, str]:
        normalized = {key.lower(): value.lower() for key, value in labels.items()}
        if not REQUIRED_LABELS.issubset(normalized.keys()):
            msg = f"Not all required labels have been specified. Missing labels: {REQUIRED_LABELS.difference(normalized.keys())}"  # noqa: E501
            raise ValueError(msg)
        try:
            BusinessUnit(normalized["ou"])
        except ValueError as exc:
            msg = "The ou label specified is not a valid business unit"
            raise ValueError(msg) from exc
        for key, value in normalized.items():
            if not GCP_LABEL_KEY_PATTERN.match(key):
                msg = f"{key} is not a valid GCP label key"
                raise ValueError(msg)
            if not GCP_LABEL_VALUE_PATTERN.match(value):
                msg = f"{value} is not a valid GCP label value for key {key}"
                raise ValueError(msg)
        return normalized

    def merged_labels(self, *new_labels: dict[str, str]) -> dict[str, str]:
        """Return a dictionary of existing labels with the ones passed in.

        The merged result is re-validated. Additions bypass the constructor, so
        without this a caller could hand a child resource a label GCP will
        reject -- an ``@`` in a value, an over-long key -- and only find out
        when the provider refuses it mid-apply.

        :param *new_labels: One or more dictionaries of specific labels to be set
                            on a child resource.

        :returns: Merged dictionary of base labels and specific labels.
        """
        label_dict = self.labels.copy()
        for labels in new_labels:
            label_dict.update(labels)
        return self.enforce_labels(label_dict)
