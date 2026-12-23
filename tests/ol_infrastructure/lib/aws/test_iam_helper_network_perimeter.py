"""The EKS network perimeter denies calls from outside the cluster's VPC."""

import pytest

from ol_infrastructure.lib.aws.iam_helper import (
    EKS_NETWORK_PERIMETER_PARLIAMENT_CONFIG,
    EKS_PRESIGNED_S3_ACTIONS,
    eks_network_perimeter_policy_arn,
    eks_network_perimeter_policy_document,
    lint_iam_policy,
)

SOURCE_IPS = ["52.44.139.100/32", "2600:1f18:e4d:8900::/56"]
VPC_ID = "vpc-0123456789abcdef0"
CONDITION = {
    "NotIpAddressIfExists": {"aws:SourceIp": SOURCE_IPS},
    # Matching the VPC id, not only requiring that one is set, so a VPC
    # endpoint in someone else's VPC does not pass.
    "StringNotEqualsIfExists": {"aws:SourceVpc": VPC_ID},
    "BoolIfExists": {"aws:ViaAWSService": "false"},
}


def test_denies_every_action_outside_the_nat_gateways_and_own_vpc():
    (statement,) = eks_network_perimeter_policy_document(
        source_ips=SOURCE_IPS, vpc_id=VPC_ID
    )["Statement"]
    assert statement["Effect"] == "Deny"
    assert statement["Action"] == "*"
    assert statement["Resource"] == "*"
    assert statement["Condition"] == CONDITION


def test_presigned_exemption_covers_only_the_named_objects():
    presigned = ["arn:aws:s3:::qa-edxapp-storage/*"]
    other_actions, unpresigned_objects = eks_network_perimeter_policy_document(
        source_ips=SOURCE_IPS, vpc_id=VPC_ID, presigned_s3_object_arns=presigned
    )["Statement"]
    assert other_actions["NotAction"] == list(EKS_PRESIGNED_S3_ACTIONS)
    # A stolen credential must not be able to overwrite the presigned objects.
    assert not [action for action in EKS_PRESIGNED_S3_ACTIONS if "Put" in action]
    assert other_actions["Resource"] == "*"
    assert unpresigned_objects["Action"] == list(EKS_PRESIGNED_S3_ACTIONS)
    assert unpresigned_objects["NotResource"] == presigned
    for statement in (other_actions, unpresigned_objects):
        assert statement["Effect"] == "Deny"
        assert statement["Condition"] == CONDITION


def test_arn_matches_the_path_the_eks_stack_creates_it_under():
    assert eks_network_perimeter_policy_arn("123456789012", "data-qa") == (
        "arn:aws:iam::123456789012:policy/ol-infrastructure/eks/data-qa/"
        "data-qa-network-perimeter"
    )


def test_perimeter_lint_exceptions_still_catch_a_malformed_statement():
    document = eks_network_perimeter_policy_document(
        source_ips=SOURCE_IPS, vpc_id=VPC_ID
    )
    document["Statement"][0]["Effect"] = "Dney"
    with pytest.raises(Exception, match="Potential issues"):
        lint_iam_policy(
            document, parliament_config=EKS_NETWORK_PERIMETER_PARLIAMENT_CONFIG
        )
