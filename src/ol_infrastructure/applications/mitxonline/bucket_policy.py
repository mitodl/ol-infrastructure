"""S3 bucket policy for the MITx Online application bucket."""

import json

# Issued verifiable credentials embed unsigned S3 URLs for these prefixes.
PUBLIC_CREDENTIAL_PREFIXES = ("original_images", "documents")


def build_bucket_policy(
    bucket_arn: str, signer_arn: str, *, public_credential_assets: bool
) -> str:
    """Return the policy that limits reads to the Fastly signer.

    With `public_credential_assets`, `GetObject` stays public on
    `PUBLIC_CREDENTIAL_PREFIXES` only.
    """
    statements: list[dict[str, str | dict[str, str] | list[str]]] = [
        {
            "Sid": "FastlySigV4Read",
            "Effect": "Allow",
            "Principal": {"AWS": signer_arn},
            "Action": "s3:GetObject",
            "Resource": f"{bucket_arn}/*",
        }
    ]
    if public_credential_assets:
        statements.append(
            {
                "Sid": "PublicReadCredentialAssets",
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": [f"{bucket_arn}/{p}/*" for p in PUBLIC_CREDENTIAL_PREFIXES],
            }
        )
    return json.dumps({"Version": "2012-10-17", "Statement": statements})
