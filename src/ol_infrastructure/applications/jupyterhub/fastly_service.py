"""The Fastly service in front of the course-notebook JupyterHub.

Everything passes through to APISIX uncached, except the content-hashed static
bundles, which are served and cached from the bucket the image build publishes
to. The VCL and the reasons for it are in :mod:`.vcl`.
"""

import json

import pulumi_fastly as fastly
from pulumi import Output, ResourceOptions
from pulumi_aws import iam

from bridge.lib.constants import JUPYTER_STATIC_BUCKET
from bridge.lib.magic_numbers import DEFAULT_HTTPS_PORT
from ol_infrastructure.applications.jupyterhub.vcl import (
    APISIX_BACKEND,
    STATIC_BUCKET_BACKEND,
    jupyterhub_snippets,
)
from ol_infrastructure.components.services.fastly import (
    OLFastlyDNSRecordConfig,
    OLFastlyTLS,
    OLFastlyTLSConfig,
)
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION
from ol_infrastructure.lib.aws.route53_helper import require_zone_id_from_domain
from ol_infrastructure.lib.fastly import (
    get_fastly_provider,
    s3_sigv4_signing_vcl,
    vcl_snippet,
)
from ol_infrastructure.lib.fastly_logging import fastly_logging_args
from ol_infrastructure.lib.ol_types import Application
from ol_infrastructure.lib.pulumi_helper import StackInfo

# Spawn progress is server-sent events that can go quiet while an image pulls,
# and singleuser.startTimeout is 600 seconds. Fastly's defaults are 15 and 10.
APISIX_TIMEOUT_MS = 600_000


def provision_jupyterhub_fastly(
    stack_info: StackInfo,
    domain_name: str,
    origin_domain: str,
    *,
    cutover: bool,
) -> fastly.ServiceVcl:
    """Create the Fastly service, its certificate and its bucket credentials.

    The service answers for ``domain_name`` as soon as it exists, so it can be
    tested by resolving that name to Fastly by hand. Learners only reach it
    once ``cutover`` points the DNS record at Fastly.

    :param stack_info: The stack being deployed.
    :param domain_name: The hub's public hostname.
    :param origin_domain: The hostname that only Fastly uses to reach APISIX.
    :param cutover: Whether DNS for ``domain_name`` points at Fastly. The name
        must leave ``eks:apisix_domains`` first, or external-dns reverts it.
    :returns: The Fastly service.
    :rtype: fastly.ServiceVcl
    """
    env = stack_info.env_suffix
    fastly_provider = get_fastly_provider()
    bucket_host = f"{JUPYTER_STATIC_BUCKET}.s3.us-east-1.amazonaws.com"

    # The bucket is private and Fastly reads it with SigV4. The user lives
    # under /ol-applications/ and has no tags because Concourse's deploy role
    # can only manage IAM users on those terms. Without s3:ListBucket a missing
    # key is a 403, which the VCL treats like any other miss.
    signer_user = iam.User(
        f"ol-jupyterhub-fastly-s3-signer-{env}",
        name=f"ol-jupyterhub-{env}-fastly-s3-signer",
        path="/ol-applications/",
    )
    signer_policy = iam.Policy(
        f"ol-jupyterhub-fastly-s3-signer-policy-{env}",
        path="/ol-applications/",
        policy=json.dumps(
            {
                "Version": IAM_POLICY_VERSION,
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": [f"arn:aws:s3:::{JUPYTER_STATIC_BUCKET}/*"],
                    }
                ],
            }
        ),
    )
    signer_policy_attachment = iam.UserPolicyAttachment(
        f"ol-jupyterhub-fastly-s3-signer-policy-attachment-{env}",
        user=signer_user.name,
        policy_arn=signer_policy.arn,
    )
    signer_access_key = iam.AccessKey(
        f"ol-jupyterhub-fastly-s3-signer-access-key-{env}",
        user=signer_user.name,
        opts=ResourceOptions(depends_on=[signer_policy_attachment]),
    )
    signing_vcl = Output.all(
        access_key_id=signer_access_key.id,
        secret_access_key=signer_access_key.secret,
    ).apply(
        lambda key: s3_sigv4_signing_vcl(
            key["access_key_id"],
            key["secret_access_key"],
            bucket_host,
            STATIC_BUCKET_BACKEND,
        )
    )

    service = fastly.ServiceVcl(
        f"jupyterhub-fastly-service-{env}",
        name=f"JupyterHub {env}",
        comment="Managed by Pulumi",
        backends=[
            # No override_host: APISIX has to see the public Host, or the OIDC
            # redirect_uri stops matching what Keycloak has registered.
            fastly.ServiceVclBackendArgs(
                name=APISIX_BACKEND,
                address=origin_domain,
                port=DEFAULT_HTTPS_PORT,
                use_ssl=True,
                ssl_cert_hostname=origin_domain,
                ssl_sni_hostname=origin_domain,
                first_byte_timeout=APISIX_TIMEOUT_MS,
                between_bytes_timeout=APISIX_TIMEOUT_MS,
            ),
            fastly.ServiceVclBackendArgs(
                name=STATIC_BUCKET_BACKEND,
                address=bucket_host,
                override_host=bucket_host,
                port=DEFAULT_HTTPS_PORT,
                use_ssl=True,
                ssl_cert_hostname=bucket_host,
                ssl_sni_hostname=bucket_host,
            ),
        ],
        domains=[
            fastly.ServiceVclDomainArgs(
                name=domain_name,
                comment=f"JupyterHub {env} course notebooks",
            ),
        ],
        # Kernels and terminals are WebSockets.
        product_enablement=fastly.ServiceVclProductEnablementArgs(websockets=True),
        request_settings=[
            # Generates the handler for the 801 the recv snippet raises.
            fastly.ServiceVclRequestSettingArgs(
                force_ssl=True,
                name="Generated by force TLS and enable HSTS",
                xff="leave",
            )
        ],
        snippets=[
            *(
                vcl_snippet(
                    name=snippet.name,
                    content=snippet.content,
                    type=snippet.type,
                    priority=snippet.priority,
                )
                for snippet in jupyterhub_snippets()
            ),
            vcl_snippet(
                name="Sign S3 miss requests with SigV4",
                content=signing_vcl,
                type="miss",
            ),
            vcl_snippet(
                name="Sign S3 pass requests with SigV4",
                content=signing_vcl,
                type="pass",
            ),
        ],
        **fastly_logging_args(
            name=f"fastly-jupyterhub-{env}",
            application=Application.jupyterhub,
            environment=env,
            s3_path=f"/{Application.jupyterhub}/{env}/",
            # OIDC callbacks carry the authorization code, and Jupyter accepts
            # ?token= on any URL.
            redact_query_strings=True,
        ),
        opts=fastly_provider,
    )

    OLFastlyTLS(
        f"jupyterhub-fastly-tls-{env}",
        tls_config=OLFastlyTLSConfig(
            subscription_resource_name=f"fastly-jupyterhub-{env}-tls-subscription",
            validation_resource_name=f"fastly-jupyterhub-{env}-tls-subscription-validation",
            domains=[domain_name],
            # Fastly put the subscription on a different configuration than the
            # "TLS v1.3" lookup returns, and every apply tried to move it.
            pin_configuration=True,
            dns_records=[
                OLFastlyDNSRecordConfig(
                    resource_name=f"jupyterhub-fastly-dns-record-{env}",
                    domain=domain_name,
                    zone_id=require_zone_id_from_domain(domain_name),
                )
            ]
            if cutover
            else [],
        ),
        opts=fastly_provider,
    )
    return service
