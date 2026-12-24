from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION

# AWS Permissions Document
# This is the base policy that all concourse instances should have. Always include
# this, or isolated_base for a pool with a vault_policy_file.

BASE_STATEMENTS = [
    {
        "Effect": "Allow",
        "Action": [
            "ec2:DescribeInstances",
            "ec2:DescribeInstanceStatus",
            "cloudwatch:PutMetricData",
        ],
        "Resource": "*",
    },
    {
        "Effect": "Allow",
        "Action": [
            "autoscaling:DescribeAutoScalingInstances",
            "autoscaling:DescribeLifecycleHooks",
        ],
        "Resource": "*",
    },
]

# What concourse-worker-lifecycle-hook and concourse-worker-preflight call on
# the worker's own ASG. This grants them on every worker pool's ASG.
WORKER_LIFECYCLE_ACTIONS = [
    "autoscaling:CompleteLifecycleAction",
    "autoscaling:SetInstanceHealth",
]

policy_definition = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        *BASE_STATEMENTS,
        {
            "Effect": "Allow",
            "Action": WORKER_LIFECYCLE_ACTIONS,
            "Resource": "arn:aws:autoscaling:*:*:autoScalingGroup:*:autoScalingGroupName/concourse-worker-*",  # noqa: E501
        },
    ],
}
