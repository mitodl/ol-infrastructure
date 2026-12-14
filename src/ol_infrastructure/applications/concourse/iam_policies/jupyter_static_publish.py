from bridge.lib.constants import JUPYTER_STATIC_BUCKET
from ol_infrastructure.lib.aws.iam_helper import IAM_POLICY_VERSION

# AWS Permissions Document
# Lets the course notebook image builds (jupyter_notebook_docker_image_build,
# infrastructure team) publish the static bundles of the Jupyter packages each
# image ships to the bucket the edge serves them from. Attach it to every pool
# such a build can land on: the team-scoped 'infra' pool and the global
# 'generic' pool.
#
# GetObject and ListBucket are for the existence check before each upload;
# without ListBucket a missing key reads as 403 instead of 404. There is no
# DeleteObject: published keys are permanent, and the bucket policy refuses a
# put that would replace one.
#
# The last statement is the one image whose source is an S3 archive rather than
# a git repository (base_authoring_image). The bucket is versioned and the
# Concourse s3 resource fetches by version id, hence GetObjectVersion.
policy_definition = {
    "Version": IAM_POLICY_VERSION,
    "Statement": [
        {
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": f"arn:aws:s3:::{JUPYTER_STATIC_BUCKET}",
        },
        {
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject"],
            "Resource": f"arn:aws:s3:::{JUPYTER_STATIC_BUCKET}/*",
        },
        {
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:GetObjectVersion"],
            "Resource": "arn:aws:s3:::jupyter-courses-ci/ol-jupyter-courses/admin/*",
        },
    ],
}
