"""Tests for the MITx Online bucket policy."""

import json

from ol_infrastructure.applications.mitxonline.bucket_policy import (
    build_bucket_policy,
)

ARN = "arn:aws:s3:::ol-mitxonline-app-test"
SIGNER = "arn:aws:iam::123456789012:user/signer"


def _statements(**kwargs) -> list[dict]:
    return json.loads(build_bucket_policy(ARN, SIGNER, **kwargs))["Statement"]


def test_production_policy_is_signer_plus_two_public_prefixes():
    assert _statements(public_credential_assets=True) == [
        {
            "Sid": "FastlySigV4Read",
            "Effect": "Allow",
            "Principal": {"AWS": SIGNER},
            "Action": "s3:GetObject",
            "Resource": f"{ARN}/*",
        },
        {
            "Sid": "PublicReadCredentialAssets",
            "Effect": "Allow",
            "Principal": "*",
            "Action": "s3:GetObject",
            "Resource": [f"{ARN}/original_images/*", f"{ARN}/documents/*"],
        },
    ]


def test_private_policy_has_no_public_statement():
    statements = _statements(public_credential_assets=False)
    assert [s["Sid"] for s in statements] == ["FastlySigV4Read"]
    assert all(s["Principal"] != "*" for s in statements)
