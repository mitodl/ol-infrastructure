import dataclasses
import sys
from pathlib import Path

from ol_concourse.lib.constants import REGISTRY_IMAGE
from ol_concourse.lib.containers import container_build_task
from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Command,
    GetStep,
    Identifier,
    Input,
    Job,
    Pipeline,
    PutStep,
    Resource,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import s3_object, ssh_git_repo

from bridge.lib.constants import JUPYTER_STATIC_BUCKET
from ol_concourse.pipelines.constants import ECR_REGION, dockerhub_ecr_image_uri
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data


@dataclasses.dataclass
class CourseImageInfo:
    course_name: str
    image_name: str
    repo_uri: str | None = None
    s3_bucket: str | None = None
    s3_object_path: str | None = None


# Used to make a parameterized pipeline which builds
# and publishes the image from GH to ECR
courses = [
    CourseImageInfo(
        course_name="course_deep_learning_foundations_and_applications",
        repo_uri="git@github.mit.edu:ol-notebooks/course_deep_learning_foundations_and_applications.git",
        image_name="deep_learning_foundations_and_applications",
    ),
    CourseImageInfo(
        course_name="supervised_learning_fundamentals",
        repo_uri="git@github.mit.edu:ol-notebooks/course_supervised_learning_fundamentals.git",
        image_name="supervised_learning_fundamentals",
    ),
    CourseImageInfo(
        course_name="introduction_to_data_analytics_and_machine_learning",
        repo_uri="git@github.mit.edu:ol-notebooks/course_introduction_to_data_analytics_and_machine_learning.git",
        image_name="introduction_to_data_analytics_and_machine_learning",
    ),
    CourseImageInfo(
        course_name="clustering_and_descriptive_ai",
        repo_uri="git@github.mit.edu:ol-notebooks/course_clustering_and_descriptive_ai.git",
        image_name="clustering_and_descriptive_ai",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.intro",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.INTRO-2025_C604.git",
        image_name="uai_source-uai.intro",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.0",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.0-3T2025.git",
        image_name="uai_source-uai.0",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.0a",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.0A-3T2025.git",
        image_name="uai_source-uai.0a",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.st1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.ST.1-1T2026.git",
        image_name="uai_source-uai.st1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.1-2T2025.git",
        image_name="uai_source-uai.1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.2",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.2-2T2025.git",
        image_name="uai_source-uai.2",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.3",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.3-3T2025.git",
        image_name="uai_source-uai.3",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.4",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.4-2025_C604.git",
        image_name="uai_source-uai.4",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.5",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.5-2025_C604.git",
        image_name="uai_source-uai.5",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.6",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.6-3T2025.git",
        image_name="uai_source-uai.6",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.7",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.7-3T2025.git",
        image_name="uai_source-uai.7",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.8",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.8-3T2025.git",
        image_name="uai_source-uai.8",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.9",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.9-3T2025.git",
        image_name="uai_source-uai.9",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.11",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.11-3T2025.git",
        image_name="uai_source-uai.11",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.12",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.12-3T2025.git",
        image_name="uai_source-uai.12",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.13",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.13-3T2025.git",
        image_name="uai_source-uai.13",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.mltl1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.MLTL.1-1T2026",
        image_name="uai_source-uai.mltl1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.pm1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.PM.1-1T2026",
        image_name="uai_source-uai.pm1",
    ),
    CourseImageInfo(
        course_name="base_authoring_image",
        s3_bucket="jupyter-courses-ci",
        s3_object_path="ol-jupyter-courses/admin/base_authoring_image.tar.gz",
        image_name="base_authoring_image",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.se1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.SE.1-1T2026",
        image_name="uai_source-uai.se1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.haim1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.HAIM.1-1T2026.git",
        image_name="uai_source-uai.haim1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.edm1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.EDM.1-1T2026.git",
        image_name="uai_source-uai.edm1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.15",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.15-1T2026.git",
        image_name="uai_source-uai.15",
    ),
    *[
        CourseImageInfo(
            course_name=f"mitxt-6.3710.{module_num}x",
            repo_uri=f"git@github.mit.edu:ol-notebooks/MITxT-6.3710.{module_num}x-2T2026.git",
            image_name=f"mitxt-6.3710.{module_num}x",
        )
        for module_num in range(3, 6)
    ],
    CourseImageInfo(
        course_name="uai_source-uai.scm1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.SCM.1-1T2026.git",
        image_name="uai_source-uai.scm1",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.scm2",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.SCM.2-1T2026.git",
        image_name="uai_source-uai.scm2",
    ),
    CourseImageInfo(
        course_name="uai_source-uai.cls1",
        repo_uri="git@github.mit.edu:ol-notebooks/UAI_SOURCE-UAI.CLS.1-1T2026.git",
        image_name="uai_source-uai.cls1",
    ),
    *[
        CourseImageInfo(
            course_name=f"mitxt-6.7960.{module_num}x",
            repo_uri=f"git@github.mit.edu:ol-notebooks/MITxT-6.7960.{module_num}x-2T2026.git",
            image_name=f"mitxt-6.7960.{module_num}x",
        )
        for module_num in range(1, 6)
    ],
]

# This infers the ECR url from the AWS account,
# the region and the repository name
# This part is common between both pipelines
course_image = Resource(
    name=Identifier("course_image"),
    type="registry-image",
    icon="docker",
    source={
        "repository": "ol-course-notebooks",
        "tag": "((image_name))",
        "aws_region": "us-east-1",
    },
)


def publish_static_task() -> TaskStep:
    """Publish the Jupyter static bundles the built image ships to the static bucket.

    The image is read only for package versions; the files come from PyPI.

    It runs after the image is pushed, so a failure here never holds back a
    course image: files that are not in the bucket are served by the pod.
    """
    return TaskStep(
        task=Identifier("publish-jupyter-static"),
        config=TaskConfig(
            platform="linux",
            # For python3 with boto3.
            image_resource=AnonymousResource(
                type=REGISTRY_IMAGE,
                source={
                    "repository": dockerhub_ecr_image_uri("mitodl/ol-infrastructure"),
                    "tag": "latest",
                    "aws_region": ECR_REGION,
                },
            ),
            inputs=[Input(name=Identifier("image"))],
            params={
                "STATIC_BUCKET": JUPYTER_STATIC_BUCKET,
                "AWS_DEFAULT_REGION": "us-east-1",
            },
            run=Command(
                path="python3",
                args=[
                    "-c",
                    Path(__file__)
                    .parent.joinpath("scripts", "publish_jupyter_static.py")
                    .read_text(),
                    "image/image.tar",
                ],
            ),
        ),
    )


def pipeline_for_github():
    course_repository = ssh_git_repo(
        name=Identifier("course_name"),
        uri="((course_repo))",
        branch="main",
        private_key="((github.ol_notebooks_private_ssh_key))",
    )

    build_task = container_build_task(
        inputs=[Input(name=course_repository.name)],
        build_parameters={"CONTEXT": course_repository.name},
    )

    return Pipeline(
        resources=[course_repository, course_image],
        jobs=[
            Job(
                name=Identifier("build-and-publish-container"),
                plan=[
                    GetStep(get=course_repository.name, trigger=True),
                    build_task,
                    PutStep(
                        put=course_image.name,
                        params={
                            "image": "image/image.tar",
                            "additional_tags": f"./{course_repository.name}"
                            f"/.git/describe_ref",
                        },
                    ),
                    publish_static_task(),
                ],
            )
        ],
    )


def pipeline_for_s3():
    s3_archive = s3_object(
        name=Identifier("course_name"),
        bucket="((s3_bucket))",
        object_path="((s3_object_path))",
    )

    # We may want to remove the cruft that the S3 resource
    # provides alongside the unzipped archive:
    # s3_uri, url, version files as detailed at
    # https://github.com/concourse/s3-resource?tab=readme-ov-file#in-fetch-an-object-from-the-bucket

    build_task = container_build_task(
        inputs=[Input(name=s3_archive.name)],
        build_parameters={"CONTEXT": f"{s3_archive.name}"},
    )

    return Pipeline(
        resources=[s3_archive, course_image],
        jobs=[
            Job(
                name=Identifier("build-and-publish-container"),
                plan=[
                    GetStep(get=s3_archive.name, trigger=True, params={"unpack": True}),
                    build_task,
                    PutStep(
                        put=course_image.name,
                        params={
                            "image": "image/image.tar",
                        },
                    ),
                    publish_static_task(),
                ],
            )
        ],
    )


if __name__ == "__main__":
    _course_image_user_data = {
        "description": (
            "Template for `jupyter_notebook_docker_image_build`, an "
            "instance-group pipeline (one instance per `image_name`) that "
            "builds a per-course Jupyter authoring image and publishes it to "
            "ECR as `ol-course-notebooks:{image_name}`, then publishes the "
            "content-hashed static bundles of the Jupyter packages the image "
            f"ships, fetched from PyPI, to the `{JUPYTER_STATIC_BUCKET}` "
            "bucket for the edge to serve. This "
            "script emits two "
            "interchangeable pipeline bodies -- `github_definition.json` "
            "(source pulled from an `ol-notebooks` GitHub repo via "
            "`((course_repo))`) and `s3_definition.json` (source unpacked "
            "from an S3 archive via `((s3_bucket))`/`((s3_object_path))`) -- "
            "the same body is reused for every course of that source type, "
            "with the course-specific values supplied at `fly set-pipeline` "
            "time via `--var`/`--instance-var`, not baked into this JSON."
        ),
        "team": "infrastructure",
        "category": "data-platform",
    }
    github_pipeline = pipeline_for_github()
    github_output = pipeline_json_with_user_data(
        github_pipeline, user_data=_course_image_user_data
    )
    with open("github_definition.json", "w") as definition:  # noqa: PTH123
        definition.write(github_output)
    sys.stdout.write(github_output)
    s3_pipeline = pipeline_for_s3()
    s3_output = pipeline_json_with_user_data(
        s3_pipeline, user_data=_course_image_user_data
    )
    with open("s3_definition.json", "w") as definition:  # noqa: PTH123
        definition.write(s3_output)
    sys.stdout.write(s3_output)
    for course in courses:
        if course.repo_uri:
            sys.stdout.write(
                f"fly -t <prod_target> set-pipeline "
                f"-p jupyter_notebook_docker_image_build "
                f"-c github_definition.json --var course_repo={course.repo_uri} "
                f"--instance-var image_name={course.image_name}\n"
            )
        else:
            sys.stdout.write(
                f"fly -t <prod_target> set-pipeline "
                f"-p jupyter_notebook_docker_image_build "
                f"-c s3_definition.json --var s3_bucket={course.s3_bucket} "
                f"--var s3_object_path={course.s3_object_path} "
                f"--instance-var image_name={course.image_name}\n"
            )
