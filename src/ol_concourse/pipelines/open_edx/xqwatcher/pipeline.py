import sys

from ol_concourse.lib.containers import container_build_task
from ol_concourse.lib.models.fragment import PipelineFragment
from ol_concourse.lib.models.pipeline import (
    GetStep,
    Identifier,
    Input,
    Job,
    Pipeline,
    PutStep,
)
from ol_concourse.lib.resources import git_repo, registry_image

from bridge.settings.openedx.accessors import filter_deployments_by_application
from bridge.settings.openedx.types import OpenEdxApplication, OpenEdxSupportedRelease
from ol_concourse.pipelines.constants import (
    OPENEDX_GH_ISSUES_REPOSITORY,
    PULUMI_CODE_PATH,
    PULUMI_WATCHED_PATHS,
)
from ol_concourse.pipelines.jobs import pulumi_jobs_chain
from ol_concourse.pipelines.secrets_map import project_secrets_paths
from ol_concourse.pipelines.versions_map import project_version_paths


def build_xqwatcher_pipeline(release_name: OpenEdxSupportedRelease):
    xqwatcher_repo = git_repo(
        name=Identifier("xqueue-watcher-code"),
        uri="https://github.com/mitodl/xqueue-watcher",
        branch="master",
    )

    xqwatcher_registry_image = registry_image(
        name=Identifier("xqueue-watcher-container"),
        image_repository="mitodl/xqueue-watcher",
        image_tag="latest",
        username="((dockerhub.username))",
        password="((dockerhub.password))",  # noqa: S106
    )

    xqwatcher_pulumi_code = git_repo(
        name=Identifier("ol-infrastructure-deploy"),
        uri="https://github.com/mitodl/ol-infrastructure",
        branch="main",
        paths=[
            *PULUMI_WATCHED_PATHS,
            PULUMI_CODE_PATH.joinpath("applications/xqwatcher/"),
            "src/bridge/settings/openedx/",
            *project_version_paths("applications/xqwatcher/"),
            *project_secrets_paths("applications/xqwatcher/"),
        ],
    )

    image_build_job = Job(
        name=Identifier("build-xqueue-watcher-image"),
        plan=[
            GetStep(get=xqwatcher_repo.name, trigger=True),
            container_build_task(
                inputs=[
                    Input(name=xqwatcher_repo.name),
                ],
                build_parameters={
                    "CONTEXT": xqwatcher_repo.name,
                    "DOCKERFILE": f"{xqwatcher_repo.name}/Dockerfile",
                },
            ),
            PutStep(
                put=xqwatcher_registry_image.name,
                params={
                    "image": "image/image.tar",
                    "additional_tags": f"./{xqwatcher_repo.name}/.git/describe_ref",
                },
            ),
        ],
    )

    container_fragment = PipelineFragment(
        resources=[xqwatcher_repo, xqwatcher_registry_image],
        jobs=[image_build_job],
    )

    loop_fragments = []
    for deployment in filter_deployments_by_application(
        release_name, OpenEdxApplication.xqwatcher
    ):
        pulumi_fragment = pulumi_jobs_chain(
            xqwatcher_pulumi_code,
            refresh_stack=True,
            topology="preview-gated",
            record_deployments=False,
            auto_deploy_stages=["CI"],
            github_issue_repository=OPENEDX_GH_ISSUES_REPOSITORY[
                deployment.deployment_name
            ],
            stack_names=[
                f"{deployment.deployment_name}.{stage}"
                for stage in deployment.envs_by_release(release_name)
            ],
            project_name="ol-infrastructure-xqwatcher-server",
            project_source_path=PULUMI_CODE_PATH.joinpath("applications/xqwatcher/"),
            dependencies=[
                GetStep(
                    get=container_fragment.resources[-1].name,
                    trigger=True,
                    passed=[container_fragment.jobs[-1].name],
                ),
            ],
            env_vars_from_files={
                "XQWATCHER_DOCKER_TAG": f"{xqwatcher_registry_image.name}/digest"
            },
        )
        loop_fragments.append(pulumi_fragment)

    combined_fragments = PipelineFragment.combine_fragments(
        container_fragment,
        *loop_fragments,
    )

    return Pipeline(
        resource_types=combined_fragments.resource_types,
        resources=[
            *combined_fragments.resources,
            xqwatcher_pulumi_code,
        ],
        jobs=combined_fragments.jobs,
    )


if __name__ == "__main__":
    if len(sys.argv) < 2:  # noqa: PLR2004
        releases = [r.name for r in OpenEdxSupportedRelease]
        sys.stderr.write(
            f"Usage: {sys.argv[0]} <release_name>\n"
            f"Available releases: {', '.join(releases)}\n"
        )
        sys.exit(1)
    from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data

    release_name = OpenEdxSupportedRelease[sys.argv[1]]
    xqwatcher_pipeline = build_xqwatcher_pipeline(
        release_name,
    )
    pipeline_json = pipeline_json_with_user_data(
        xqwatcher_pipeline,
        user_data={
            "description": (
                "Builds the xqueue-watcher container image, which polls xqueue "
                "for pending student submissions and dispatches them to the "
                "configured external graders, then deploys it via Pulumi to "
                f"every mitodl deployment running the `{release_name}` Open edX "
                "release."
            ),
            "team": "infrastructure",
            "category": "open-edx",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(pipeline_json)
    sys.stdout.write(pipeline_json)
    sys.stdout.writelines(
        (
            "\n",
            (
                "fly -t <target> set-pipeline -p"
                f" docker-pulumi-xqwatcher-{release_name} -c definition.json"
            ),
        )
    )
