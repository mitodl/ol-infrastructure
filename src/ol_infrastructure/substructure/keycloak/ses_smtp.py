"""SES sender for the realms that MIT staff sign in to."""

import json

from pulumi import ResourceOptions
from pulumi_aws import iam, ses

from ol_infrastructure.lib.pulumi_helper import StackInfo

SES_SMTP_HOST = "email-smtp.us-east-1.amazonaws.com"
STAFF_REALM_SENDER = "odl-devops@mit.edu"


def create_ses_smtp_key(stack_info: StackInfo) -> iam.AccessKey:
    """Create an IAM user that can only send as the staff realms' address.

    Keycloak can only log in to SMTP with a stored username and password, and SES
    doesn't accept SMTP passwords made from a role's temporary credentials.

    :param stack_info: The stack being deployed.
    :returns: The key. Its ``id`` is the SMTP username and its
        ``ses_smtp_password_v4`` the password.
    :rtype: iam.AccessKey
    """
    # Every environment shares one AWS account, so one stack owns the identity and
    # leaves it in place if the resource is ever removed.
    if stack_info.env_suffix == "production":
        ses.EmailIdentity(
            "keycloak-ses-sender",
            email=STAFF_REALM_SENDER,
            opts=ResourceOptions(retain_on_delete=True),
        )

    # No tags: Concourse's role has no iam:TagUser. The path is one it can manage.
    user = iam.User(
        "keycloak-ses-smtp-user",
        name=f"keycloak-ses-smtp-{stack_info.env_suffix}",
        path="/ol-applications/",
    )
    policy = iam.Policy(
        "keycloak-ses-smtp-policy",
        path="/ol-applications/",
        policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "ses:SendRawEmail",
                        "Resource": (
                            f"arn:aws:ses:us-east-1:*:identity/{STAFF_REALM_SENDER}"
                        ),
                    }
                ],
            }
        ),
    )
    attachment = iam.UserPolicyAttachment(
        "keycloak-ses-smtp-policy-attachment",
        user=user.name,
        policy_arn=policy.arn,
    )
    return iam.AccessKey(
        "keycloak-ses-smtp-access-key",
        user=user.name,
        opts=ResourceOptions(depends_on=[attachment]),
    )
