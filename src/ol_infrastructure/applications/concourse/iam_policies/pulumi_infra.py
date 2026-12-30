from ol_infrastructure.infrastructure.monitoring.s3_data_events import (
    ARCHIVE_BUCKET_NAME,
    TRAIL_NAME,
)
from ol_infrastructure.lib.aws.iam_helper import (
    ADMINISTRATOR_ACCESS_POLICY_ARN,
    CONSOLE_GROUP_PATH,
    CONSOLE_REQUIRE_MFA_POLICY_NAME,
    EKS_DEVELOPER_USERNAMES,
    IAM_POLICY_VERSION,
    READ_ONLY_ACCESS_POLICY_ARN,
)

# IAM groups that infrastructure/aws/iam/__main__.py provisions at the
# default "/" path rather than under /ol-applications/* or
# /ol-infrastructure/*. Kept explicit (not a wildcard) so IAM self-management
# stays scoped to exactly the resources this worker actually needs to manage.
_DEFAULT_PATH_MANAGED_GROUP_NAMES = ["Admins", "EKSAdmins", "EKSDevelopers"]

# AWS Permissions Document
# Least-privilege policy for the infra worker pool, the only pool that runs
# pulumi_job() steps. Derived from real usage: IAM Access Analyzer's
# CloudTrail-based policy generation (last 14 days) merged with its
# unused-access finding history (per-action lastAccessed back to Feb 2025,
# which covers infrequent actions like cert renewal or DNS zone creation that
# don't fire in any single 14-day window), plus the AMI-lifecycle EC2 actions
# from iam_policies/infra.py and iam_policies/cloud_custodian.py (Packer
# builds also run on this pool and are cadence-driven enough that they didn't
# reliably show up in either usage-history source).
#
# IAM self-management actions are scoped to the /ol-applications/*,
# /ol-data/*, and /ol-infrastructure/* paths this repo provisions under,
# rather than Resource: "*" -- closing the self-escalation path found via
# CloudTrail (this role successfully called iam:AttachRolePolicy on itself
# under its prior AdministratorAccess grant).
policy_definition = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "acm-pca:DescribeCertificateAuthority",
                "acm-pca:GetCertificate",
                "acm-pca:GetCertificateAuthorityCertificate",
                "acm-pca:IssueCertificate",
                "acm-pca:ListTags",
                "acm:DeleteCertificate",
                "acm:DescribeCertificate",
                "acm:ExportCertificate",
                "acm:GetAccountConfiguration",
                "acm:GetCertificate",
                "acm:ImportCertificate",
                "acm:ListCertificates",
                "acm:ListTagsForCertificate",
                "acm:PutAccountConfiguration",
                "acm:RenewCertificate",
                "acm:RequestCertificate",
                "acm:ResendValidationEmail",
                "acm:UpdateCertificateOptions",
                "athena:GetWorkGroup",
                "athena:ListTagsForResource",
                "autoscaling:CancelInstanceRefresh",
                "autoscaling:CompleteLifecycleAction",
                "autoscaling:CreateAutoScalingGroup",
                "autoscaling:CreateOrUpdateTags",
                "autoscaling:DeleteAutoScalingGroup",
                "autoscaling:DeletePolicy",
                "autoscaling:DescribeAutoScalingGroups",
                "autoscaling:DescribeAutoScalingInstances",
                "autoscaling:DescribeInstanceRefreshes",
                "autoscaling:DescribeLaunchConfigurations",
                "autoscaling:DescribeLifecycleHooks",
                "autoscaling:DescribePolicies",
                "autoscaling:DescribeScalingActivities",
                "autoscaling:PutLifecycleHook",
                "autoscaling:PutScalingPolicy",
                "autoscaling:ResumeProcesses",
                "autoscaling:SetInstanceHealth",
                "autoscaling:SetInstanceProtection",
                "autoscaling:StartInstanceRefresh",
                "autoscaling:UpdateAutoScalingGroup",
                "backup:CreateBackupPlan",
                "backup:CreateBackupSelection",
                "backup:CreateBackupVault",
                "backup:DeleteBackupPlan",
                "backup:DeleteBackupSelection",
                "backup:DeleteBackupVault",
                "backup:DescribeBackupVault",
                "backup:GetBackupPlan",
                "backup:GetBackupSelection",
                "backup:ListTags",
                "backup:TagResource",
                "cloudfront:CreateResponseHeadersPolicy",
                "cloudfront:GetCloudFrontOriginAccessIdentity",
                "cloudfront:GetDistribution",
                "cloudfront:GetResponseHeadersPolicy",
                "cloudfront:ListTagsForResource",
                "cloudfront:UpdateDistribution",
                # Reads for the S3 data-events trail; its writes are scoped to
                # that trail below.
                "cloudtrail:DescribeTrails",
                "cloudtrail:GetEventSelectors",
                "cloudtrail:GetInsightSelectors",
                "cloudtrail:GetTrail",
                "cloudtrail:GetTrailStatus",
                "cloudtrail:ListTags",
                "cloudwatch:DeleteAlarms",
                "cloudwatch:DescribeAlarms",
                "cloudwatch:ListTagsForResource",
                "cloudwatch:PutMetricAlarm",
                "ec2:AcceptVpcPeeringConnection",
                "ec2:AllocateAddress",
                "ec2:AssociateAddress",
                "ec2:AssociateRouteTable",
                "ec2:AttachVolume",
                "ec2:AuthorizeSecurityGroupEgress",
                "ec2:AuthorizeSecurityGroupIngress",
                "ec2:CopyImage",
                "ec2:CreateImage",
                # infrastructure/aws/network writes VPC flow logs to S3; the
                # flow-log calls also need logs:CreateLogDelivery below.
                "ec2:CreateFlowLogs",
                "ec2:CreateKeyPair",
                "ec2:CreateLaunchTemplateVersion",
                "ec2:CreateSnapshot",
                "ec2:CreateNatGateway",
                "ec2:CreateRoute",
                "ec2:CreateRouteTable",
                "ec2:CreateSecurityGroup",
                "ec2:CreateSubnet",
                "ec2:CreateTags",
                "ec2:CreateVpcEndpoint",
                "ec2:CreateVolume",
                "ec2:CreateVpcPeeringConnection",
                "ec2:DeleteFlowLogs",
                "ec2:DeleteInternetGateway",
                "ec2:DeleteKeyPair",
                "ec2:DeleteLaunchTemplate",
                "ec2:DeleteNatGateway",
                "ec2:DeleteRoute",
                "ec2:DeleteRouteTable",
                "ec2:DeleteSecurityGroup",
                "ec2:DeleteSnapshot",
                "ec2:DeleteSubnet",
                # Removing a tag from an aws:ec2/flowLog calls DeleteTags.
                "ec2:DeleteTags",
                "ec2:DeleteVolume",
                "ec2:DeleteVpc",
                "ec2:DeleteVpcEndpoints",
                "ec2:DeregisterImage",
                "ec2:DescribeAccountAttributes",
                "ec2:DescribeImageAttribute",
                "ec2:DescribeAddresses",
                "ec2:DescribeAddressesAttribute",
                "ec2:DescribeAvailabilityZones",
                "ec2:DescribeEgressOnlyInternetGateways",
                "ec2:DescribeFlowLogs",
                "ec2:DescribeImages",
                "ec2:DescribeInstanceStatus",
                "ec2:DescribeInstanceCreditSpecifications",
                "ec2:DescribeInstanceTypes",
                "ec2:DescribeInstances",
                "ec2:DescribeInternetGateways",
                "ec2:DescribeLaunchTemplateVersions",
                "ec2:DescribeLaunchTemplates",
                "ec2:DescribeNatGateways",
                "ec2:DescribeNetworkAcls",
                "ec2:DescribeNetworkInterfaces",
                "ec2:DescribePrefixLists",
                "ec2:DescribeRegions",
                "ec2:DescribeRouteTables",
                "ec2:DescribeSecurityGroupRules",
                "ec2:DescribeSecurityGroups",
                "ec2:DescribeSnapshots",
                "ec2:DescribeSubnets",
                "ec2:DescribeTags",
                "ec2:DescribeVolumes",
                "ec2:DescribeVolumesModifications",
                "ec2:DescribeVpcAttribute",
                "ec2:DescribeVpcClassicLink",
                "ec2:DescribeVpcClassicLinkDnsSupport",
                "ec2:DescribeVpcEndpoints",
                "ec2:DescribeVpcPeeringConnections",
                "ec2:DescribeVpcs",
                "ec2:DetachInternetGateway",
                "ec2:DetachVolume",
                "ec2:DetachNetworkInterface",
                "ec2:DisassociateAddress",
                "ec2:DisassociateRouteTable",
                "ec2:GetInstanceUefiData",
                "ec2:GetPasswordData",
                "ec2:GetSecurityGroupsForVpc",
                "ec2:ModifyImageAttribute",
                "ec2:ModifyInstanceAttribute",
                "ec2:ModifyNetworkInterfaceAttribute",
                "ec2:ModifySnapshotAttribute",
                "ec2:ModifySubnetAttribute",
                "ec2:ModifyVolume",
                "ec2:ModifyVpcEndpoint",
                "ec2:RegisterImage",
                "ec2:ReleaseAddress",
                "ec2:ReplaceRoute",
                "ec2:ReplaceRouteTableAssociation",
                "ec2:RevokeSecurityGroupEgress",
                "ec2:RevokeSecurityGroupIngress",
                "ec2:RunInstances",
                "ec2:StartInstances",
                "ec2:StopInstances",
                "ec2:TerminateInstances",
                "ec2:UpdateSecurityGroupRuleDescriptionsEgress",
                "ec2:UpdateSecurityGroupRuleDescriptionsIngress",
                "ecr:BatchCheckLayerAvailability",
                "ecr:BatchGetImage",
                "ecr:CompleteLayerUpload",
                "ecr:CreateRepository",
                "ecr:DescribePullThroughCacheRules",
                "ecr:DescribeRepositories",
                "ecr:DescribeRepositoryCreationTemplates",
                "ecr:GetAuthorizationToken",
                "ecr:GetDownloadUrlForLayer",
                "ecr:GetLifecyclePolicy",
                "ecr:GetRegistryPolicy",
                "ecr:GetRepositoryPolicy",
                "ecr:InitiateLayerUpload",
                "ecr:ListImages",
                "ecr:ListTagsForResource",
                "ecr:PutImage",
                "ecr:PutImageScanningConfiguration",
                "ecr:PutLifecyclePolicy",
                "ecr:SetRepositoryPolicy",
                "ecr:TagResource",
                "ecr:UpdateRepositoryCreationTemplate",
                "ecr:UploadLayerPart",
                "eks:DescribeAccessEntry",
                "eks:DescribeAddonVersions",
                "eks:DescribeClusterVersions",
                "elasticache:CreateCacheParameterGroup",
                "elasticache:CreateReplicationGroup",
                "elasticache:DeleteCacheParameterGroup",
                "elasticache:DeleteReplicationGroup",
                "elasticache:DeleteServerlessCache",
                "elasticache:DeleteUser",
                "elasticache:DeleteUserGroup",
                "elasticache:DescribeCacheClusters",
                "elasticache:DescribeCacheEngineVersions",
                "elasticache:DescribeCacheParameterGroups",
                "elasticache:DescribeCacheParameters",
                "elasticache:DescribeCacheSubnetGroups",
                "elasticache:DescribeReplicationGroups",
                "elasticache:DescribeServerlessCaches",
                "elasticache:DescribeUserGroups",
                "elasticache:DescribeUsers",
                "elasticache:ListTagsForResource",
                "elasticache:ModifyCacheParameterGroup",
                "elasticache:ModifyCacheSubnetGroup",
                "elasticache:ModifyReplicationGroup",
                "elasticloadbalancing:CreateListener",
                "elasticloadbalancing:CreateLoadBalancer",
                "elasticloadbalancing:CreateTargetGroup",
                "elasticloadbalancing:DeleteListener",
                "elasticloadbalancing:DeleteLoadBalancer",
                "elasticloadbalancing:DeleteRule",
                "elasticloadbalancing:DeleteTargetGroup",
                "elasticloadbalancing:DescribeCapacityReservation",
                "elasticloadbalancing:DescribeListenerAttributes",
                "elasticloadbalancing:DescribeListeners",
                "elasticloadbalancing:DescribeLoadBalancerAttributes",
                "elasticloadbalancing:DescribeLoadBalancers",
                "elasticloadbalancing:DescribeRules",
                "elasticloadbalancing:DescribeTags",
                "elasticloadbalancing:DescribeTargetGroupAttributes",
                "elasticloadbalancing:DescribeTargetGroups",
                "elasticloadbalancing:DescribeTargetHealth",
                "elasticloadbalancing:ModifyListener",
                "elasticloadbalancing:ModifyLoadBalancerAttributes",
                "elasticloadbalancing:ModifyRule",
                "elasticloadbalancing:ModifyTargetGroup",
                "elasticloadbalancing:SetIpAddressType",
                "elasticloadbalancing:SetSecurityGroups",
                "elasticloadbalancing:SetSubnets",
                "es:CreateDomain",
                "es:DeleteDomain",
                "es:DescribeDomain",
                "es:DescribeDomainConfig",
                "es:DescribeElasticsearchDomain",
                "es:DescribeElasticsearchDomainConfig",
                "es:GetCompatibleElasticsearchVersions",
                "es:GetCompatibleVersions",
                "es:GetUpgradeStatus",
                "es:ListTags",
                "es:UpdateDomainConfig",
                "es:UpdateElasticsearchDomainConfig",
                "es:UpgradeDomain",
                "es:UpgradeElasticsearchDomain",
                "events:DeleteRule",
                "events:DescribeRule",
                "events:ListRules",
                "events:ListTagsForResource",
                "events:ListTargetsByRule",
                "events:PutRule",
                "events:PutTargets",
                "events:RemoveTargets",
                # PutRule with tags also authorizes TagResource on the new
                # rule, so creating any tagged rule fails without it.
                "events:TagResource",
                "events:UntagResource",
                "glue:CreateDatabase",
                "glue:DeleteDatabase",
                "glue:GetDatabase",
                # The AWS provider reads tags on every Glue database refresh,
                # even though CatalogDatabase sets none -- without this, refresh
                # fails closed and the data-warehouse stacks can't deploy.
                "glue:GetTags",
                "glue:UpdateDatabase",
                "iam:GetGroup",
                "iam:GetInstanceProfile",
                "iam:GetPolicy",
                "iam:GetPolicyVersion",
                "iam:GetRole",
                "iam:GetRolePolicy",
                "iam:GetUser",
                "iam:ListAccessKeys",
                "iam:ListAttachedRolePolicies",
                # Refresh reads every aws:iam/user:User's attached managed
                # policies the same way it reads a role's -- confirmed by a
                # live AccessDenied on institutional-research-edx-data-exports-access's
                # edx-data-extracts-read-only attachment. Only the role variant
                # was granted above.
                "iam:ListAttachedUserPolicies",
                "iam:ListEntitiesForPolicy",
                "iam:ListGroupsForUser",
                # The provider lists a role's instance profiles before every
                # DeleteRole and fails on AccessDenied, so without this the
                # worker can't delete or replace any role it manages.
                "iam:ListInstanceProfilesForRole",
                "iam:ListPolicyTags",
                "iam:ListPolicyVersions",
                "iam:ListRolePolicies",
                "iam:ListRoles",
                "kms:CreateAlias",
                "kms:CreateGrant",
                "kms:CreateKey",
                "kms:Decrypt",
                "kms:DescribeKey",
                "kms:GenerateDataKey",
                "kms:GetKeyPolicy",
                "kms:GetKeyRotationStatus",
                "kms:GetPublicKey",
                "kms:ListAliases",
                "kms:ListResourceTags",
                "kms:Sign",
                "lambda:ListFunctions",
                # aws:cloudwatch/logGroup lifecycle -- the EKS project owns the
                # control-plane log group so its retention actually applies.
                "logs:CreateLogGroup",
                # Flow logs and Resolver query logs delivered to S3 are vended
                # log deliveries, which the caller creates and deletes.
                "logs:CreateLogDelivery",
                "logs:CreateScheduledQuery",
                "logs:DeleteLogDelivery",
                "logs:DeleteLogGroup",
                "logs:DeleteRetentionPolicy",
                "logs:DeleteScheduledQuery",
                "logs:DescribeLogGroups",
                "logs:GetLogDelivery",
                "logs:GetScheduledQuery",
                "logs:ListLogDeliveries",
                "logs:ListTagsForResource",
                "logs:PutRetentionPolicy",
                "logs:TagResource",
                "logs:UntagResource",
                "mediaconvert:CreateQueue",
                "mediaconvert:DeleteQueue",
                "mediaconvert:DescribeEndpoints",
                "mediaconvert:GetQueue",
                "mediaconvert:ListTagsForResource",
                # CreateQueue with tags needs TagResource (edxapp dubbing queue).
                "mediaconvert:TagResource",
                "mediaconvert:UntagResource",
                "mediaconvert:UpdateQueue",
                "rds:AddTagsToResource",
                "rds:CreateBlueGreenDeployment",
                # The four actions below complete the blue/green deployment
                # lifecycle documented at
                # https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/blue-green-deployments-authorizing-access.html
                # -- Terraform's (and so Pulumi's) aws_db_instance blue_green_update
                # runs create, switchover, and old-instance deletion in a single
                # apply, so all of them are needed together or the same update
                # just fails one step later each retry.
                # A new aws:rds/instance with no snapshot or replica source.
                # Never observed in use because no stack had created an
                # instance through this role; gravitino QA is the first.
                "rds:CreateDBInstance",
                "rds:CreateDBInstanceReadReplica",
                "rds:CreateDBParameterGroup",
                "rds:CreateDBSnapshot",
                "rds:CreateTenantDatabase",
                "rds:DeleteBlueGreenDeployment",
                "rds:DeleteDBCluster",
                "rds:DeleteDBClusterEndpoint",
                "rds:DeleteDBInstance",
                "rds:DeleteDBParameterGroup",
                "rds:DeleteTenantDatabase",
                # Not in AWS's documented lifecycle list, but the provider polls
                # it to wait for the green environment and for deletion. Without
                # it the apply dies after CreateBlueGreenDeployment succeeds and
                # leaves the deployment behind (keycloak-production build #33).
                "rds:DescribeBlueGreenDeployments",
                "rds:DescribeDBEngineVersions",
                "rds:DescribeDBInstances",
                "rds:DescribeDBParameterGroups",
                "rds:DescribeDBParameters",
                "rds:DescribeDBSubnetGroups",
                "rds:ListTagsForResource",
                "rds:ModifyDBCluster",
                "rds:ModifyDBInstance",
                # aws:rds/parameterGroup applies its parameters with Modify after
                # Create, so a stack that creates a new parameter group fails
                # without it (gravitino QA, deploy #1).
                "rds:ModifyDBParameterGroup",
                "rds:ModifyDBSubnetGroup",
                "rds:PromoteReadReplica",
                "rds:PromoteReadReplicaDBCluster",
                "rds:ResetDBParameterGroup",
                "rds:SwitchoverBlueGreenDeployment",
                "route53:CreateHostedZone",
                "route53:CreateKeySigningKey",
                "route53:EnableHostedZoneDNSSEC",
                "route53:GetDNSSEC",
                "route53:GetHostedZone",
                "route53:ListHostedZonesByName",
                "route53:ListResourceRecordSets",
                "route53:ListTagsForResource",
                # Resolver query logging for the VPCs in infrastructure/aws/network.
                "route53resolver:AssociateResolverQueryLogConfig",
                "route53resolver:CreateResolverQueryLogConfig",
                "route53resolver:DeleteResolverQueryLogConfig",
                "route53resolver:DisassociateResolverQueryLogConfig",
                "route53resolver:GetResolverQueryLogConfig",
                "route53resolver:GetResolverQueryLogConfigAssociation",
                "route53resolver:ListResolverQueryLogConfigs",
                "route53resolver:ListTagsForResource",
                "route53resolver:TagResource",
                "route53resolver:UntagResource",
                "s3:CreateBucket",
                "s3:DeleteBucket",
                "s3:DeleteBucketPolicy",
                "s3:DeleteBucketWebsite",
                "s3:GetAccelerateConfiguration",
                "s3:GetBucketAcl",
                "s3:GetBucketCORS",
                "s3:GetBucketLocation",
                "s3:GetBucketLogging",
                "s3:GetBucketObjectLockConfiguration",
                "s3:GetBucketOwnershipControls",
                "s3:GetBucketPolicy",
                "s3:GetBucketPublicAccessBlock",
                "s3:GetBucketRequestPayment",
                "s3:GetBucketTagging",
                "s3:GetBucketVersioning",
                "s3:GetBucketWebsite",
                "s3:GetEncryptionConfiguration",
                "s3:GetIntelligentTieringConfiguration",
                "s3:GetLifecycleConfiguration",
                "s3:GetReplicationConfiguration",
                "s3:ListAllMyBuckets",
                # The provider reads every aws:s3:Bucket via HeadBucket, which
                # authorizes as s3:ListBucket. A 403 there has an empty response
                # body, so it is indistinguishable from a 404: the provider
                # treats the bucket as gone and refresh silently DELETES it from
                # state, with no AccessDenied anywhere in the log. The next run
                # then tries to recreate a bucket that still exists. Only
                # mitol-pulumi-state and a couple of operations buckets are
                # covered by ListBucket* elsewhere, so it must be granted here.
                "s3:ListBucket",
                "s3:PutBucketCORS",
                "s3:PutBucketLogging",
                "s3:PutBucketOwnershipControls",
                "s3:PutBucketPolicy",
                "s3:PutBucketPublicAccessBlock",
                "s3:PutBucketTagging",
                "s3:PutBucketVersioning",
                "s3:PutBucketWebsite",
                "s3:PutEncryptionConfiguration",
                "s3:PutIntelligentTieringConfiguration",
                "s3:PutLifecycleConfiguration",
                "secretsmanager:CreateSecret",
                "secretsmanager:DeleteSecret",
                "secretsmanager:DescribeSecret",
                "secretsmanager:GetResourcePolicy",
                "secretsmanager:GetSecretValue",
                "secretsmanager:PutSecretValue",
                "secretsmanager:RotateSecret",
                "secretsmanager:TagResource",
                # Deleting a replaced aws:secretsmanager:SecretVersion first
                # removes its staging label (e.g. AWSPREVIOUS) with this call.
                "secretsmanager:UpdateSecretVersionStage",
                "ses:CreateConfigurationSet",
                "ses:CreateConfigurationSetEventDestination",
                "ses:DeleteConfigurationSetEventDestination",
                "ses:DeleteIdentity",
                "ses:DescribeConfigurationSet",
                "ses:GetIdentityDkimAttributes",
                "ses:GetIdentityMailFromDomainAttributes",
                "ses:GetIdentityVerificationAttributes",
                "ses:SetIdentityMailFromDomain",
                "ses:UpdateConfigurationSetReputationMetricsEnabled",
                "ses:VerifyDomainDkim",
                "ses:VerifyDomainIdentity",
                "ses:VerifyEmailIdentity",
                "sns:CreateTopic",
                "sns:DeleteTopic",
                "sns:GetSubscriptionAttributes",
                "sns:GetTopicAttributes",
                "sns:ListTagsForResource",
                "sns:SetSubscriptionAttributes",
                "sns:SetTopicAttributes",
                "sns:Subscribe",
                "sns:TagResource",
                "sns:Unsubscribe",
                "sqs:CreateQueue",
                "sqs:DeleteQueue",
                "sqs:GetQueueAttributes",
                "sqs:ListQueueTags",
                "sqs:SetQueueAttributes",
                "sqs:TagQueue",
                "ssm:GetParameter",
                "ssm:GetParameters",
                "sts:AssumeRole",
                "sts:GetCallerIdentity",
                "transfer:DescribeServer",
                "transfer:DescribeUser",
                "transfer:UpdateServer",
                "transfer:UpdateUser",
            ],
            "Resource": "*",
        },
        {
            # The S3 data-events trail in infrastructure/monitoring, and only
            # that trail, so no other stack can change what the account's other
            # trails record. No StopLogging or DeleteTrail: a stack that could
            # stop the trail could also hide what it did.
            "Effect": "Allow",
            "Action": [
                "cloudtrail:AddTags",
                "cloudtrail:CreateTrail",
                "cloudtrail:PutEventSelectors",
                "cloudtrail:RemoveTags",
                "cloudtrail:StartLogging",
                "cloudtrail:UpdateTrail",
            ],
            "Resource": f"arn:aws:cloudtrail:*:*:trail/{TRAIL_NAME}",
        },
        {
            # Object Lock can't be turned off once on, so only the trail's
            # archive bucket gets it.
            "Effect": "Allow",
            "Action": "s3:PutBucketObjectLockConfiguration",
            "Resource": f"arn:aws:s3:::{ARCHIVE_BUCKET_NAME}",
        },
        {
            "Effect": "Allow",
            "Action": [
                "iam:AddRoleToInstanceProfile",
                "iam:AddUserToGroup",
                "iam:AttachRolePolicy",
                "iam:AttachUserPolicy",
                "iam:CreateAccessKey",
                "iam:CreateGroup",
                "iam:CreateInstanceProfile",
                "iam:CreatePolicy",
                "iam:CreatePolicyVersion",
                "iam:CreateRole",
                "iam:CreateUser",
                "iam:DeleteAccessKey",
                "iam:DeleteGroup",
                "iam:DeletePolicy",
                "iam:DeletePolicyVersion",
                "iam:DeleteRole",
                "iam:DeleteUser",
                "iam:DetachRolePolicy",
                "iam:DetachUserPolicy",
                "iam:RemoveUserFromGroup",
                "iam:TagPolicy",
                "iam:TagRole",
                "iam:UntagPolicy",
                "iam:UntagRole",
                "iam:UpdateAssumeRolePolicy",
                "iam:UpdateRoleDescription",
            ],
            "Resource": [
                "arn:aws:iam::*:role/ol-applications/*",
                "arn:aws:iam::*:role/ol-data/*",
                "arn:aws:iam::*:role/ol-infrastructure/*",
                "arn:aws:iam::*:policy/ol-applications/*",
                "arn:aws:iam::*:policy/ol-data/*",
                "arn:aws:iam::*:policy/ol-infrastructure/*",
                # substructure/open_metadata/__main__.py provisions its
                # ingestion policy under this path rather than
                # ol-infrastructure/*.
                "arn:aws:iam::*:policy/ol-substructure/*",
                "arn:aws:iam::*:instance-profile/ol-applications/*",
                "arn:aws:iam::*:instance-profile/ol-infrastructure/*",
                "arn:aws:iam::*:user/ol-applications/*",
                "arn:aws:iam::*:user/ol-infrastructure/*",
                "arn:aws:iam::*:group/ol-applications/*",
                "arn:aws:iam::*:group/ol-infrastructure/*",
                # infrastructure/aws/iam/__main__.py provisions these specific
                # users and groups at the default "/" path rather than under
                # /ol-applications/* or /ol-infrastructure/*. Enumerated
                # explicitly rather than widening the path patterns above.
                *[
                    f"arn:aws:iam::*:user/{username}"
                    for username in EKS_DEVELOPER_USERNAMES
                ],
                *[
                    f"arn:aws:iam::*:group/{group_name}"
                    for group_name in _DEFAULT_PATH_MANAGED_GROUP_NAMES
                ],
                # mit_learn/__main__.py's now-deleted gh_workflow_user (commit
                # 512678eec removed it from code) was provisioned at the
                # default "/" path. Enumerated here, same as above, so the
                # worker can finish deleting it out of Pulumi state.
                *[
                    f"arn:aws:iam::*:user/mitopen-gh-workflow-{env}"
                    for env in ("ci", "qa", "production")
                ],
                # applications/dagster/__main__.py imports
                # edx-data-extracts-read-only, a policy hand-created in the
                # console in 2022 at the default "/" path -- confirmed by a
                # live AccessDenied on the dagster production stack's
                # CreatePolicyVersion when its content drifts from the
                # imported document.
                "arn:aws:iam::*:policy/edx-data-extracts-read-only",
                # substructure/aws/eks/karpenter.py creates one controller
                # policy per cluster at the default "/" path -- confirmed by a
                # live AccessDenied on CreatePolicyVersion after #6459 changed
                # its content. Moving it under a scoped path would force a
                # replacement, which needs DeletePolicy on "/" anyway.
                "arn:aws:iam::*:policy/KarpenterControllerPolicy-*",
            ],
        },
        {
            # infrastructure/aws/iam/__main__.py gives the console user groups
            # their permissions with managed policy attachments. Each grant
            # names the one group and the policies the stack attaches to it,
            # since a wrong attachment to either group reaches every member.
            "Effect": "Allow",
            "Action": ["iam:AttachGroupPolicy", "iam:DetachGroupPolicy"],
            "Resource": "arn:aws:iam::*:group/Admins",
            "Condition": {
                "ArnEquals": {"iam:PolicyARN": ADMINISTRATOR_ACCESS_POLICY_ARN}
            },
        },
        {
            "Effect": "Allow",
            "Action": ["iam:AttachGroupPolicy", "iam:DetachGroupPolicy"],
            "Resource": f"arn:aws:iam::*:group{CONSOLE_GROUP_PATH}ReadOnly",
            "Condition": {
                "ArnLike": {
                    "iam:PolicyARN": [
                        READ_ONLY_ACCESS_POLICY_ARN,
                        f"arn:aws:iam::*:policy{CONSOLE_GROUP_PATH}"
                        f"{CONSOLE_REQUIRE_MFA_POLICY_NAME}",
                    ]
                }
            },
        },
        {
            # Refresh reads every group policy attachment in the stack.
            "Effect": "Allow",
            "Action": ["iam:ListAttachedGroupPolicies"],
            "Resource": [
                "arn:aws:iam::*:group/Admins",
                f"arn:aws:iam::*:group{CONSOLE_GROUP_PATH}*",
            ],
        },
        {
            # components/aws/database.py creates a
            # "{instance_name}-rds-enhanced-monitoring-" role (name_prefix
            # truncated to IAM_ROLE_NAME_PREFIX_MAX_LENGTH=32) for any DB with
            # enhanced_monitoring_interval set, and blue/green updates pass it
            # to RDS -- confirmed by a live AccessDenied on
            # keycloak-production's CreateBlueGreenDeployment. No name-suffix
            # marker survives truncation reliably: instance names >=30 chars
            # (edxapp-db-mitxonline-production, xpro-db-applications-production,
            # ocw-studio-db-applications-production) truncate before any "-rds"
            # text is left at all, so a resource-name wildcard can't scope this
            # safely. The real boundary is the service it can be passed to.
            #
            # monitoring.rds.amazonaws.com alone was not enough: with it live,
            # CreateBlueGreenDeployment kept failing with "no identity-based
            # policy allows the iam:PassRole action", while
            # simulate-principal-policy allows that exact role with
            # PassedToService=monitoring.rds.amazonaws.com and denies it with
            # rds.amazonaws.com. The condition is the only thing that can fail,
            # so blue/green must report a different service; rds.amazonaws.com
            # is the likely one (inferred, not documented by AWS).
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": "*",
            "Condition": {
                "StringEquals": {
                    "iam:PassedToService": [
                        "monitoring.rds.amazonaws.com",
                        "rds.amazonaws.com",
                    ]
                }
            },
        },
        {
            # Updating an ASG's mixed instances policy makes AutoScaling
            # re-validate that the caller may *use* the launch template, and
            # that check includes passing the template's instance profile role
            # to EC2. Without this the update fails as "AccessDenied: You are
            # not authorized to use launch template: lt-..." -- naming the
            # template rather than the missing PassRole, which makes it look
            # like an EC2 or instance-type problem. Confirmed with
            # simulate-principal-policy: iam:PassRole is implicitDeny for
            # PassedToService=ec2.amazonaws.com and allowed for
            # rds.amazonaws.com.
            #
            # Unlike the RDS grant above, this one is scoped by resource and
            # not only by service: every pulumi-managed launch template's
            # instance profile role lives under one of these four paths.
            # /ol-applications/*, /ol-data/* and /ol-infrastructure/* match the
            # role ARNs the iam:CreateRole statement already allows;
            # /ol-operations/* is additionally required here and is NOT in that
            # statement, because the consul and keycloak instance roles
            # (/ol-operations/consul/role/, /ol-operations/keycloak/role/) are
            # created by another stack but still have to be passed to EC2 by
            # this one when their ASGs change.
            #
            # The instance profile roles at the default "/" path are all
            # pre-Pulumi legacy (cassandra, reddit, zookeeper, edx-*,
            # salt-master) and include AdminEC2Role -- with Resource "*" this
            # role could attach that to an instance it launches, so the paths
            # are the boundary that keeps PassRole from becoming an escalation
            # path.
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": [
                "arn:aws:iam::*:role/ol-applications/*",
                "arn:aws:iam::*:role/ol-data/*",
                "arn:aws:iam::*:role/ol-infrastructure/*",
                "arn:aws:iam::*:role/ol-operations/*",
            ],
            "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
        },
        {
            # infrastructure/monitoring forwards events from every other
            # region to us-east-1 with EventTargets that carry a role, and
            # PutTargets with a RoleArn needs PassRole on it. Scoped to that
            # stack's role path so it can't hand any other role to EventBridge.
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": "arn:aws:iam::*:role/ol-infrastructure/monitoring/*",
            "Condition": {
                "StringEquals": {"iam:PassedToService": "events.amazonaws.com"}
            },
        },
        {
            # Resolver delivers query logs through its service-linked role,
            # which AssociateResolverQueryLogConfig creates on first use. The
            # account had none on 2026-12-21. Scoped to that one service.
            "Effect": "Allow",
            "Action": ["iam:CreateServiceLinkedRole"],
            "Resource": (
                "arn:aws:iam::*:role/aws-service-role/route53resolver.amazonaws.com/*"
            ),
            "Condition": {
                "StringEquals": {"iam:AWSServiceName": "route53resolver.amazonaws.com"}
            },
        },
        {
            # infrastructure/aws/iam/__main__.py manages the account's GitHub
            # Actions OIDC provider, and the pipeline refreshes that stack on
            # every run, so it needs reads as well as the lifecycle. Scoped to
            # that one provider so the worker can't add another identity
            # provider to the account.
            "Effect": "Allow",
            "Action": [
                "iam:AddClientIDToOpenIDConnectProvider",
                "iam:CreateOpenIDConnectProvider",
                "iam:DeleteOpenIDConnectProvider",
                "iam:GetOpenIDConnectProvider",
                "iam:ListOpenIDConnectProviderTags",
                "iam:RemoveClientIDFromOpenIDConnectProvider",
                "iam:TagOpenIDConnectProvider",
                "iam:UntagOpenIDConnectProvider",
                "iam:UpdateOpenIDConnectProviderThumbprint",
            ],
            "Resource": (
                "arn:aws:iam::*:oidc-provider/token.actions.githubusercontent.com"
            ),
        },
        {
            # The hindsight stack copies a foundation model into a tagged
            # application inference profile so Cost Explorer can attribute its
            # embedding spend. Creating the profile is authorized against the
            # source (a foundation model or a system inference profile) as well
            # as the new profile. No invoke actions: the worker only manages
            # the profile, the app's IRSA role calls it.
            "Effect": "Allow",
            "Action": [
                "bedrock:CreateInferenceProfile",
                "bedrock:GetFoundationModel",
                "bedrock:GetInferenceProfile",
            ],
            "Resource": [
                "arn:aws:bedrock:*::foundation-model/*",
                "arn:aws:bedrock:*:*:inference-profile/*",
                "arn:aws:bedrock:*:*:application-inference-profile/*",
            ],
        },
        {
            "Effect": "Allow",
            "Action": [
                "bedrock:DeleteInferenceProfile",
                "bedrock:TagResource",
                "bedrock:UntagResource",
            ],
            "Resource": "arn:aws:bedrock:*:*:application-inference-profile/*",
        },
        {
            # Read-only, and it accepts some 30 Bedrock resource types, so
            # Parliament's RESOURCE_MISMATCH would flag any narrower list.
            "Effect": "Allow",
            "Action": ["bedrock:ListTagsForResource"],
            "Resource": "*",
        },
    ],
}
