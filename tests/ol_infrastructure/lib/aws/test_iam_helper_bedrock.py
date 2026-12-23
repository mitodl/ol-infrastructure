"""bedrock_invoke_statements must produce a policy that passes lint as documented."""

import pytest

from ol_infrastructure.lib.aws.iam_helper import (
    BEDROCK_PARLIAMENT_CONFIG,
    IAM_POLICY_VERSION,
    bedrock_invoke_statements,
    lint_iam_policy,
)

ACCOUNT_ID = "123456789012"


@pytest.mark.parametrize("vendor", [None, "anthropic"])
def test_statements_pass_lint_with_documented_config(vendor):
    policy = {
        "Version": IAM_POLICY_VERSION,
        "Statement": bedrock_invoke_statements(ACCOUNT_ID, vendor=vendor),
    }
    lint_iam_policy(policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG)


def test_grants_no_marketplace_actions():
    # Subscribing enables a third-party model for the whole account; that is an
    # administrator's call, not a workload's.
    actions = [
        action
        for statement in bedrock_invoke_statements(ACCOUNT_ID)
        for action in statement["Action"]
    ]
    assert not [action for action in actions if action.startswith("aws-marketplace")]


def test_unscoped_allows_every_vendor():
    invoke = bedrock_invoke_statements(ACCOUNT_ID)[0]
    assert invoke["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/*",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/*",
    ]


def test_vendor_scopes_models_and_cross_region_profiles():
    invoke = bedrock_invoke_statements(ACCOUNT_ID, vendor="anthropic")[0]
    # The profile glob has to match the region-prefixed IDs Bedrock requires for
    # on-demand invocation of newer models, e.g. us.anthropic.claude-sonnet-5.
    assert invoke["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/anthropic.*",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/*anthropic*",
    ]


def test_inference_profiles_scope_to_profiles_and_their_models():
    invoke = bedrock_invoke_statements(
        ACCOUNT_ID,
        inference_profiles=[
            "global.anthropic.claude-haiku-4-5-20251001-v1:0",
            "us.anthropic.claude-sonnet-5",
        ],
    )[0]
    assert invoke["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0",
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/global.anthropic.claude-haiku-4-5-20251001-v1:0",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/us.anthropic.claude-sonnet-5",
    ]


def test_inference_profiles_pass_lint_with_documented_config():
    policy = {
        "Version": IAM_POLICY_VERSION,
        "Statement": bedrock_invoke_statements(
            ACCOUNT_ID, inference_profiles=["us.anthropic.claude-sonnet-5"]
        ),
    }
    lint_iam_policy(policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG)


def test_vendor_and_inference_profiles_are_exclusive():
    with pytest.raises(ValueError, match="not both"):
        bedrock_invoke_statements(
            ACCOUNT_ID,
            vendor="anthropic",
            inference_profiles=["us.anthropic.claude-sonnet-5"],
        )


def test_empty_inference_profiles_are_refused():
    # An empty list must not fall through to the unscoped globs.
    with pytest.raises(ValueError, match="is empty"):
        bedrock_invoke_statements(ACCOUNT_ID, inference_profiles=[])


@pytest.mark.parametrize(
    "profile",
    [
        "us.*",
        "us.anthropic.*",
        "us.anthropic.claude-?onnet-5",
        "anthropic.claude-sonnet-5",
        "claude-sonnet-5",
    ],
)
def test_inference_profiles_must_be_literal_profile_ids(profile):
    # A glob would widen the grant past the named models, and an ID without a
    # Region-group prefix has no model ID to derive.
    with pytest.raises(ValueError, match="Not system-defined"):
        bedrock_invoke_statements(ACCOUNT_ID, inference_profiles=[profile])


PROFILE_ID = "exampleprofile1"
APPLICATION_PROFILE_ARN = (
    f"arn:aws:bedrock:us-east-1:{ACCOUNT_ID}:application-inference-profile/{PROFILE_ID}"
)


def test_application_profiles_are_added_to_the_vendor_scope():
    # The vendor globs still cover the model the profile copies, which invoking
    # through the profile also needs.
    invoke = bedrock_invoke_statements(
        ACCOUNT_ID,
        vendor="cohere",
        application_inference_profile_arns=[APPLICATION_PROFILE_ARN],
    )[0]
    assert invoke["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/cohere.*",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/*cohere*",
        APPLICATION_PROFILE_ARN,
    ]


def test_application_profiles_pass_lint_with_documented_config():
    policy = {
        "Version": IAM_POLICY_VERSION,
        "Statement": bedrock_invoke_statements(
            ACCOUNT_ID,
            vendor="cohere",
            application_inference_profile_arns=[APPLICATION_PROFILE_ARN],
        ),
    }
    lint_iam_policy(policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG)


@pytest.mark.parametrize(
    "arn",
    [
        f"arn:aws:bedrock:us-east-1:{ACCOUNT_ID}:application-inference-profile/*",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:application-inference-profile/{PROFILE_ID}",
        f"arn:aws:bedrock:us-east-1:{ACCOUNT_ID}:inference-profile/us.cohere.embed-v4:0",
        PROFILE_ID,
    ],
)
def test_application_profiles_must_be_literal_arns(arn):
    with pytest.raises(ValueError, match="Not application inference profile ARNs"):
        bedrock_invoke_statements(
            ACCOUNT_ID, vendor="cohere", application_inference_profile_arns=[arn]
        )


def test_model_families_scope_to_every_version_of_a_family():
    invoke = bedrock_invoke_statements(
        ACCOUNT_ID, model_families=["anthropic.claude-haiku"]
    )[0]
    assert invoke["Resource"] == [
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-*",
        f"arn:aws:bedrock:*:{ACCOUNT_ID}:inference-profile/*.anthropic.claude-haiku-*",
    ]


def test_model_families_pass_lint_with_documented_config():
    policy = {
        "Version": IAM_POLICY_VERSION,
        "Statement": bedrock_invoke_statements(
            ACCOUNT_ID, model_families=["anthropic.claude-haiku"]
        ),
    }
    lint_iam_policy(policy, parliament_config=BEDROCK_PARLIAMENT_CONFIG)


@pytest.mark.parametrize(
    "families",
    [[], ["anthropic.claude-*"], ["claude-haiku"], ["anthropic.claude-haiku-"]],
)
def test_model_families_reject_empty_or_wildcard_names(families):
    with pytest.raises(ValueError, match=r"model_families|vendor\.family"):
        bedrock_invoke_statements(ACCOUNT_ID, model_families=families)


def test_model_families_exclusive_with_other_scopes():
    with pytest.raises(ValueError, match="not both"):
        bedrock_invoke_statements(
            ACCOUNT_ID, vendor="anthropic", model_families=["anthropic.claude-haiku"]
        )
