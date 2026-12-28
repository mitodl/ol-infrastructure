"""
Manage the creation of VPC infrastructure and the peering relationships between them.

In addition to creating the VPCs, it will also import existing ones based on the defined
CIDR block.  Some of these environments were previously created with SaltStack.  In that
code we defaulted to the first network being at `x.x.1.0/24`, whereas in the OLVPC
component the first subnet defaults to being at `x.x.0.0/24`.  Due to this disparity,
some of the networks defined below specify 4 subnets, which results in a `x.x.0.0/24`
network being created, while also importing the remaining 3 subnets.  If only 3 subnets
were specified then one of the existing networks would not be managed with Pulumi.
"""

import json
from typing import Any

from edge_blocks import (
    attach_dns_firewall,
    deny_addresses,
    dns_firewall_rule_group,
)
from pulumi import Config, ResourceOptions, export
from pulumi_aws import ec2, get_caller_identity, route53, s3
from security_groups import default_group, public_ssh, public_web

from ol_infrastructure.components.aws.olvpc import (
    OLVPC,
    OLVPCConfig,
    OLVPCPeeringConnection,
)
from ol_infrastructure.components.aws.s3 import OLBucket, S3BucketConfig
from ol_infrastructure.lib.aws.ec2_helper import default_egress_args
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION
from ol_infrastructure.lib.exfiltration_domains import (
    CAPTURE_AND_TUNNEL_DOMAINS,
    PASTE_DOMAINS,
)
from ol_infrastructure.lib.pulumi_helper import parse_stack


def vpc_exports(vpc: OLVPC, peers: list[str] | None = None) -> dict[str, Any]:
    """Create a consistent structure for VPC stack exports.

    :param vpc: The VPC whose data you would like to export
    :type vpc: OLVPC

    :param peers: A list of the VPC peers that connect to this network.
    :type peers: Optional[List[Text]]

    :returns: A dictionary of data to be exported

    :rtype: Dict[Text, Any]
    """
    return_value = {
        "cidr": vpc.olvpc.cidr_block,
        "cidr_v6": vpc.olvpc.ipv6_cidr_block,
        "id": vpc.olvpc.id,
        "name": vpc.vpc_config.vpc_name,
        "peers": peers or [],
        "region": vpc.vpc_config.region,
        "rds_subnet": vpc.db_subnet_group.name,
        "elasticache_subnet": vpc.cache_subnet_group.name,
        "subnet_ids": [subnet.id for subnet in vpc.olvpc_subnets],
        "subnet_zones": [subnet.availability_zone for subnet in vpc.olvpc_subnets],
        "route_table_id": vpc.route_table.id,
    }
    if vpc.k8s_service_subnet and vpc.k8s_private_subnets:
        return_value["k8s_service_subnet_cidr"] = str(vpc.k8s_service_subnet)
        return_value["k8s_pod_subnet_cidrs"] = [
            k8s_pod_subnet.cidr_block for k8s_pod_subnet in vpc.k8s_private_subnets
        ]
        return_value["k8s_pod_subnet_ids"] = [
            k8s_pod_subnet.id for k8s_pod_subnet in vpc.k8s_private_subnets
        ]
        return_value["k8s_pod_subnet_zones"] = [
            k8s_pod_subnet.availability_zone
            for k8s_pod_subnet in vpc.k8s_private_subnets
        ]
        return_value["k8s_public_subnet_cidrs"] = [
            k8s_public_subnet.cidr_block for k8s_public_subnet in vpc.k8s_public_subnets
        ]
        return_value["k8s_public_subnet_ids"] = [
            k8s_public_subnet.id for k8s_public_subnet in vpc.k8s_public_subnets
        ]
        return_value["k8s_public_subnet_zones"] = [
            k8s_public_subnet.availability_zone
            for k8s_public_subnet in vpc.k8s_public_subnets
        ]
        return_value["k8s_nat_gateway_ids"] = [
            gateway.id for gateway in vpc.k8s_nat_gateways
        ]
        return_value["k8s_nat_gateway_public_ips"] = [
            gateway.public_ip for gateway in vpc.k8s_nat_gateways
        ]
    return return_value


stack_info = parse_stack()

apps_config = Config("apps_vpc")
applications_vpc_config = OLVPCConfig(
    vpc_name=f"applications-{stack_info.env_suffix}",
    cidr_block=apps_config.require("cidr_block"),
    num_subnets=5,
    tags={
        "OU": "operations",
        "Environment": f"applications-{stack_info.env_suffix}",
        "business_unit": "operations",
        "Name": f"OL Applications {stack_info.name}",
    },
    k8s_nat_gateway_config=apps_config.require("k8s_nat_gateway_config"),
    k8s_subnet_pair_configs=apps_config.require_object("k8s_subnet_pair_configs"),
    k8s_service_subnet=apps_config.get("k8s_service_subnet") or None,
)
applications_vpc = OLVPC(applications_vpc_config)

data_config = Config("data_vpc")
data_vpc_config = OLVPCConfig(
    vpc_name=f"ol-data-{stack_info.env_suffix}",
    cidr_block=data_config.require("cidr_block"),
    num_subnets=3,
    tags={
        "OU": "data",
        "Environment": f"data-{stack_info.env_suffix}",
        "business_unit": "data",
        "Name": f"{stack_info.name} Data Services",
    },
    k8s_nat_gateway_config=data_config.require("k8s_nat_gateway_config"),
    k8s_subnet_pair_configs=data_config.require_object("k8s_subnet_pair_configs"),
    k8s_service_subnet=data_config.get("k8s_service_subnet") or None,
)
data_vpc = OLVPC(data_vpc_config)

ops_config = Config("operations_vpc")
operations_vpc_config = OLVPCConfig(
    vpc_name=ops_config.require("name"),
    cidr_block=ops_config.require("cidr_block"),
    num_subnets=4,
    tags={
        "OU": "operations",
        "Environment": f"operations-{stack_info.env_suffix}",
        "business_unit": "operations",
        "Name": f"Operations {stack_info.name}",
    },
    k8s_nat_gateway_config=ops_config.require("k8s_nat_gateway_config"),
    k8s_subnet_pair_configs=ops_config.require_object("k8s_subnet_pair_configs"),
    k8s_service_subnet=ops_config.get("k8s_service_subnet") or None,
)
operations_vpc = OLVPC(operations_vpc_config)

mitx_config = Config("residential_vpc")
residential_mitx_vpc_config = OLVPCConfig(
    vpc_name=f"mitx-{stack_info.env_suffix}",
    cidr_block=mitx_config.require("cidr_block"),
    num_subnets=4,
    tags={
        "OU": "residential",
        "Environment": f"mitx-{stack_info.env_suffix}",
        "business_unit": "residential",
        "Name": f"MITx {stack_info.name}",
    },
    k8s_nat_gateway_config=mitx_config.require("k8s_nat_gateway_config"),
    k8s_subnet_pair_configs=mitx_config.require_object("k8s_subnet_pair_configs"),
    k8s_service_subnet=mitx_config.get("k8s_service_subnet") or None,
)
residential_mitx_vpc = OLVPC(residential_mitx_vpc_config)

mitx_staging_config = Config("residential_staging_vpc")
residential_mitx_staging_vpc_config = OLVPCConfig(
    vpc_name=f"mitx-staging-{stack_info.env_suffix}",
    cidr_block=mitx_staging_config.require("cidr_block"),
    num_subnets=3,
    tags={
        "OU": "residential-staging",
        "Environment": f"mitx-staging-{stack_info.env_suffix}",
        "business_unit": "residential-staging",
        "Name": f"MITx {stack_info.name} Staging",
    },
)
residential_mitx_staging_vpc = OLVPC(residential_mitx_staging_vpc_config)

mitx_online_config = Config("mitx_online_vpc")
mitx_online_vpc_config = OLVPCConfig(
    vpc_name=f"mitx-online-{stack_info.env_suffix}",
    cidr_block=mitx_online_config.require("cidr_block"),
    num_subnets=5,
    tags={
        "OU": "mitxonline",
        "Environment": f"mitxonline-{stack_info.env_suffix}",
        "business_unit": "mitxonline",
        "Name": f"MITx Online {stack_info.name}",
    },
)
mitx_online_vpc = OLVPC(mitx_online_vpc_config)

xpro_config = Config("xpro_vpc")
xpro_vpc_config = OLVPCConfig(
    vpc_name=f"mitxpro-{stack_info.env_suffix}",
    cidr_block=xpro_config.require("cidr_block"),
    num_subnets=4,
    tags={
        "OU": "mitxpro",
        "Environment": f"mitxpro-{stack_info.env_suffix}",
        "business_unit": "mitxpro",
        "Name": f"xPro {stack_info.name}",
    },
)
xpro_vpc = OLVPC(xpro_vpc_config)

data_vpc_exports = vpc_exports(
    data_vpc,
    [
        "applications_vpc",
        "mitxonline_vpc",
        "operations_vpc",
        "residential_mitx_vpc",
        "residential_mitx_staging_vpc",
        "xpro_vpc",
    ],
)
data_vpc_exports.update(
    {
        "security_groups": {
            "default": data_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(data_vpc_config.vpc_name, data_vpc.olvpc)(
                tags=data_vpc_config.merged_tags(
                    {"Name": f"ol-data-{stack_info.env_suffix}-public-web"}
                ),
                name=f"ol-data-{stack_info.env_suffix}-public-web",
            ).id,
            "orchestrator": ec2.SecurityGroup(
                f"{data_vpc_config.vpc_name}-data-orchestrator",
                description="Security group used by the data orchestration engine",
                vpc_id=data_vpc.olvpc.id,
                ingress=[],
                egress=[],
                tags=data_vpc_config.merged_tags(
                    {"Name": f"ol-data-{stack_info.env_suffix}-data-orchestrator"}
                ),
            ).id,
            "integrator": ec2.SecurityGroup(
                f"{data_vpc_config.vpc_name}-data-integrator",
                description="Security group used by the data integration engine",
                vpc_id=data_vpc.olvpc.id,
                ingress=[],
                egress=default_egress_args,
                tags=data_vpc_config.merged_tags(
                    {"Name": f"ol-data-{stack_info.env_suffix}-data-integrator"}
                ),
            ).id,
        }
    }
)
export("data_vpc", data_vpc_exports)

residential_mitx_vpc_exports = vpc_exports(
    residential_mitx_vpc, ["data_vpc", "operations_vpc"]
)
residential_mitx_vpc_exports.update(
    {
        "security_groups": {
            "default": residential_mitx_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(
                residential_mitx_vpc_config.vpc_name, residential_mitx_vpc.olvpc
            )(
                tags=residential_mitx_vpc_config.merged_tags(
                    {"Name": f"mitx-{stack_info.env_suffix}-public-web"}
                ),
                name=f"mitx-{stack_info.env_suffix}-public-web",
            ).id,
        }
    }
)
export("residential_mitx_vpc", residential_mitx_vpc_exports)

residential_mitx_staging_vpc_exports = vpc_exports(
    residential_mitx_staging_vpc, ["operations_vpc"]
)
residential_mitx_staging_vpc_exports.update(
    {
        "security_groups": {
            "default": residential_mitx_staging_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(
                residential_mitx_staging_vpc_config.vpc_name,
                residential_mitx_staging_vpc.olvpc,
            )(
                tags=residential_mitx_staging_vpc_config.merged_tags(
                    {"Name": f"mitx-staging-{stack_info.env_suffix}-public-web"}
                ),
                name=f"mitx-staging-{stack_info.env_suffix}-public-web",
            ).id,
        }
    }
)
export("residential_mitx_staging_vpc", residential_mitx_staging_vpc_exports)

mitx_online_vpc_exports = vpc_exports(mitx_online_vpc, ["data_vpc", "operations_vpc"])
mitx_online_vpc_exports.update(
    {
        "security_groups": {
            "default": mitx_online_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(mitx_online_vpc_config.vpc_name, mitx_online_vpc.olvpc)(
                tags=mitx_online_vpc_config.merged_tags(
                    {"Name": f"mitxonline-{stack_info.env_suffix}-public-web"}
                ),
                name=f"mitxonline-{stack_info.env_suffix}-public-web",
            ).id,
        }
    }
)
export("mitxonline_vpc", mitx_online_vpc_exports)

xpro_vpc_exports = vpc_exports(xpro_vpc, ["data_vpc", "operations_vpc"])
xpro_vpc_exports.update(
    {
        "security_groups": {
            "default": xpro_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(xpro_vpc_config.vpc_name, xpro_vpc.olvpc)(
                tags=xpro_vpc_config.merged_tags(
                    {"Name": f"mitxpro-{stack_info.env_suffix}-public-web"}
                ),
                name=f"mitxpro-{stack_info.env_suffix}-public-web",
            ).id,
        }
    }
)
export("xpro_vpc", xpro_vpc_exports)

applications_vpc_exports = vpc_exports(applications_vpc, ["data_vpc", "operations_vpc"])
applications_vpc_exports.update(
    {
        "security_groups": {
            "default": applications_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(applications_vpc_config.vpc_name, applications_vpc.olvpc)(
                tags=applications_vpc_config.merged_tags(
                    {"Name": f"applications-{stack_info.env_suffix}-public-web"}
                ),
                name=f"applications-{stack_info.env_suffix}-public-web",
            ).id,
        }
    }
)
export("applications_vpc", applications_vpc_exports)

operations_vpc_exports = vpc_exports(
    operations_vpc,
    [
        "applications_vpc",
        "data_vpc",
        "mitxonline_vpc",
        "residential_mitx_vpc",
        "residential_mitx_staging_vpc",
        "xpro_vpc",
    ],
)
celery_monitoring_security_group = ec2.SecurityGroup(
    "operations-celery-monitoring",
    description="Security group for Leek service for Celery Monitoring",
    vpc_id=operations_vpc.olvpc.id,
    ingress=[],
    egress=default_egress_args,
    tags=operations_vpc_config.merged_tags(
        {"Name": f"operations-{stack_info.env_suffix}-celery-monitoring"}
    ),
)

operations_vpc_exports.update(
    {
        "security_groups": {
            "celery_monitoring": {
                "id": celery_monitoring_security_group.id,
                "name": celery_monitoring_security_group.name,
            },
            "default": operations_vpc.olvpc.id.apply(default_group).id,
            "web": public_web(operations_vpc_config.vpc_name, operations_vpc.olvpc)(
                tags=operations_vpc_config.merged_tags(
                    {"Name": f"operations-{stack_info.env_suffix}-public-web"}
                ),
                name=f"operations-{stack_info.env_suffix}-public-web",
            ).id,
            "ssh": public_ssh(operations_vpc_config.vpc_name, operations_vpc.olvpc)(
                tags=operations_vpc_config.merged_tags(
                    {"Name": f"operations-{stack_info.env_suffix}-public-ssh"}
                ),
                name=f"operations-{stack_info.env_suffix}-public-ssh",
            ).id,
        }
    }
)
export("operations_vpc", operations_vpc_exports)

data_to_mitx_online_peer = OLVPCPeeringConnection(
    f"ol-data-{stack_info.env_suffix}-to-mitx-online-{stack_info.env_suffix}-vpc-peer",
    data_vpc,
    mitx_online_vpc,
)
data_to_mitx_peer = OLVPCPeeringConnection(
    f"ol-data-{stack_info.env_suffix}-to-residential-mitx-{stack_info.env_suffix}-vpc-peer",
    data_vpc,
    residential_mitx_vpc,
)
data_to_mitx_staging_peer = OLVPCPeeringConnection(
    f"ol-data-{stack_info.env_suffix}-to-residential-mitx-staging-{stack_info.env_suffix}-vpc-peer",
    data_vpc,
    residential_mitx_staging_vpc,
)
data_to_applications_peer = OLVPCPeeringConnection(
    f"ol-data-{stack_info.env_suffix}-to-applications-{stack_info.env_suffix}-vpc-peer",
    data_vpc,
    applications_vpc,
)
data_to_xpro_peer = OLVPCPeeringConnection(
    f"ol-data-{stack_info.env_suffix}-to-mitxpro-{stack_info.env_suffix}-vpc-peer",
    data_vpc,
    xpro_vpc,
)
operations_to_applications_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-applications-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    applications_vpc,
)
operations_to_data_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-ol-data-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    data_vpc,
)
operations_to_mitx_online_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-mitx-online-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    mitx_online_vpc,
)
operations_to_mitx_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-residential-mitx-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    residential_mitx_vpc,
)
operations_to_mitx_staging_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-residential-mitx-staging-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    residential_mitx_staging_vpc,
)
operations_to_xpro_peer = OLVPCPeeringConnection(
    f"ol-operations-{stack_info.env_suffix}-to-mitxpro-{stack_info.env_suffix}-vpc-peer",
    operations_vpc,
    xpro_vpc,
)
applications_to_mitx_online_peer = OLVPCPeeringConnection(
    f"ol-applications-{stack_info.env_suffix}-to-mitx-online-{stack_info.env_suffix}-vpc-peer",
    applications_vpc,
    mitx_online_vpc,
)
applications_to_xpro_online_peer = OLVPCPeeringConnection(
    f"ol-applications-{stack_info.env_suffix}-to-xpro-{stack_info.env_suffix}-vpc-peer",
    applications_vpc,
    xpro_vpc,
)
mitx_staging_to_mitx_peer = OLVPCPeeringConnection(
    f"ol-mitx-staging-{stack_info.env_suffix}-to-mitx-{stack_info.env_suffix}-vpc-peer",
    residential_mitx_staging_vpc,
    residential_mitx_vpc,
)

# Flow logs and Resolver query logs for the VPCs that host an EKS cluster. In
# the December 2026 compromise, pod-to-service connections and DNS lookups of
# exfiltration hosts left no record anywhere.
audit_logs_config = Config("vpc_audit_logs")


def log_delivery_bucket(
    bucket_name: str, write_prefix: str, write_condition: dict[str, Any]
) -> OLBucket:
    """Create an S3 bucket that delivery.logs.amazonaws.com writes vended logs to.

    :param bucket_name: Name of the bucket.
    :param write_prefix: Key prefix the service writes under, ending in ``/``.
    :param write_condition: Condition on the service's s3:PutObject grant.
    :returns: The bucket.
    :rtype: OLBucket
    """
    bucket_arn = f"arn:aws:s3:::{bucket_name}"
    return OLBucket(
        bucket_name,
        S3BucketConfig(
            bucket_name=bucket_name,
            server_side_encryption_enabled=True,
            sse_algorithm="AES256",
            bucket_key_enabled=True,
            intelligent_tiering_enabled=False,
            lifecycle_rules=[
                s3.BucketLifecycleConfigurationRuleArgs(
                    id="expire-audit-logs",
                    status="Enabled",
                    filter=s3.BucketLifecycleConfigurationRuleFilterArgs(prefix=""),
                    expiration=s3.BucketLifecycleConfigurationRuleExpirationArgs(
                        days=audit_logs_config.require_int("retention_days"),
                    ),
                )
            ],
            bucket_policy_document=json.dumps(
                {
                    "Version": IAM_POLICY_VERSION,
                    "Statement": [
                        {
                            "Sid": "AWSLogDeliveryWrite",
                            "Effect": "Allow",
                            "Principal": {"Service": "delivery.logs.amazonaws.com"},
                            "Action": "s3:PutObject",
                            "Resource": f"{bucket_arn}/{write_prefix}*",
                            "Condition": write_condition,
                        },
                        {
                            "Sid": "AWSLogDeliveryAclCheck",
                            "Effect": "Allow",
                            "Principal": {"Service": "delivery.logs.amazonaws.com"},
                            "Action": "s3:GetBucketAcl",
                            "Resource": bucket_arn,
                            "Condition": {
                                "StringEquals": {
                                    "aws:SourceAccount": write_condition[
                                        "StringEquals"
                                    ]["aws:SourceAccount"]
                                }
                            },
                        },
                    ],
                }
            ),
            tags={
                "OU": "operations",
                "Environment": f"operations-{stack_info.env_suffix}",
                "business_unit": "operations",
            },
        ),
    )


if audit_logs_config.get_bool("enabled"):
    aws_account_id = get_caller_identity().account_id
    # One bucket per log type. Creating a flow log as a caller that can read
    # and write the bucket policy makes AWS replace the whole policy with its
    # own flow-log grant, which would drop Resolver's grant from a shared
    # bucket. Each policy here mirrors that service's documented grant, so a
    # replacement changes nothing that delivery depends on.
    flow_logs_bucket = log_delivery_bucket(
        f"ol-vpc-flow-logs-{stack_info.env_suffix}",
        write_prefix=f"AWSLogs/aws-account-id={aws_account_id}/",
        write_condition={
            "StringEquals": {
                "aws:SourceAccount": aws_account_id,
                "s3:x-amz-acl": "bucket-owner-full-control",
            },
            "ArnLike": {
                "aws:SourceArn": (
                    f"arn:aws:logs:{Config('aws').require('region')}:{aws_account_id}:*"
                )
            },
        },
    )
    dns_query_logs_bucket = log_delivery_bucket(
        f"ol-vpc-dns-query-logs-{stack_info.env_suffix}",
        write_prefix=f"AWSLogs/{aws_account_id}/",
        write_condition={"StringEquals": {"aws:SourceAccount": aws_account_id}},
    )

    # The v5 fields that tell pod traffic apart: with prefix delegation a pod's
    # address sits on its node's ENI, so pkt-srcaddr/pkt-dstaddr carry the pod
    # IP where srcaddr/dstaddr would show the node.
    flow_log_fields = [
        "version",
        "account-id",
        "vpc-id",
        "subnet-id",
        "instance-id",
        "interface-id",
        "az-id",
        "type",
        "srcaddr",
        "dstaddr",
        "srcport",
        "dstport",
        "pkt-srcaddr",
        "pkt-dstaddr",
        "pkt-src-aws-service",
        "pkt-dst-aws-service",
        "protocol",
        "tcp-flags",
        "flow-direction",
        "traffic-path",
        "packets",
        "bytes",
        "start",
        "end",
        "action",
        "log-status",
    ]
    resolver_query_log_config = route53.ResolverQueryLogConfig(
        f"ol-vpc-dns-query-logs-{stack_info.env_suffix}",
        name=f"ol-vpc-dns-query-logs-{stack_info.env_suffix}",
        destination_arn=dns_query_logs_bucket.bucket_v2.arn,
        tags={"OU": "operations", "Environment": f"operations-{stack_info.env_suffix}"},
        opts=ResourceOptions(depends_on=[dns_query_logs_bucket]),
    )
    for audited_vpc in (
        applications_vpc,
        data_vpc,
        operations_vpc,
        residential_mitx_vpc,
    ):
        ec2.FlowLog(
            f"{audited_vpc.vpc_config.vpc_name}-flow-log",
            vpc_id=audited_vpc.olvpc.id,
            traffic_type="ALL",
            log_destination_type="s3",
            log_destination=flow_logs_bucket.bucket_v2.arn,
            log_format=" ".join(f"${{{field}}}" for field in flow_log_fields),
            max_aggregation_interval=600,
            destination_options=ec2.FlowLogDestinationOptionsArgs(
                file_format="parquet",
                hive_compatible_partitions=True,
                per_hour_partition=True,
            ),
            tags=audited_vpc.vpc_config.merged_tags(
                {"Name": f"{audited_vpc.vpc_config.vpc_name}-flow-log"}
            ),
            opts=ResourceOptions(depends_on=[flow_logs_bucket]),
        )
        route53.ResolverQueryLogConfigAssociation(
            f"{audited_vpc.vpc_config.vpc_name}-dns-query-log-association",
            resolver_query_log_config_id=resolver_query_log_config.id,
            resource_id=audited_vpc.olvpc.id,
        )
    export(
        "vpc_audit_logs",
        {
            "flow_logs_bucket_name": flow_logs_bucket.bucket_v2.bucket,
            "dns_query_logs_bucket_name": dns_query_logs_bucket.bucket_v2.bucket,
        },
    )

# Applications and data are the two VPCs the December 2026 attacker worked from.
edge_blocks_config = Config("edge_blocks")
# Networks by ACL rule number, e.g. {"10": "192.0.2.7"}. Encrypted in the stack
# config because this repository is public.
blocked_networks: dict[str, str] = (
    edge_blocks_config.get_object("blocked_networks") or {}
)
for exposed_vpc in (applications_vpc, data_vpc):
    deny_addresses(exposed_vpc, blocked_networks)

if edge_blocks_config.get_bool("dns_firewall_enabled"):
    dns_firewall_tags = {
        "OU": "operations",
        "Environment": f"operations-{stack_info.env_suffix}",
    }
    capture_and_tunnel_rule_group = dns_firewall_rule_group(
        f"capture-and-tunnel-services-{stack_info.env_suffix}",
        CAPTURE_AND_TUNNEL_DOMAINS,
        dns_firewall_tags,
    )
    paste_rule_group = dns_firewall_rule_group(
        f"paste-services-{stack_info.env_suffix}", PASTE_DOMAINS, dns_firewall_tags
    )
    attach_dns_firewall(
        data_vpc,
        {"capture": capture_and_tunnel_rule_group, "paste": paste_rule_group},
    )
    # Learner notebooks run here, and learners use paste sites.
    attach_dns_firewall(applications_vpc, {"capture": capture_and_tunnel_rule_group})
