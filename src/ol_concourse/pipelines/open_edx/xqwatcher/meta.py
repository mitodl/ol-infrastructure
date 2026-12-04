import sys

from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Command,
    GetStep,
    Identifier,
    Input,
    Job,
    Output,
    Pipeline,
    Platform,
    SetPipelineStep,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import git_repo

from bridge.settings.openedx.accessors import filter_deployments_by_application
from bridge.settings.openedx.types import OpenEdxApplication, OpenEdxSupportedRelease
from ol_concourse.pipelines.constants import ECR_REGION, dockerhub_ecr_image_uri

pipeline_code = git_repo(
    name=Identifier("xqwatcher-pipeline-code"),
    uri="https://github.com/mitodl/ol-infrastructure",
    paths=[
        "src/bridge/settings/openedx/",
        "pyproject.toml",
        "src/ol_concourse/pipelines/jobs.py",
        "src/ol_concourse/pipelines/constants.py",
        "src/ol_concourse/pipelines/secrets_map.py",
        "src/ol_concourse/pipelines/open_edx/xqwatcher/",
    ],
)


def build_meta_job(release_name):
    if release_name == "meta":
        pipeline_definition_path = (
            "src/ol_concourse/pipelines/open_edx/xqwatcher/meta.py"
        )
        pipeline_team = "main"
        pipeline_id = "self"
    else:
        pipeline_definition_path = (
            "src/ol_concourse/pipelines/open_edx/xqwatcher/pipeline.py"
        )
        pipeline_team = "infrastructure"
        pipeline_id = f"docker-pulumi-xqwatcher-{release_name}"
    return Job(
        name=Identifier(f"create-xqwatcher-{release_name}-pipeline"),
        plan=[
            GetStep(get=pipeline_code.name, trigger=True),
            TaskStep(
                task=Identifier(f"generate-{release_name}-pipeline-definition"),
                config=TaskConfig(
                    platform=Platform.linux,
                    image_resource=AnonymousResource(
                        type="registry-image",
                        source={
                            "repository": dockerhub_ecr_image_uri(
                                "mitodl/ol-infrastructure"
                            ),
                            "tag": "latest",
                            "aws_region": ECR_REGION,
                        },
                    ),
                    inputs=[Input(name=Identifier(pipeline_code.name))],
                    outputs=[Output(name=Identifier("pipeline"))],
                    params={"PYTHONPATH": f"../{pipeline_code.name}/src"},
                    run=Command(
                        path="python",
                        dir="pipeline",
                        user="root",
                        args=[
                            f"../{pipeline_code.name}/{pipeline_definition_path}",
                            release_name,
                        ],
                    ),
                ),
            ),
            SetPipelineStep(
                team=pipeline_team,
                set_pipeline=Identifier(pipeline_id),
                file="pipeline/definition.json",
            ),
        ],
    )


# A release with no xqwatcher deployments yields a pipeline with an unused
# deploy resource, which fails validation, so only generate pipelines for
# releases that deploy it.
meta_jobs = [
    build_meta_job(release_name)
    for release_name in OpenEdxSupportedRelease
    if filter_deployments_by_application(release_name, OpenEdxApplication.xqwatcher)
]
meta_jobs.append(build_meta_job("meta"))

meta_pipeline = Pipeline(resources=[pipeline_code], jobs=meta_jobs)


if __name__ == "__main__":
    from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data

    pipeline_json = pipeline_json_with_user_data(
        meta_pipeline,
        user_data={
            "description": (
                "Regenerates and applies the per-release xqwatcher pipelines "
                "(`docker-pulumi-xqwatcher-{release}`) for each "
                "`OpenEdxSupportedRelease` that deploys xqwatcher, plus this "
                "meta pipeline itself."
            ),
            "team": "main",
            "category": "meta",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(pipeline_json)
    sys.stdout.write(pipeline_json)
    sys.stdout.write(
        "\nfly -t <target> set-pipeline -p docker-pulumi-xqwatcher-meta -c definition.json"  # noqa: E501
    )
