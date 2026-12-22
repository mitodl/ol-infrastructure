# ruff: noqa: E501
import os
import sys
from pathlib import Path

from ol_concourse.lib.containers import ensure_ecr_task
from ol_concourse.lib.models.fragment import PipelineFragment
from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Command,
    Duration,
    GetStep,
    GroupConfig,
    Identifier,
    InParallelStep,
    Input,
    Job,
    LoadVarStep,
    Output,
    Pipeline,
    Platform,
    PutStep,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import (
    git_repo,
    github_release,
    registry_image,
    ssh_git_repo,
)

from bridge.settings.openedx.accessors import (
    fetch_application_version,
    filter_deployments_by_release,
)
from bridge.settings.openedx.types import (
    OpenEdxApplication,
    OpenEdxSupportedRelease,
)
from ol_concourse.pipelines.constants import (
    ECR_REGION,
    OPENEDX_GH_ISSUES_REPOSITORY,
    PULUMI_CODE_PATH,
    PULUMI_WATCHED_PATHS,
)
from ol_concourse.pipelines.jobs import pulumi_jobs_chain
from ol_concourse.pipelines.open_edx.edx_platform_v3.build_manifest import (
    LEHRER_BUILD_MANIFEST_PATH,
    check_build_manifest,
)
from ol_concourse.pipelines.open_edx.edx_platform_v3.e2e import (
    e2e_fragment,
    e2e_target,
    stage_deploy_job,
)
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data
from ol_concourse.pipelines.secrets_map import project_secrets_paths
from ol_concourse.pipelines.versions_map import project_version_paths

# No lifecycle policy: every release and deployment shares this repository, and a
# count or age limit could expire an image that a stack still runs.
EDXAPP_ECR_REPOSITORY = "mitodl/edxapp"

SYSADMIN_PLUGIN_PATH = "src/edx_sysadmin"


def build_edx_pipeline(release_names: list[str], build_manifest: Path) -> Pipeline:
    """Build the edxapp image and deploy pipeline for ``release_names``.

    :param release_names: Open edX releases to build.
    :param build_manifest: lehrer's ``build_manifest.yaml``, checked before
        anything is built so a schema or cell mismatch fails here, at
        set-pipeline time, rather than in a build job.
    :returns: The pipeline.
    :rtype: Pipeline
    :raises BuildManifestMismatchError: when the manifest can't serve it.
    """
    check_build_manifest(
        build_manifest,
        [
            (release_name, deployment.deployment_name)
            for release_name in release_names
            for deployment in filter_deployments_by_release(release_name)
        ],
    )
    # This resource will be shared by all releases/deployment combinations
    lehrer_git_resource = git_repo(
        name=Identifier("lehrer"),
        uri="https://github.com/mitodl/lehrer",
        branch="main",
        check_every="10m",
    )
    # edx-sysadmin is built from this checkout in place of the release lehrer
    # pins. Every other plugin still comes from its pin.
    sysadmin_git_resource = ssh_git_repo(
        name=Identifier("open-edx-plugins"),
        uri="git@github.com:mitodl/open-edx-plugins-private",
        branch="main",
        paths=[SYSADMIN_PLUGIN_PATH],
        private_key="((edx_private_source.open_edx_plugins_deploy_key))",
    ).model_copy(update={"check_every": Duration("10m")})

    container_fragments = []
    pulumi_fragments = []
    e2e_fragments = []
    group_configs = []

    for release_name in release_names:
        openedx_release = OpenEdxSupportedRelease[release_name]
        job_names = []
        for deployment in filter_deployments_by_release(release_name):
            deployment_name = deployment.deployment_name

            # Theme related resource setup
            theme_git_resources = []
            theme_get_steps = []
            theme = fetch_application_version(
                openedx_release, deployment_name, OpenEdxApplication.theme
            )
            if theme is None:
                msg = f"No theme version for {deployment_name} on {release_name}"
                raise ValueError(msg)
            theme_git_resource = git_repo(
                name=Identifier(f"{release_name}-{deployment_name}-theme"),
                uri=theme.git_origin,
                branch=theme.release_branch,
                check_every="24h",
            )
            theme_git_resources.append(theme_git_resource)
            theme_get_steps.append(GetStep(get=theme_git_resource.name, trigger=True))

            # edx_platform related resource setup
            edx_platform_git_resources = []
            edx_platform_get_steps = []
            edx_platform = fetch_application_version(
                openedx_release, deployment_name, OpenEdxApplication.edxapp
            )
            if edx_platform is None:
                msg = f"No edx-platform version for {deployment_name} on {release_name}"
                raise ValueError(msg)
            edx_platform_git_resource = ssh_git_repo(
                name=Identifier(f"{release_name}-{deployment_name}-edx-platform"),
                uri=edx_platform.git_origin,
                branch=edx_platform.release_branch,
                private_key="((edx_private_source.edx_platform_deploy_key))",
            ).model_copy(update={"check_every": Duration("10m")})
            edx_platform_git_resources.append(edx_platform_git_resource)
            edx_platform_get_steps.append(
                GetStep(
                    get=edx_platform_git_resource.name,
                    trigger=True,
                    params={"depth": 1},
                )
            )

            node_version = edx_platform.release.node_version

            nodejs_github_release = github_release(
                name=Identifier(f"nodejs-{node_version}-released-version"),
                owner="nodejs",
                repository="node",
                tag_filter=rf"^v({node_version}\.\d+\.\d+)",
                order_by="version",
                github_token="",
            )

            # Pulumi code related resource setup
            edx_pulumi_code = git_repo(
                name=Identifier(f"edxapp-ol-infrastructure-pulumi-{deployment_name}"),
                uri="https://github.com/mitodl/ol-infrastructure",
                branch="main",
                depth=1,
                check_every="10m",
                paths=[
                    *PULUMI_WATCHED_PATHS,
                    "src/ol_infrastructure/applications/edxapp/",
                    "src/bridge/settings/openedx/",
                    *project_version_paths("applications/edxapp/"),
                    *project_secrets_paths("applications/edxapp/"),
                ],
            )

            # Docker image related resource setup
            edx_registry_image_resource = registry_image(
                name=Identifier(f"edxapp-{release_name}-{deployment_name}-image-ecr"),
                image_repository=EDXAPP_ECR_REPOSITORY,
                image_tag=f"{release_name}-{deployment_name}",
                ecr_region=ECR_REGION,
            )

            # Proctortrack v2 compiles its public key into the proctoring worker
            # JS at build time. Only MITx Online uses Proctortrack.
            js_env_args = (
                " --js-env-extra-config"
                """ '{"PROCTORTRACK_PUBLIC_KEY":"((proctortrack.public_key))"}'"""
                if deployment_name == "mitxonline"
                else ""
            )

            # Each build requires several inputs, build that list pre-emptively
            edxapp_build_job = Job(
                name=f"build-{release_name}-{deployment_name}-edxapp-image",
                build_log_retention={"builds": 10},
                max_in_flight=1,
                plan=[
                    InParallelStep(
                        in_parallel=theme_get_steps
                        + edx_platform_get_steps
                        + [
                            GetStep(
                                get=lehrer_git_resource.name,
                                trigger=True,
                                params={"depth": 1},
                            ),
                            GetStep(
                                get=sysadmin_git_resource.name,
                                trigger=True,
                                params={"depth": 1},
                            ),
                            GetStep(get=nodejs_github_release.name, trigger=False),
                        ]
                    ),
                    LoadVarStep(
                        load_var="node_version",
                        reveal=True,
                        file=f"{nodejs_github_release.name}/version",
                    ),
                    TaskStep(
                        task=Identifier("build"),
                        privileged=True,
                        config=TaskConfig(
                            platform=Platform.linux,
                            image_resource=AnonymousResource(
                                type="registry-image",
                                source={
                                    "repository": "mitodl/dcind",
                                    "tag": "latest",
                                },
                            ),
                            # Mount edx-platform and the theme as siblings of the
                            # lehrer checkout so the dagger module's relative
                            # --source / --theme-source paths resolve.
                            inputs=[
                                Input(name=lehrer_git_resource.name),
                                Input(name=edx_platform_git_resource.name),
                                Input(name=theme_git_resource.name),
                                Input(name=sysadmin_git_resource.name),
                            ],
                            outputs=[Output(name=Identifier("artifacts"))],
                            run=Command(
                                path="bash",
                                args=[
                                    "-c",
                                    f"""source /docker-lib.sh;
                                    start_docker;
                                    echo "{release_name}-{deployment_name}-$(cat {edx_platform_git_resource.name}/.git/short_ref)" > artifacts/tag.txt;
                                    mkdir -p plugin-source/src;
                                    cp -r {sysadmin_git_resource.name}/{SYSADMIN_PLUGIN_PATH} plugin-source/src/;
                                    cd {lehrer_git_resource.name};
                                    RELEASE_NAME={release_name};
                                    DEPLOYMENT_NAME={deployment_name};
                                    EDX_PLATFORM_DIR="../{edx_platform_git_resource.name}"
                                    THEME_DIR="../{theme_git_resource.name}"
                                    PYTHON_VERSION="{edx_platform.runtime_version}"
                                    NODE_VERSION="((.:node_version))"
                                    DAGGER_LOG_LEVEL=debug dagger call platform build-platform --progress plain --deployment-name $DEPLOYMENT_NAME --release-name $RELEASE_NAME --build-manifest ./{LEHRER_BUILD_MANIFEST_PATH} --custom-settings ./deployments/mit-ol/settings --source $EDX_PLATFORM_DIR --theme-source $THEME_DIR --plugin-source ../plugin-source --node-version $NODE_VERSION --python-version $PYTHON_VERSION{js_env_args} export --path ../artifacts/image.tar;""",
                                ],
                            ),
                        ),
                    ),
                    ensure_ecr_task(EDXAPP_ECR_REPOSITORY),
                    PutStep(
                        put=edx_registry_image_resource.name,
                        inputs=[Identifier("artifacts")],
                        params={
                            "image": "artifacts/image.tar",
                            "additional_tags": "artifacts/tag.txt",
                        },
                        no_get=True,
                    ),
                ],
            )

            job_names.append(edxapp_build_job.name)

            container_fragments.append(
                PipelineFragment(
                    resources=[
                        lehrer_git_resource,
                        sysadmin_git_resource,
                        edx_registry_image_resource,
                        edx_pulumi_code,
                        nodejs_github_release,
                        *theme_git_resources,
                        *edx_platform_git_resources,
                    ],
                    jobs=[edxapp_build_job],
                )
            )

            pulumi_fragments.append(
                pulumi_jobs_chain(
                    edx_pulumi_code,
                    # edxapp's Pulumi code provisions Fastly resources; refresh
                    # calls the Fastly API and fails while the token is rotated.
                    refresh_stack=False,
                    # Gate each stage on a preview OF ITSELF. edxapp is the
                    # largest blast radius in the estate and its environments
                    # are the most likely to have drifted -- exactly what the
                    # previously-deployed stack's diff cannot show.
                    #
                    # This also fixes coverage that preview_next_stack could not
                    # reach: edxapp splits one deployment across Open edX
                    # releases, so mitx CI and mitx QA are built by DIFFERENT
                    # chain calls and a next-stack preview cannot span them.
                    topology="preview-gated",
                    record_deployments=False,
                    auto_deploy_stages=["CI"],
                    github_issue_repository=OPENEDX_GH_ISSUES_REPOSITORY[
                        deployment.deployment_name
                    ],
                    stack_names=[
                        f"{deployment.deployment_name}.{stage}"
                        for stage in deployment.envs_by_release(openedx_release)
                    ],
                    project_name=f"ol-infrastructure-edxapp-application.{deployment.deployment_name}",
                    project_source_path=PULUMI_CODE_PATH.joinpath(
                        "applications/edxapp",
                    ),
                    dependencies=[
                        # preview-gated honours this trigger on the auto-deploy CI
                        # stage and QA/Production previews, and strips it from the
                        # gated deploys.
                        GetStep(
                            get=edx_registry_image_resource.name,
                            trigger=True,
                            passed=[edxapp_build_job.name],
                            params={"skip_download": True},
                        ),
                    ],
                    additional_env_vars={"OPENEDX_RELEASE": release_name},
                    env_vars_from_files={
                        "EDXAPP_DOCKER_IMAGE_DIGEST": (
                            f"{edx_registry_image_resource.name}/digest"
                        ),
                    },
                )
            )
            job_names.extend([job.name for job in pulumi_fragments[-1].jobs])

            # Non-blocking end-to-end tests after a stage's deploy (see e2e.py).
            # Nothing takes `passed` from them, so the chain above is unchanged.
            for stage in deployment.envs_by_release(openedx_release):
                target = e2e_target(deployment_name, stage)
                if target is None:
                    continue
                deploy_job = stage_deploy_job(
                    [job.name for job in pulumi_fragments[-1].jobs],
                    deployment_name,
                    stage,
                )
                e2e_fragments.append(
                    e2e_fragment(
                        target,
                        deploy_job=deploy_job,
                        image=edx_registry_image_resource,
                        pulumi_code=edx_pulumi_code,
                    )
                )
                job_names.extend(job.name for job in e2e_fragments[-1].jobs)

        combined_fragments = PipelineFragment.combine_fragments(
            *container_fragments, *pulumi_fragments, *e2e_fragments
        )
        group_config = GroupConfig(
            name=f"{release_name}",
            jobs=job_names,
        )
        group_configs.append(group_config)
    return Pipeline(
        resource_types=combined_fragments.resource_types,
        resources=[
            *combined_fragments.resources,
        ],
        jobs=combined_fragments.jobs,
        groups=group_configs,
    )


if __name__ == "__main__":
    releases = [release_name.name for release_name in OpenEdxSupportedRelease]
    # meta.py points this at the lehrer checkout it passes in. Run by hand,
    # point it at a lehrer checkout of main, which is what the pipeline builds.
    pipeline_json = pipeline_json_with_user_data(
        build_edx_pipeline(releases, Path(os.environ["LEHRER_BUILD_MANIFEST"])),
        user_data={
            "description": (
                "Builds the edx-platform Docker image (edx-platform + theme, via "
                "the `lehrer` dagger module) for every supported Open edX release "
                f"({', '.join(releases)}) and deployment combination, then deploys "
                "each via a Pulumi chain gated on a preview of itself "
                "(`topology=preview-gated`) rather than the previous stage's diff -- "
                "edxapp is the highest blast-radius app in the estate and its "
                "environments are the most likely to have drifted."
            ),
            "team": "infrastructure",
            "category": "open-edx",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(pipeline_json)
    sys.stdout.write(pipeline_json)
    sys.stdout.writelines(
        {
            "\n",
            (
                "fly -t pr-inf set-pipeline -p dagger-pulumi-edxapp-global -c"
                " definition.json"
            ),
        }
    )
