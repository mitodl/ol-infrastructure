"""Egress NetworkPolicy for the CMS celery workers.

These workers parse course archives, fetch URLs that course authors supply (the
course link checker, video thumbnails and transcripts) and push course exports to
git, so they need the internet. The policy leaves them that on a few ports, plus
the backing services Studio is configured with. RDS and ElastiCache addresses
change, so MariaDB and Redis are admitted by port across their VPC, and their
security groups decide which instances answer. A course link on any other port
fails the link checker.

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

# The values of the ol.mit.edu/component label on the workers the policy limits.
CMS_CELERY_COMPONENTS = [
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


def cms_celery_egress_rules(
    env_prefix: str,
    database_vpc: pulumi.Output,
    cache_vpc: pulumi.Output,
) -> list[kubernetes.networking.v1.NetworkPolicyEgressRuleArgs]:
    """List what the CMS celery workers may connect to.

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
                SSH_PORT,  # course exports to GitHub
                SMTP_SUBMISSION_PORT,  # xPRO sends mail through Mailgun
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


def create_cms_celery_egress_policy(
    stack_info: StackInfo,
    namespace: str,
    labels: dict[str, str],
    database_vpc: pulumi.Output,
    cache_vpc: pulumi.Output,
) -> kubernetes.networking.v1.NetworkPolicy:
    """Limit what the CMS celery workers can connect to.

    :param stack_info: The stack being deployed.
    :param namespace: The deployment's namespace.
    :param labels: Labels for the policy.
    :param database_vpc: Network stack export of the VPC holding MariaDB.
    :param cache_vpc: Network stack export of the VPC holding Redis.
    :returns: The policy.
    :rtype: kubernetes.networking.v1.NetworkPolicy
    """
    return k8s_egress.egress_policy(
        f"ol-{stack_info.env_prefix}-edxapp-cms-celery-egress-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=f"{stack_info.env_prefix}-{stack_info.env_suffix}-edxapp-cms-celery-egress",
            namespace=namespace,
            labels=labels,
        ),
        pod_selector=k8s_egress.label_in("ol.mit.edu/component", CMS_CELERY_COMPONENTS),
        rules=cms_celery_egress_rules(stack_info.env_prefix, database_vpc, cache_vpc),
    )
