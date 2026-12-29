"""Egress NetworkPolicy for the edxapp pods: web, celery and jobs, LMS and CMS.

These pods parse course archives, fetch URLs that other people supply (the course
link checker, video thumbnails and transcripts, LTI tools, SAML metadata) and push
course exports to git, so they need the internet. The policy leaves them that on a
few ports, plus the backing services edxapp is configured with. RDS and ElastiCache
addresses change, so MariaDB and Redis are admitted by port across their VPC, and
their security groups decide which instances answer. A course link, LTI key set or
grade callback on any other port fails.

The Kubernetes API's in-cluster address is refused, but its public endpoint is a
public HTTPS address like any other. The EKS cluster's endpoint settings decide who
can reach that one.
"""

import pulumi
import pulumi_kubernetes as kubernetes

from bridge.lib.magic_numbers import (
    DEFAULT_HTTP_PORT,
    DEFAULT_HTTPS_PORT,
    DEFAULT_MONGODB_PORT,
    DEFAULT_MYSQL_PORT,
    DEFAULT_REDIS_PORT,
    GRAFANA_ALLOY_OTEL_HTTP_PORT,
)
from ol_infrastructure.lib import k8s_egress
from ol_infrastructure.lib.pulumi_helper import StackInfo

# The policy limits the pods with this ol.mit.edu/service label and one of these
# ol.mit.edu/component labels. edx-notes, codejail and xqwatcher share the namespace
# under other service labels. The Meilisearch key job has no component label, so the
# policy leaves it out.
EDXAPP_SERVICE = "openedx"
EDXAPP_COMPONENTS = [
    # Set by OLApplicationK8s on the LMS and CMS pods it creates.
    "webapp",
    "deploy-job",
    "scheduled-job",
    "dev-shell",
    # Set in k8s_resources.py.
    "edxapp-lms-celery",
    "edxapp-lms-high-mem-celery",
    "edxapp-lms-beat",
    "edxapp-lms-process-scheduled-emails",
    "edxapp-cms-celery",
    "edxapp-cms-export-celery",
    "edxapp-cms-dubbing-celery",
]
CODEJAIL_PORT = 8000
MEILISEARCH_PORT = 7700
SMTP_SUBMISSION_PORT = 587
SSH_PORT = 22
TYPESENSE_PORT = 8108
# Where mongodb_atlas routes the VPC peering connection to Atlas. Atlas hostnames
# resolve to these addresses from the peered VPC, which is where the mitx pods run.
# The other deployments' pods run outside theirs and reach Atlas publicly.
ATLAS_PEERING_CIDR = "192.168.248.0/21"


def _vpc_service_rule(
    vpc: pulumi.Output, port: int
) -> kubernetes.networking.v1.NetworkPolicyEgressRuleArgs:
    # The network stack exports no pod subnets for a VPC that hosts no cluster.
    return k8s_egress.vpc_rule(
        vpc["cidr"],
        [port],
        except_cidrs=vpc.apply(lambda exports: exports.get("k8s_pod_subnet_cidrs", [])),
    )


def edxapp_pod_selector() -> kubernetes.meta.v1.LabelSelectorArgs:
    """Select the edxapp pods and no other workload in their namespace.

    :returns: The selector.
    :rtype: kubernetes.meta.v1.LabelSelectorArgs
    """
    return kubernetes.meta.v1.LabelSelectorArgs(
        match_labels={"ol.mit.edu/service": EDXAPP_SERVICE},
        match_expressions=[
            kubernetes.meta.v1.LabelSelectorRequirementArgs(
                key="ol.mit.edu/component",
                operator="In",
                values=EDXAPP_COMPONENTS,
            )
        ],
    )


def edxapp_egress_rules(
    env_prefix: str,
    database_vpc: pulumi.Output,
    cache_vpc: pulumi.Output,
) -> list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs]:
    """List what the edxapp pods may connect to.

    :param env_prefix: The deployment, e.g. ``mitxonline``, which names its
        Typesense cluster.
    :param database_vpc: Network stack export of the VPC holding MariaDB.
    :param cache_vpc: Network stack export of the VPC holding Redis.
    :returns: The egress rules.
    :rtype: list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs]
    """
    return [
        k8s_egress.dns_rule(),
        k8s_egress.public_tcp_rule(
            [
                DEFAULT_HTTPS_PORT,
                DEFAULT_HTTP_PORT,  # course links and thumbnails at http:// URLs
                SSH_PORT,  # course exports to and imports from git
                SMTP_SUBMISSION_PORT,  # mail through Mailgun
                DEFAULT_MONGODB_PORT,
            ]
        ),
        k8s_egress.vpc_rule(ATLAS_PEERING_CIDR, [DEFAULT_MONGODB_PORT]),
        _vpc_service_rule(database_vpc, DEFAULT_MYSQL_PORT),
        _vpc_service_rule(cache_vpc, DEFAULT_REDIS_PORT),
        k8s_egress.pods_rule({"ol.mit.edu/service": "codejail"}, [CODEJAIL_PORT]),
        k8s_egress.pods_rule(
            {"app.kubernetes.io/name": "meilisearch"}, [MEILISEARCH_PORT]
        ),
        k8s_egress.pods_rule({"app": f"{env_prefix}-ts-sts"}, [TYPESENSE_PORT]),
        k8s_egress.pods_rule(
            {"app.kubernetes.io/name": "alloy-receiver"},
            [GRAFANA_ALLOY_OTEL_HTTP_PORT],
            namespace="grafana",
        ),
    ]


def create_edxapp_egress_policy(
    stack_info: StackInfo,
    namespace: str,
    labels: dict[str, str],
    database_vpc: pulumi.Output,
    cache_vpc: pulumi.Output,
) -> kubernetes.networking.v1.NetworkPolicy:
    """Limit what the edxapp pods can connect to.

    :param stack_info: The stack being deployed.
    :param namespace: The deployment's namespace.
    :param labels: Labels for the policy.
    :param database_vpc: Network stack export of the VPC holding MariaDB.
    :param cache_vpc: Network stack export of the VPC holding Redis.
    :returns: The policy.
    :rtype: kubernetes.networking.v1.NetworkPolicy
    """
    return k8s_egress.egress_policy(
        f"ol-{stack_info.env_prefix}-edxapp-egress-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{stack_info.env_prefix}-{stack_info.env_suffix}-edxapp-egress",
            namespace=namespace,
            labels=labels,
        ),
        pod_selector=edxapp_pod_selector(),
        rules=edxapp_egress_rules(stack_info.env_prefix, database_vpc, cache_vpc),
    )
