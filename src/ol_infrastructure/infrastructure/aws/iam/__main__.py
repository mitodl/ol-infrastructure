import json

import pulumi_github as github
from pulumi import InvokeOptions, ResourceOptions, export
from pulumi_aws import get_caller_identity, iam

from bridge.settings.apps import release_workflow_repos
from bridge.settings.security_fix_owners import SECURITY_PILOT_REPOS
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.iam_helper import (
    ADMIN_USERNAMES,
    ADMINISTRATOR_ACCESS_POLICY_ARN,
    BEDROCK_PARLIAMENT_CONFIG,
    CONSOLE_GROUP_PATH,
    CONSOLE_REQUIRE_MFA_POLICY_NAME,
    CONSOLE_USERNAMES,
    EKS_ADMIN_USERNAMES,
    EKS_DEVELOPER_USERNAMES,
    IAM_POLICY_VERSION,
    READ_ONLY_ACCESS_POLICY_ARN,
    bedrock_invoke_statements,
    lint_iam_policy,
)
from ol_infrastructure.lib.github_helper import get_github_provider
from ol_infrastructure.lib.ol_types import AWSBase, BusinessUnit, Environment
from ol_infrastructure.lib.pulumi_helper import make_stack_reference

administrator_iam_group = iam.Group(
    "administrators-iam-group",
    name="Admins",
)
administrator_iam_group_membership = iam.GroupMembership(
    "administrators-iam-group-membership",
    group=administrator_iam_group.name,
    users=ADMIN_USERNAMES,
)
# Replaces the group's two inline policies, which were created by hand in 2013
# and never managed here. Delete those once this attachment is applied. Once
# they're gone, this is the only thing giving Admins admin access, so a revert
# that deleted it would lock every admin out in the same update.
iam.GroupPolicyAttachment(
    "administrators-iam-group-administrator-access",
    group=administrator_iam_group.name,
    policy_arn=ADMINISTRATOR_ACCESS_POLICY_ARN,
    opts=ResourceOptions(protect=True),
)
administrator_export_dict = {
    "arn": administrator_iam_group.arn,
    "name": administrator_iam_group.name,
}
export("administrators", administrator_export_dict)


eks_administrator_iam_group = iam.Group(
    "eks-administrators-iam-group",
    name="EKSAdmins",
)
eks_administrator_iam_group_membership = iam.GroupMembership(
    "eks-administrators-iam-group-membership",
    group=eks_administrator_iam_group.name,
    users=EKS_ADMIN_USERNAMES,
)
eks_administrator_export_dict = {
    "arn": eks_administrator_iam_group.arn,
    "name": eks_administrator_iam_group.name,
}
export("eks_administrators", eks_administrator_export_dict)

# This developer group and these accounts don't actually serve a purpose
# at this time but they might be useful some day
eks_developers_iam_group = iam.Group(
    "eks-developers-iam-group",
    name="EKSDevelopers",
)
eks_developers_iam_group_membership = iam.GroupMembership(
    "eks-developers-iam-group-membership",
    group=eks_developers_iam_group.name,
    users=EKS_DEVELOPER_USERNAMES,
)
eks_developers_export_dict = {
    "arn": eks_developers_iam_group.arn,
    "name": eks_developers_iam_group.name,
}
export("eks_developers", eks_developers_export_dict)

# Baseline for every console user. Anything beyond read access comes from
# another group.
read_only_iam_group = iam.Group(
    "read-only-iam-group",
    name="ReadOnly",
    path=CONSOLE_GROUP_PATH,
)
iam.GroupPolicyAttachment(
    "read-only-iam-group-read-only-access",
    group=read_only_iam_group.name,
    policy_arn=READ_ONLY_ACCESS_POLICY_ARN,
)
export(
    "read_only",
    {"arn": read_only_iam_group.arn, "name": read_only_iam_group.name},
)

# In the case of developers, we're actually going to create and manage them with pulumi
# so we can ensure they have the tags they need for EKS access
for developer in EKS_DEVELOPER_USERNAMES:
    iam.User(
        f"eks-developers-{developer}-iam-user",
        name=developer,
        opts=ResourceOptions(
            import_=developer,  # Pull in any manually created users (Provided they have no tags yet)  # noqa: E501
        ),
        tags={"team": "eks-developers"},
    )


account_id = get_caller_identity().account_id
concourse_production_stack = make_stack_reference(projects.CONCOURSE, "Production")

# The people or nodes assuming this role already have admin powers
eks_cluster_creator_role = iam.Role(
    "eks-cluster-creator-role",
    assume_role_policy=concourse_production_stack.require_output(
        "infra-instance-role-arn"
    ).apply(
        lambda concourse_arn: json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRole",
                        "Principal": {
                            "Service": "ec2.amazonaws.com",
                            "AWS": [
                                f"arn:aws:iam::{account_id}:user/{username}"
                                for username in EKS_ADMIN_USERNAMES
                            ]
                            + [concourse_arn],
                        },
                    }
                ],
            }
        )
    ),
    path="/ol-infrastructure/eks/shared/",
    managed_policy_arns=["arn:aws:iam::aws:policy/AdministratorAccess"],
)

export("eks_cluster_creator_role_arn", eks_cluster_creator_role.arn)

# Console users can't do anything but set up an MFA device and change their
# password until they sign in with MFA. The deny uses Bool rather than the
# BoolIfExists AWS recommends: aws:MultiFactorAuthPresent is absent from
# requests signed with long-term access keys, and BoolIfExists would deny all of
# those, breaking CLI and Pulumi use by console users who also hold keys.
# Temporary credentials from sts:GetSessionToken without an MFA code are denied
# the same way a console session without MFA is.
# aws:ViaAWSService excludes requests a service makes on the user's behalf
# (e.g. Athena reading S3), which AWS documents as carrying a false MFA flag
# even when the original call used an access key. AWS documents that key as
# always present; BoolIfExists keeps the deny in force if a request lacks it.
WITHOUT_MFA_CONDITION = {
    "Bool": {"aws:MultiFactorAuthPresent": "false"},
    "BoolIfExists": {"aws:ViaAWSService": "false"},
}
CONSOLE_MFA_SELF_SERVICE_ACTIONS = [
    "iam:ChangePassword",
    "iam:CreateVirtualMFADevice",
    "iam:EnableMFADevice",
    "iam:GetAccountPasswordPolicy",
    "iam:GetMFADevice",
    "iam:GetUser",
    "iam:ListMFADevices",
    "iam:ListVirtualMFADevices",
    "iam:ResyncMFADevice",
]
require_mfa_policy_document = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Sid": "CreateVirtualMFADevice",
            "Effect": "Allow",
            "Action": ["iam:CreateVirtualMFADevice"],
            "Resource": f"arn:aws:iam::{account_id}:mfa/*",
        },
        {
            "Sid": "EnrollOwnMFADeviceAndChangeOwnPassword",
            "Effect": "Allow",
            "Action": [
                "iam:ChangePassword",
                "iam:EnableMFADevice",
                "iam:GetMFADevice",
                "iam:GetUser",
                "iam:ListMFADevices",
                "iam:ResyncMFADevice",
            ],
            "Resource": f"arn:aws:iam::{account_id}:user/${{aws:username}}",
        },
        {
            "Sid": "ReadPasswordPolicyAndVirtualMFADevices",
            "Effect": "Allow",
            "Action": ["iam:GetAccountPasswordPolicy", "iam:ListVirtualMFADevices"],
            "Resource": "*",
        },
        {
            "Sid": "DenyConsoleSessionsWithoutMFA",
            "Effect": "Deny",
            "NotAction": [*CONSOLE_MFA_SELF_SERVICE_ACTIONS, "sts:GetSessionToken"],
            "Resource": "*",
            "Condition": WITHOUT_MFA_CONDITION,
        },
        {
            # The deny above exempts these on every user, so without this an
            # admin's session without MFA could set up MFA on someone else, and
            # ReadOnlyAccess's iam:Get*/List* would let any session without MFA
            # read other users and their MFA devices.
            "Sid": "DenyOtherUsersMFAWithoutMFA",
            "Effect": "Deny",
            "Action": [
                "iam:EnableMFADevice",
                "iam:GetMFADevice",
                "iam:GetUser",
                "iam:ListMFADevices",
                "iam:ResyncMFADevice",
            ],
            "NotResource": f"arn:aws:iam::{account_id}:user/${{aws:username}}",
            "Condition": WITHOUT_MFA_CONDITION,
        },
    ],
}
lint_iam_policy(
    require_mfa_policy_document,
    parliament_config={
        # The self-service grants are limited to the caller's own user.
        "PERMISSIONS_MANAGEMENT_ACTIONS": {
            "ignore_locations": [
                {"actions": [action.lower()]}
                for action in CONSOLE_MFA_SELF_SERVICE_ACTIONS
            ]
        },
        # Bool instead of BoolIfExists is deliberate, see above.
        "BAD_PATTERN_FOR_MFA": {},
        # aws:ViaAWSService is missing from Parliament's list of global keys.
        "UNKNOWN_CONDITION_FOR_ACTION": {},
    },
)
require_mfa_policy = iam.Policy(
    "console-require-mfa-policy",
    name=CONSOLE_REQUIRE_MFA_POLICY_NAME,
    path=CONSOLE_GROUP_PATH,
    description="Deny console sessions without MFA everything except MFA setup.",
    policy=json.dumps(require_mfa_policy_document),
)
read_only_require_mfa_attachment = iam.GroupPolicyAttachment(
    "read-only-iam-group-require-mfa",
    group=read_only_iam_group.name,
    policy_arn=require_mfa_policy.arn,
)
# Users join ReadOnly only after the MFA deny is attached, so a partial apply
# can't give password-only sessions the group's ReadOnlyAccess.
read_only_iam_group_membership = iam.GroupMembership(
    "read-only-iam-group-membership",
    group=read_only_iam_group.name,
    users=CONSOLE_USERNAMES,
    opts=ResourceOptions(depends_on=[read_only_require_mfa_attachment]),
)

# GitHub Actions jobs exchange their OIDC token for credentials of a role that
# trusts this provider. AWS validates token.actions.githubusercontent.com
# against its own trusted CAs, so no thumbprint is configured.
GITHUB_ACTIONS_OIDC_ISSUER = "token.actions.githubusercontent.com"
GITHUB_ACTIONS_OIDC_AUDIENCE = "sts.amazonaws.com"
github_actions_oidc_provider = iam.OpenIdConnectProvider(
    "github-actions-oidc-provider",
    url=f"https://{GITHUB_ACTIONS_OIDC_ISSUER}",
    client_id_lists=[GITHUB_ACTIONS_OIDC_AUDIENCE],
    # An account has one provider per issuer, and every GitHub Actions role
    # trusts it, so replacing or deleting it would break all of them at once.
    opts=ResourceOptions(protect=True),
)
export("github_actions_oidc_provider_arn", github_actions_oidc_provider.arn)

# The evaluation gate in mitodl/ol-data-platform calls Bedrock for the model
# under test and the judge.
# https://github.com/mitodl/ol-llm/blob/main/docs/evaluation-gate.md
# It runs ol-llm's reusable workflow, whose token carries the caller's sub:
# pull requests, and pushes and manual runs on main.
evaluation_gate_token_conditions = {
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:aud": GITHUB_ACTIONS_OIDC_AUDIENCE,
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:sub": [
        "repo:mitodl/ol-data-platform:pull_request",
        "repo:mitodl/ol-data-platform:ref:refs/heads/main",
    ],
}
ol_data_platform_evaluation_gate_role = iam.Role(
    "ol-data-platform-evaluation-gate-role",
    name="ol-data-platform-evaluation-gate",
    path="/ol-infrastructure/github-actions/",
    description="Bedrock access for the ol-data-platform evaluation gate workflow.",
    assume_role_policy=github_actions_oidc_provider.arn.apply(
        lambda provider_arn: json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRoleWithWebIdentity",
                        "Principal": {"Federated": provider_arn},
                        "Condition": {"StringEquals": evaluation_gate_token_conditions},
                    }
                ],
            }
        )
    ),
    tags=AWSBase(tags={"OU": BusinessUnit.data, "Environment": Environment.data}).tags,
)
evaluation_gate_bedrock_policy = {
    "Version": IAM_POLICY_VERSION,
    "Statement": bedrock_invoke_statements(
        account_id,
        inference_profiles=[
            "global.anthropic.claude-haiku-4-5-20251001-v1:0",
            "us.anthropic.claude-haiku-5-5",
            "us.anthropic.claude-sonnet-5",
        ],
    ),
}
lint_iam_policy(
    evaluation_gate_bedrock_policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG
)
# A managed policy rather than an inline one: the Concourse worker that deploys
# this stack may create policies and attach them under /ol-infrastructure/, but
# has no iam:PutRolePolicy.
evaluation_gate_bedrock_iam_policy = iam.Policy(
    "ol-data-platform-evaluation-gate-bedrock-policy",
    name="ol-data-platform-evaluation-gate-bedrock",
    path="/ol-infrastructure/github-actions/",
    description="Bedrock invoke for the ol-data-platform evaluation gate workflow.",
    policy=json.dumps(evaluation_gate_bedrock_policy),
    tags=AWSBase(tags={"OU": BusinessUnit.data, "Environment": Environment.data}).tags,
)
iam.RolePolicyAttachment(
    "ol-data-platform-evaluation-gate-bedrock-policy-attachment",
    role=ol_data_platform_evaluation_gate_role.name,
    policy_arn=evaluation_gate_bedrock_iam_policy.arn,
)
export(
    "ol_data_platform_evaluation_gate_role_arn",
    ol_data_platform_evaluation_gate_role.arn,
)

# ocw-hugo-themes uploads a preview of each pull request to previews/pr-<number>/
# in the QA test bucket with `aws s3 sync --delete`. Pull requests from forks get
# no OIDC token, so they get no preview.
OCW_PREVIEWS_BUCKET = "ocw-content-test-qa"
OCW_PREVIEWS_PREFIX = "previews/"
ocw_hugo_themes_pr_previews_token_conditions = {
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:aud": GITHUB_ACTIONS_OIDC_AUDIENCE,
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:sub": "repo:mitodl/ocw-hugo-themes:pull_request",
}
ocw_hugo_themes_pr_previews_tags = AWSBase(
    tags={"OU": BusinessUnit.ocw, "Environment": "applications_qa"}
).tags
ocw_hugo_themes_pr_previews_role = iam.Role(
    "ocw-hugo-themes-pr-previews-role",
    name="ocw-hugo-themes-pr-previews",
    path="/ol-infrastructure/github-actions/",
    description="Uploads ocw-hugo-themes pull request previews to the OCW test bucket.",
    assume_role_policy=github_actions_oidc_provider.arn.apply(
        lambda provider_arn: json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRoleWithWebIdentity",
                        "Principal": {"Federated": provider_arn},
                        "Condition": {
                            "StringEquals": ocw_hugo_themes_pr_previews_token_conditions
                        },
                    }
                ],
            }
        )
    ),
    tags=ocw_hugo_themes_pr_previews_tags,
)
ocw_hugo_themes_pr_previews_s3_policy = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            # sync lists the pull request's folder to find what to upload and
            # what to delete.
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": f"arn:aws:s3:::{OCW_PREVIEWS_BUCKET}",
            "Condition": {"StringLike": {"s3:prefix": f"{OCW_PREVIEWS_PREFIX}*"}},
        },
        {
            # PutObject also covers multipart uploads. The bucket's own lifecycle
            # rule clears the parts of one that fails.
            "Effect": "Allow",
            "Action": ["s3:PutObject", "s3:DeleteObject"],
            "Resource": f"arn:aws:s3:::{OCW_PREVIEWS_BUCKET}/{OCW_PREVIEWS_PREFIX}*",
        },
    ],
}
lint_iam_policy(ocw_hugo_themes_pr_previews_s3_policy)
ocw_hugo_themes_pr_previews_iam_policy = iam.Policy(
    "ocw-hugo-themes-pr-previews-s3-policy",
    name="ocw-hugo-themes-pr-previews-s3",
    path="/ol-infrastructure/github-actions/",
    description="Writes ocw-hugo-themes pull request previews to the OCW test bucket.",
    policy=json.dumps(ocw_hugo_themes_pr_previews_s3_policy),
    tags=ocw_hugo_themes_pr_previews_tags,
)
iam.RolePolicyAttachment(
    "ocw-hugo-themes-pr-previews-s3-policy-attachment",
    role=ocw_hugo_themes_pr_previews_role.name,
    policy_arn=ocw_hugo_themes_pr_previews_iam_policy.arn,
)
# ocw-hugo-themes' PR preview workflow reads the role ARN from this repo variable.
github.ActionsVariable(
    "ocw-hugo-themes-actions-variable-ocw_previews_aws_role_arn",
    repository="ocw-hugo-themes",
    variable_name="OCW_PREVIEWS_AWS_ROLE_ARN",
    value=ocw_hugo_themes_pr_previews_role.arn,
    opts=ResourceOptions(provider=get_github_provider("mitodl")),
)
export(
    "ocw_hugo_themes_pr_previews_role_arn",
    ocw_hugo_themes_pr_previews_role.arn,
)

# The impact report on Renovate security and lock file PRs in the Secure SDLC
# pilot app repos (https://github.com/mitodl/hq/issues/14917) asks a Claude
# model on Bedrock for a short summary of what changed. Pull requests from
# forks get no OIDC token.
# The pilot repos that have a release issue: the report is read when testing a
# fix in QA before checking it off there, so libraries don't get one.
IMPACT_REPORT_REPOS = sorted(set(SECURITY_PILOT_REPOS) & release_workflow_repos())
# GitHub's numeric ID for the mitodl org, part of the immutable OIDC subject.
# Re-derive with `gh api /orgs/mitodl --jq .id`.
MITODL_GITHUB_ORG_ID = 7918516


def _pull_request_subjects(repo: str) -> list[str]:
    """Return both sub claims a pull_request token from *repo* can carry.

    Newer repos use GitHub's immutable subject, which adds the owner and repo
    IDs to their names; older ones the plain one. Both name only this repo, so
    trusting both keeps working if a repo switches.
    """
    repo_id = github.get_repository(
        full_name=repo, opts=InvokeOptions(provider=get_github_provider("mitodl"))
    ).repo_id
    name = repo.split("/", 1)[1]
    return [
        f"repo:{repo}:pull_request",
        f"repo:mitodl@{MITODL_GITHUB_ORG_ID}/{name}@{repo_id}:pull_request",
    ]


impact_report_token_conditions = {
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:aud": GITHUB_ACTIONS_OIDC_AUDIENCE,
    f"{GITHUB_ACTIONS_OIDC_ISSUER}:sub": [
        sub for repo in IMPACT_REPORT_REPOS for sub in _pull_request_subjects(repo)
    ],
}
impact_report_tags = AWSBase(
    tags={"OU": BusinessUnit.operations, "Environment": Environment.operations}
).tags
impact_report_role = iam.Role(
    "renovate-impact-report-role",
    name="renovate-impact-report",
    path="/ol-infrastructure/github-actions/",
    description="Bedrock access for the impact report on Renovate security PRs.",
    assume_role_policy=github_actions_oidc_provider.arn.apply(
        lambda provider_arn: json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRoleWithWebIdentity",
                        "Principal": {"Federated": provider_arn},
                        "Condition": {"StringEquals": impact_report_token_conditions},
                    }
                ],
            }
        )
    ),
    tags=impact_report_tags,
)
impact_report_bedrock_policy = {
    "Version": IAM_POLICY_VERSION,
    # Every Claude Haiku version, so moving to a newer one is a change to the
    # workflow's IMPACT_REPORT_MODEL_ID variable rather than to this policy,
    # while costlier models stay out of reach if the role is misused.
    "Statement": bedrock_invoke_statements(
        account_id, model_families=["anthropic.claude-haiku"]
    ),
}
lint_iam_policy(
    impact_report_bedrock_policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG
)
impact_report_bedrock_iam_policy = iam.Policy(
    "renovate-impact-report-bedrock-policy",
    name="renovate-impact-report-bedrock",
    path="/ol-infrastructure/github-actions/",
    description="Bedrock invoke for the impact report on Renovate security PRs.",
    policy=json.dumps(impact_report_bedrock_policy),
    tags=impact_report_tags,
)
iam.RolePolicyAttachment(
    "renovate-impact-report-bedrock-policy-attachment",
    role=impact_report_role.name,
    policy_arn=impact_report_bedrock_iam_policy.arn,
)
# Each repo's impact report workflow reads the role ARN from this variable.
for repo in IMPACT_REPORT_REPOS:
    repo_name = repo.split("/", 1)[1]
    github.ActionsVariable(
        f"{repo_name}-actions-variable-impact_report_aws_role_arn",
        repository=repo_name,
        variable_name="IMPACT_REPORT_AWS_ROLE_ARN",
        value=impact_report_role.arn,
        opts=ResourceOptions(provider=get_github_provider("mitodl")),
    )
export("renovate_impact_report_role_arn", impact_report_role.arn)
