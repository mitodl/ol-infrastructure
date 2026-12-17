import sys
from typing import TypedDict

from ol_concourse.lib.containers import container_build_task
from ol_concourse.lib.models.fragment import PipelineFragment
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
    PutStep,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import git_repo, registry_image

from ol_concourse.pipelines.constants import (
    ECR_REGION,
    PULUMI_CODE_PATH,
    PULUMI_WATCHED_PATHS,
    dockerhub_ecr_image_uri,
)
from ol_concourse.pipelines.jobs import pulumi_jobs_chain
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data
from ol_concourse.pipelines.secrets_map import project_secrets_paths
from ol_concourse.pipelines.versions_map import project_version_paths


class CodeLocation(TypedDict):
    """A Dagster code location image built from ol-data-platform."""

    name: str
    module: str | None


def build_dagster_docker_pipeline() -> Pipeline:
    data_platform_branch = "main"

    # Define all code location images based on docker-compose.yaml
    code_locations: list[CodeLocation] = [
        {"name": "data_loading", "module": "data_loading.definitions"},
        {"name": "edxorg", "module": "edxorg.definitions"},
        {"name": "lakehouse", "module": "lakehouse.definitions"},
        {"name": "delivery", "module": "delivery.definitions"},
        {"name": "legacy_openedx", "module": "legacy_openedx.definitions"},
        {"name": "openedx", "module": "openedx.definitions"},
        {
            "name": "ml",
            "module": "ml.definitions",
        },
        {"name": "k8s", "module": None},  # dagster-k8s base image
    ]

    # Trees an image's Dockerfile COPYs from outside its own dg_projects/<name>/
    # directory. These MUST stay in sync with the COPY lines in each Dockerfile:
    # a tree that is copied but not watched produces no new resource version when
    # it changes, so the build never triggers and the image silently freezes at
    # an older commit while the repo looks up to date. data_loading served
    # pre-#2492 ol_dlt code in production for days because of exactly this.
    extra_watched_paths = {
        "data_loading": ["src/ol_dlt/"],
        "openedx": ["src/ol_dlt/"],
        "lakehouse": [
            "src/ol_dbt/",
            "src/ol_dbt_cli/",
            "ingestion/inventory/",
            "contracts/",
        ],
        "k8s": [
            "dg_deployments/reconcile_edxorg_partitions.py",
            "dg_deployments/dagster-k8s/",
        ],
    }

    # Create git resources for each code location with specific path filters
    code_location_repos = {}
    for location in code_locations:
        name = location["name"]
        # dagster-k8s is the base image, not a code location
        if name == "k8s":
            paths = [
                "dg_deployments/Dockerfile.dagster-k8s",
                "packages/ol-orchestrate-lib/",
            ]
        else:
            paths = [
                f"dg_projects/{name}/",
                "packages/ol-orchestrate-lib/",
            ]
        paths.extend(extra_watched_paths.get(name, []))

        code_location_repos[name] = git_repo(
            name=Identifier(f"ol-data-platform-{name}"),
            uri="https://github.com/mitodl/ol-data-platform",
            branch=data_platform_branch,
            paths=paths,
        )

    # Create registry image resources for each code location
    code_location_images = {}
    for location in code_locations:
        location_name = location["name"]
        code_location_images[location_name] = registry_image(
            name=Identifier(f"dagster-{location_name}-image"),
            image_repository=f"mitodl/dagster-{location_name}",
            image_tag=None,
            # While check_every=never, defining tag_regex helps Concourse UI understand
            # resource versions
            tag_regex=r"^[0-9a-f]{4,40}$",  # Git short ref
            sort_by_creation=True,
            ecr_region="us-east-1",
        )

    pulumi_code_branch = "main"
    pulumi_code = git_repo(
        name=Identifier("ol-infrastructure-pulumi"),
        uri="https://github.com/mitodl/ol-infrastructure",
        paths=[
            *PULUMI_WATCHED_PATHS,
            "src/ol_infrastructure/applications/dagster/",
            *project_version_paths("applications/dagster/"),
            *project_secrets_paths("applications/dagster/"),
        ],
        branch=pulumi_code_branch,
    )

    # Create build jobs for each code location
    docker_build_jobs = []
    for location in code_locations:
        build_name = location["name"]
        repo = code_location_repos[build_name]
        image = code_location_images[build_name]

        # Determine if this location needs DBT secrets (lakehouse requires it)
        needs_dbt_secrets = build_name == "lakehouse"
        # ml installs the private mitodl/ads-optimizer repo over SSH in its build
        needs_github_ssh_key = build_name == "ml"

        # dagster-k8s uses a different Dockerfile path
        if build_name == "k8s":
            dockerfile_path = f"{repo.name}/dg_deployments/Dockerfile.dagster-k8s"
        else:
            dockerfile_path = f"{repo.name}/dg_projects/{build_name}/Dockerfile"

        build_params = {
            "CONTEXT": repo.name,
            "DOCKERFILE": dockerfile_path,
        }

        if needs_dbt_secrets:
            build_params.update(
                {
                    "BUILDKIT_SECRETTEXT_dbt_trino_username": "((dbt.trino_username))",
                    "BUILDKIT_SECRETTEXT_dbt_trino_password": "((dbt.trino_password))",
                }
            )

        build_inputs = [Input(name=repo.name)]
        key_steps = []
        if needs_github_ssh_key:
            # oci-build-task's BUILDKIT_SSH takes a key file, not the key text, so a
            # task writes it to an output the build reads. The Dockerfile's
            # --mount=type=ssh uses the default id.
            build_inputs.append(Input(name="github-ssh-key"))
            build_params["BUILDKIT_SSH"] = "default=github-ssh-key/id"
            key_steps.append(
                TaskStep(
                    task=Identifier("write-github-ssh-key"),
                    config=TaskConfig(
                        platform=Platform.linux,
                        outputs=[Output(name="github-ssh-key")],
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
                        params={
                            "GITHUB_SSH_KEY": (
                                "((open_api_clients.odlbot_private_ssh_key))"
                            )
                        },
                        run=Command(
                            path="sh",
                            args=[
                                "-ec",
                                'printf "%s\\n" "$GITHUB_SSH_KEY" > github-ssh-key/id'
                                " && chmod 600 github-ssh-key/id",
                            ],
                        ),
                    ),
                )
            )

        docker_build_job = Job(
            name=f"build-dagster-{build_name}-image",
            plan=[
                GetStep(
                    get=repo.name,
                    trigger=True,
                ),
                *key_steps,
                container_build_task(
                    inputs=build_inputs,
                    build_parameters=build_params,
                    build_args=[],
                ),
                TaskStep(
                    task=Identifier("collect-tags"),
                    config=TaskConfig(
                        platform=Platform.linux,
                        inputs=[Input(name=repo.name)],
                        outputs=[Output(name="tags")],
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
                        run=Command(
                            path="sh",
                            user="root",
                            args=[
                                "-exc",
                                rf"""ls -ltrha;
                                ls -lthra ../;
                                cat ./{repo.name}/.git/describe_ref >> tags/collected_tags;""",  # noqa: E501
                            ],
                        ),
                    ),
                ),
                TaskStep(
                    task=Identifier("ensure-ecr-repository"),
                    config=TaskConfig(
                        platform=Platform.linux,
                        image_resource=AnonymousResource(
                            type="registry-image",
                            source={
                                "repository": dockerhub_ecr_image_uri("amazon/aws-cli"),
                                "tag": "latest",
                                "aws_region": ECR_REGION,
                            },
                        ),
                        params={
                            "REPO_NAME": image.source["repository"],
                            "AWS_PAGER": "cat",
                        },
                        run=Command(
                            path="sh",
                            args=[
                                "-exc",
                                "aws ecr describe-repositories --repository-names ${REPO_NAME} || aws ecr create-repository --repository-name ${REPO_NAME}",  # noqa: E501
                            ],
                        ),
                    ),
                ),
                PutStep(
                    put=image.name,
                    # Only what the push reads, so the ml job's key file stays out of it
                    inputs=["image", "tags"],
                    params={
                        "image": "image/image.tar",
                        "additional_tags": "tags/collected_tags",
                    },
                ),
            ],
        )
        docker_build_jobs.append(docker_build_job)

    # Collect env vars from all code location images for Pulumi
    pulumi_env_vars = {}
    for location in code_locations:
        img_name = location["name"]
        image = code_location_images[img_name]
        env_var_name = f"DAGSTER_{img_name.upper()}_IMAGE_TAG"
        pulumi_env_vars[env_var_name] = f"{image.name}/tag"

    # Get dependencies - trigger Pulumi when all images are built
    pulumi_dependencies = [
        GetStep(
            get=image.name,
            trigger=True,
            passed=[f"build-dagster-{loc_name}-image"],
            params={"skip_download": True},
        )
        for loc_name, image in code_location_images.items()
    ]

    pulumi_fragment = pulumi_jobs_chain(
        pulumi_code,
        refresh_stack=True,
        topology="preview-gated",
        record_deployments=False,
        stack_names=["QA", "Production"],
        auto_deploy_stages=["QA"],
        project_name="ol-infrastructure-dagster-server",
        project_source_path=PULUMI_CODE_PATH.joinpath("applications/dagster/"),
        dependencies=pulumi_dependencies,
        env_vars_from_files=pulumi_env_vars,
    )

    combined_fragment = PipelineFragment(
        resource_types=pulumi_fragment.resource_types,
        resources=[
            *code_location_repos.values(),
            *code_location_images.values(),
            pulumi_code,
            *pulumi_fragment.resources,
        ],
        jobs=[*docker_build_jobs, *pulumi_fragment.jobs],
    )

    return Pipeline(
        resource_types=combined_fragment.resource_types,
        resources=combined_fragment.resources,
        jobs=combined_fragment.jobs,
    )


if __name__ == "__main__":
    output = pipeline_json_with_user_data(
        build_dagster_docker_pipeline(),
        user_data={
            "description": (
                "Builds a Docker image per Dagster code location from "
                "ol-data-platform's `dg_projects/` (data_loading, "
                "edxorg, lakehouse, delivery, legacy_openedx, "
                "openedx, ml, plus the dagster-k8s base image), "
                "pushes each to ECR, then deploys the Dagster server via Pulumi to "
                "QA and Production once every image build has passed."
            ),
            "team": "infrastructure",
            "category": "data-platform",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(output)
    sys.stdout.write(output)
    sys.stdout.writelines(
        ("\n", "fly -t pr-inf sp -p docker-pulumi-dagster -c definition.json")
    )
