# ruff: noqa: PLR0915, PLR0912, C901, E501
# pyright: reportCallIssue=false, reportMissingImports=false
"""Generate Concourse pipeline definitions for simple Pulumi-only deployments.

This template is for applications/services that only need Pulumi infrastructure
deployment across CI, QA, and Production stages without any build steps.
"""

import sys
from pathlib import Path
from typing import Any, Literal

from ol_concourse.lib.containers import container_build_task
from ol_concourse.lib.models.fragment import PipelineFragment
from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Command,
    GetStep,
    Identifier,
    Input,
    Job,
    LoadVarStep,
    Pipeline,
    Platform,
    PutStep,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import git_repo, github_issues, registry_image
from pydantic import BaseModel, Field, model_validator

from ol_concourse.pipelines.constants import (
    ECR_REGION,
    GH_ISSUES_DEFAULT_REPOSITORY,
    GH_ISSUES_ENTERPRISE_POLL_FREQUENCY,
    PULUMI_CODE_PATH,
    PULUMI_WATCHED_PATHS,
    dockerhub_ecr_image_uri,
)
from ol_concourse.pipelines.jobs import pulumi_jobs_chain
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data
from ol_concourse.pipelines.secrets_map import project_secrets_paths
from ol_concourse.pipelines.versions_map import project_version_paths


class DockerImageConfig(BaseModel):
    """Configuration for a Docker image input.

    Attributes:
        image_repository: Docker image repository. Use
            :func:`~ol_concourse.pipelines.constants.dockerhub_ecr_image_uri` to
            route Docker Hub images through the ECR pull-through cache.
        image_tag: Optional tag to watch (default: "latest").
        ecr_region: Set to ECR_REGION to pull via ECR pull-through cache.
        username: Optional Docker registry username.
        password: Optional Docker registry password.
        env_var_for_digest: Optional environment variable name to pass digest to Pulumi.
        env_var_for_tag: Optional environment variable name to pass tag to Pulumi.
    """

    image_repository: str
    image_tag: str | None = "latest"
    ecr_region: str | None = None
    username: str | None = None
    password: str | None = None
    env_var_for_digest: str | None = None
    env_var_for_tag: str | None = None


class BuildConfig(BaseModel):
    """Configuration for building and pushing this app's own Docker image.

    Set alongside ``docker_image`` for apps that are not just deploy-only
    Pulumi projects but also need their own image built from a Dockerfile
    inside ``pulumi_project_path`` and pushed to the repository ``docker_image``
    watches. The resulting build job runs ahead of the Pulumi deploy chain,
    and the deploy chain's docker_image GetStep only triggers off images
    built by that job (via ``passed``), not just any push to the same repo.

    Attributes:
        dockerfile_path: Path to the Dockerfile, relative to the app's
                        checked-out source root (default: "./Dockerfile").
        build_target: Optional Dockerfile build target/stage.
    """

    dockerfile_path: str = "./Dockerfile"
    build_target: str | None = None


class SimplePulumiParams(BaseModel):
    """Parameters for simple Pulumi-only pipeline.

    Attributes:
        app_name: The name of the application/service.
        pulumi_project_path: Path to Pulumi project relative to src/ol_infrastructure/.
        pulumi_project_name: Name of the Pulumi project (e.g. "ol-application-tika").
        stack_prefix: Short deployment-scope discriminator that appears before the
                      stage in the stack name (e.g. "mitlearn" for qdrant-cloud →
                      stack name "mitlearn.QA", "operations" for vector-log-proxy →
                      "operations.QA"). Leave empty for single-tenant projects whose
                      stack names are just the stage (e.g. "QA", "Production").
                      Not used when deployment_groups is set.
        stages: List of deployment stages (default: ["CI", "QA", "Production"]).
        deployment_groups: List of deployment group names for multi-group deployments
                          (e.g. ["mitx", "mitxonline", "xpro"] for mongodb_atlas).
                          If specified, auto_discover_stacks will be used.
        auto_discover_stacks: If True, automatically discover stacks from repo
                             (default: False unless deployment_groups is set).
        additional_watched_paths: Additional paths to watch beyond
                          PULUMI_WATCHED_PATHS and the project's own directory.
                          Do NOT list src/bridge/secrets paths here -- those come
                          from `secrets_map.PROJECT_SECRETS`, which is what keeps
                          one app's secret change from re-triggering every
                          Pulumi pipeline.
        branch: Git branch to watch (default: "main").
        docker_image: Optional Docker image configuration for apps that depend on
                     external Docker images, or (with ``build`` set) their own image.
        build: Optional build configuration. When set, requires ``docker_image``
              to also be set -- the build job pushes to the repository
              ``docker_image`` watches.
        prior_stage_stack: Short stack name of the preceding stage that runs in a
                          different Concourse environment (e.g. "lakehouse.QA" when
                          this pipeline only runs the Production stage in prod
                          Concourse). When set, a GitHub issues trigger resource is
                          added so this pipeline gates on the prior stage's deployment
                          issue being closed, preserving the same promotion workflow
                          used within a single chained pipeline.
        refresh_stack: Whether the Pulumi deploy jobs run `pulumi refresh` before
                      `up`. Defaults to True. Set False for apps whose Pulumi code
                      provisions Fastly resources while the Fastly API token is
                      being rotated -- refresh calls the Fastly API with the old
                      token and fails the whole job.
        topology: "deploy-chained" (default) auto-deploys each stage on code
                 change, gated only by the previous stage's promotion issue.
                 "preview-gated" instead gates every stage on a `pulumi preview`
                 of itself: a gate issue opens with that stage's diff, and only
                 closing it triggers the `pulumi up`. Use for apps whose changes
                 are too high-blast-radius to auto-apply, e.g. org-wide GitHub
                 management.
        auto_deploy_stages: Only used with topology="preview-gated". Stages
                           listed here keep today's auto-deploy-on-change
                           behavior instead of being gated. Typically ["CI"].
        record_deployments: Only used with topology="preview-gated". Whether
                           each deploy posts a "... deployed." GitHub issue as
                           an audit record. Defaults to False -- under
                           preview-gated the gate issue is what authorises the
                           deploy, so the record issue is pure noise unless a
                           pipeline specifically wants an audit trail. Must be
                           True on a pipeline whose stack another entry names
                           as its prior_stage_stack: that record issue is the
                           cross-environment trigger.
        description: One or two sentences on what this app is and what the
                     pipeline deploys. Rendered as the pipeline's info-page
                     description once concourse/concourse#9661 ships in a
                     release -- see
                     ol_concourse.pipelines.pipeline_output.pipeline_json_with_user_data.
        category: Dashboard cluster from docs/plans/
                 concourse-dashboard-reorganization.md §3.
    """

    app_name: str
    pulumi_project_path: str
    pulumi_project_name: str
    stack_prefix: str = ""
    stages: list[str] = ["CI", "QA", "Production"]
    deployment_groups: list[str] | None = None
    auto_discover_stacks: bool = False
    additional_watched_paths: list[str] = []
    branch: str = "main"
    docker_image: DockerImageConfig | None = None
    build: BuildConfig | None = None
    prior_stage_stack: str | None = None
    refresh_stack: bool = True
    topology: Literal["deploy-chained", "preview-gated"] = "deploy-chained"
    auto_deploy_stages: list[str] | None = None
    record_deployments: bool = False
    description: str = Field(
        description=(
            "Rendered as the pipeline's info-page description once "
            "concourse/concourse#9661 ships in a release -- see "
            "ol_concourse.pipelines.pipeline_output.pipeline_json_with_user_data."
        )
    )
    category: Literal[
        "meta", "core-platform", "data-platform", "open-edx", "applications"
    ] = Field(
        description=(
            "Dashboard cluster from docs/plans/"
            "concourse-dashboard-reorganization.md §3."
        )
    )

    @model_validator(mode="before")
    @classmethod
    def set_defaults(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Set default values for optional fields."""
        # Auto-enable stack discovery if deployment_groups is specified
        if data.get("deployment_groups") and not data.get("auto_discover_stacks"):
            data["auto_discover_stacks"] = True
        return data

    @model_validator(mode="after")
    def validate_build_requires_docker_image(self) -> "SimplePulumiParams":
        """Enforce that build is only set alongside docker_image."""
        if self.build and not self.docker_image:
            msg = (
                f"{self.app_name}: build requires docker_image to also be set "
                "-- the build job pushes to the repository docker_image watches."
            )
            raise ValueError(msg)
        return self


def discover_pulumi_stacks(
    project_path: Path, deployment_groups: list[str] | None = None
) -> dict[str, list[str]] | list[str]:
    """Discover Pulumi stacks from the filesystem.

    Args:
        project_path: Path to the Pulumi project directory.
        deployment_groups: Optional list of deployment groups to discover.

    Returns:
        If deployment_groups is specified: Dict mapping group names to list of
        stack names for that group (sorted by stage: CI → QA → Production).
        If deployment_groups is None: List of stack names sorted by stage.
    """
    stack_files = list(project_path.glob("Pulumi.*.yaml"))

    stacks = []
    for stack_file in stack_files:
        # Extract stack name from filename: Pulumi.{stack_name}.yaml
        stack_name = stack_file.stem.replace("Pulumi.", "")
        stacks.append(stack_name)

    # Stage priority for sorting
    stage_priority = {"CI": 0, "QA": 1, "Production": 2}

    def get_stage_priority(stack_name: str) -> int:
        """Extract stage from stack name and return priority."""
        for stage, priority in stage_priority.items():
            if stack_name == stage or stack_name.endswith(f".{stage}"):
                return priority
        return 999  # Unknown stages go last

    # If deployment groups specified, return grouped dict
    if deployment_groups:
        grouped_stacks: dict[str, list[str]] = {}
        for group in deployment_groups:
            group_stacks = [stack for stack in stacks if stack.startswith(f"{group}.")]
            # Sort by stage priority within group
            group_stacks.sort(key=get_stage_priority)
            if group_stacks:
                grouped_stacks[group] = group_stacks
        return grouped_stacks
    else:
        # No deployment groups - return simple list sorted by stage
        stacks.sort(key=get_stage_priority)
        return stacks


def _ensure_ecr_repository_step(ecr_registry_image_resource: Any) -> TaskStep:
    """Return the 'create the ECR repo if it does not exist yet' step."""
    return TaskStep(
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
                "REPO_NAME": ecr_registry_image_resource.source["repository"],
                "AWS_PAGER": "cat",
            },
            run=Command(
                path="sh",
                args=[
                    "-exc",
                    "aws ecr describe-repositories --repository-names ${REPO_NAME} || aws ecr create-repository --repository-name ${REPO_NAME}",
                ],
            ),
        ),
    )


def _build_docker_image_job(
    app_name: str,
    build_source: Any,
    docker_image_resource: Any,
    build_config: BuildConfig,
    pulumi_project_path: str,
) -> Job:
    """Generate a job that builds this app's own image and pushes it to ECR.

    Runs ahead of the Pulumi deploy chain; the deploy chain's docker_image
    GetStep gates on this job via `passed` so it only redeploys images this
    pipeline itself built, not an arbitrary push to the same ECR repository.

    ``build_source`` is a git resource scoped to just this app's own
    subdirectory (and its secrets), separate from the broader ``pulumi_code``
    resource the deploy chain watches -- so an unrelated shared-lib change
    (or another app's secrets changing) doesn't trigger a redundant rebuild
    and push of this app's image.
    """
    job_name = f"build-{app_name}-image"
    additional_build_params = {}
    if build_config.build_target:
        additional_build_params = {"TARGET": build_config.build_target}

    # build_source checks out the whole repo, so CONTEXT/DOCKERFILE must be
    # scoped to the app's own subdirectory -- otherwise oci-build-task
    # happily builds the unrelated Dockerfile at the repo root instead.
    app_source_dir = (
        f"{build_source.name}/{PULUMI_CODE_PATH.joinpath(pulumi_project_path)}"
    )

    plan = [
        GetStep(get=build_source.name, trigger=True),
        LoadVarStep(
            load_var="git_ref",
            file=f"{build_source.name}/.git/ref",
            reveal=True,
        ),
        container_build_task(
            inputs=[Input(name=build_source.name)],
            build_parameters={
                "CONTEXT": app_source_dir,
                "DOCKERFILE": str(Path(app_source_dir) / build_config.dockerfile_path),
                "BUILD_ARG_GIT_REF": "((.:git_ref))",
                "PROGRESS": "plain",
                **additional_build_params,
            },
            build_args=[],
        ),
        _ensure_ecr_repository_step(docker_image_resource),
        PutStep(
            put=docker_image_resource.name,
            params={
                "image": "image/image.tar",
                "additional_tags": f"./{build_source.name}/.git/short_ref",
            },
        ),
    ]
    return Job(name=Identifier(job_name), build_log_retention={"builds": 10}, plan=plan)


pipeline_params: dict[str, SimplePulumiParams] = {
    "airbyte": SimplePulumiParams(
        app_name="airbyte",
        pulumi_project_path="applications/airbyte/",
        pulumi_project_name="ol-application-airbyte",
        description=(
            "Deploys Airbyte, the data-integration/ELT platform used to sync "
            "source systems into the data warehouse, via Pulumi."
        ),
        category="data-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "celery-monitoring": SimplePulumiParams(
        app_name="celery-monitoring",
        pulumi_project_path="applications/celery_monitoring/",
        pulumi_project_name="ol-application-celery-monitoring",
        docker_image=DockerImageConfig(
            image_repository=dockerhub_ecr_image_uri("kodhive/leek"),
            image_tag="0.7.5",  # Must match LEEK_VERSION in bridge.lib.versions
            ecr_region=ECR_REGION,
        ),
        description=(
            "Deploys Leek, the Celery task-queue monitoring dashboard, via Pulumi."
        ),
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "clickhouse": SimplePulumiParams(
        app_name="clickhouse",
        pulumi_project_path="applications/clickhouse/",
        pulumi_project_name="ol-application-clickhouse",
        description="Deploys the ClickHouse analytics database cluster via Pulumi.",
        category="data-platform",
        stages=["CI", "QA", "Production"],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
        # CLICKHOUSE_TERMINATION_GRACE_SECONDS, shared with grafana-alerting.
        additional_watched_paths=["src/bridge/lib/magic_numbers.py"],
    ),
    "data_warehouse": SimplePulumiParams(
        app_name="data_warehouse",
        pulumi_project_path="infrastructure/aws/data_warehouse/",
        pulumi_project_name="ol-infrastructure-data-warehouse",
        description="Provisions the AWS data warehouse infrastructure via Pulumi.",
        category="data-platform",
        stages=["CI", "QA", "Production"],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "digital-credentials": SimplePulumiParams(
        app_name="digital-credentials",
        pulumi_project_path="applications/digital_credentials/",
        pulumi_project_name="ol-application-digital-credentials",
        description="Deploys the Digital Credentials application via Pulumi.",
        category="applications",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "fastly-redirector": SimplePulumiParams(
        app_name="fastly-redirector",
        pulumi_project_path="applications/fastly_redirector/",
        pulumi_project_name="ol-application-fastly-redirector",
        description=(
            "Deploys the Fastly Redirector app, which manages Fastly "
            "URL-redirect rules, via Pulumi."
        ),
        category="core-platform",
        refresh_stack=False,
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "gcp": SimplePulumiParams(
        app_name="gcp",
        pulumi_project_path="infrastructure/gcp/",
        pulumi_project_name="ol-infrastructure-gcp",
        description=(
            "Manages GCP service-account credentials consolidated under the "
            "mitol01 project via Pulumi; gated on preview since adopted "
            "resources are live credentials with external consumers."
        ),
        category="core-platform",
        # One stack: mitol01 is the consolidation target for the whole estate,
        # and the tier a credential serves is carried in its own name rather
        # than in a stack boundary. See infrastructure/gcp/README.md.
        stages=["Production"],
        # Gated rather than deploy-chained. Every resource here is a live
        # credential with consumers outside GCP, and adopted ones are
        # protected precisely so a surprising diff stops rather than applies.
        topology="preview-gated",
    ),
    "github-organization": SimplePulumiParams(
        app_name="github-organization",
        pulumi_project_path="saas/github/organization/",
        pulumi_project_name="ol-saas-github-organization",
        description=(
            "Deploys org-wide GitHub settings (teams, membership, org policy) "
            "via Pulumi, gated on a reviewed preview."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
    ),
    "github-repositories": SimplePulumiParams(
        app_name="github-repositories",
        pulumi_project_path="saas/github/repositories/",
        pulumi_project_name="ol-saas-github-repositories",
        description=(
            "Deploys per-repository GitHub settings and branch-protection "
            "rulesets via Pulumi, including the release bot's required-checks "
            "bypass for every app in bridge.settings.apps on the release workflow."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
        # rulesets.py grants the release bot its required-checks bypass on the
        # repo of every app in bridge.settings.apps that sets
        # release_resource_workflow, so adding, removing or flipping an app
        # there has to re-run this stack. The registry is outside
        # PULUMI_WATCHED_PATHS and this project's path.
        additional_watched_paths=["src/bridge/settings/apps.py"],
    ),
    "grafana-alerting": SimplePulumiParams(
        app_name="grafana-alerting",
        pulumi_project_path="infrastructure/grafana_alerting/",
        pulumi_project_name="ol-infrastructure-grafana-alerting",
        description="Deploys Grafana alerting rules and contact points via Pulumi.",
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
        # CLICKHOUSE_TERMINATION_GRACE_SECONDS sets a ClickHouse alert threshold.
        additional_watched_paths=["src/bridge/lib/magic_numbers.py"],
    ),
    "gravitino": SimplePulumiParams(
        app_name="gravitino",
        pulumi_project_path="applications/gravitino/",
        pulumi_project_name="ol-application-gravitino",
        description=(
            "Deploys Apache Gravitino, the data lake's Iceberg REST catalog, "
            "via Pulumi."
        ),
        category="data-platform",
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "hindsight": SimplePulumiParams(
        app_name="hindsight",
        pulumi_project_path="applications/hindsight/",
        pulumi_project_name="ol-application-hindsight",
        description=(
            "Deploys Hindsight, the shared learner and general memory service, "
            "with its embeddings server, via Pulumi."
        ),
        category="core-platform",
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "jupyterhub-data": SimplePulumiParams(
        app_name="jupyterhub-data",
        pulumi_project_path="applications/jupyterhub_data/",
        pulumi_project_name="ol-application-jupyterhub-data",
        description=(
            "Deploys the data team's JupyterHub instance via Pulumi (distinct "
            "from the course-authoring JupyterHub image pipeline)."
        ),
        category="data-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "label-studio": SimplePulumiParams(
        app_name="label-studio",
        pulumi_project_path="applications/label_studio/",
        pulumi_project_name="ol-application-label-studio",
        description=(
            "Deploys Label Studio Community, the annotation tool for the "
            "courseware gold set, via Pulumi."
        ),
        category="data-platform",
        stages=["QA"],
        topology="preview-gated",
    ),
    "marimo-data": SimplePulumiParams(
        app_name="marimo-data",
        pulumi_project_path="applications/marimo_data/",
        pulumi_project_name="ol-application-marimo-data",
        description="Deploys the data team's marimo notebook service via Pulumi.",
        category="data-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "mongodb-atlas": SimplePulumiParams(
        app_name="mongodb-atlas",
        pulumi_project_path="infrastructure/mongodb_atlas/",
        pulumi_project_name="ol-infrastructure-mongodb-atlas",
        description=(
            "Provisions MongoDB Atlas clusters for the mitx, mitx-staging, "
            "mitxonline, and xpro deployment groups via Pulumi, each running "
            "its own parallel CI to QA to Production chain."
        ),
        category="data-platform",
        deployment_groups=["mitx", "mitx-staging", "mitxonline", "xpro"],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "ocw-site": SimplePulumiParams(
        app_name="ocw-site",
        pulumi_project_path="applications/ocw_site/",
        pulumi_project_name="ol-application-ocw-site",
        description="Deploys the OCW (OpenCourseWare) site infrastructure via Pulumi.",
        category="applications",
        stages=["QA", "Production"],
        refresh_stack=False,
        topology="preview-gated",
    ),
    "open-discussions": SimplePulumiParams(
        app_name="open-discussions",
        pulumi_project_path="applications/open_discussions/",
        pulumi_project_name="ol-application-open-discussions",
        description="Deploys the Open Discussions application via Pulumi.",
        category="applications",
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "open-metadata": SimplePulumiParams(
        app_name="open-metadata",
        pulumi_project_path="applications/open_metadata/",
        pulumi_project_name="ol-application-open-metadata",
        description="Deploys the OpenMetadata data-catalog application via Pulumi.",
        category="data-platform",
        # initialAdmins names the provisioner's service account.
        additional_watched_paths=[
            "src/ol_infrastructure/substructure/keycloak/openmetadata_provisioner.py"
        ],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "open-metadata-substructure": SimplePulumiParams(
        app_name="open-metadata-substructure",
        pulumi_project_path="substructure/open_metadata/",
        pulumi_project_name="ol-substructure-open-metadata",
        description=(
            "Deploys the substructure (database, networking, IAM) that "
            "OpenMetadata runs on, via Pulumi."
        ),
        category="data-platform",
        additional_watched_paths=[
            "src/ol_infrastructure/providers/",
            "src/ol_infrastructure/substructure/keycloak/openmetadata_provisioner.py",
            "src/ol_infrastructure/substructure/keycloak/ol_data_platform.py",
            # The paths and headers the ingestion sends to the two gateway routes.
            "src/ol_infrastructure/applications/airbyte/openmetadata_gateway.py",
            "src/ol_infrastructure/applications/dagster/openmetadata_gateway.py",
        ],
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "opensearch": SimplePulumiParams(
        app_name="opensearch",
        pulumi_project_path="infrastructure/aws/opensearch/",
        pulumi_project_name="ol-infrastructure-opensearch",
        description=(
            "Provisions OpenSearch domains for the apps, celery_monitoring, "
            "mitlearn, mitx, mitx-staging, mitxonline, open, open_metadata, "
            "and xpro deployment groups via Pulumi, each running its own "
            "parallel chain through whichever of CI, QA, and Production it has."
        ),
        category="data-platform",
        deployment_groups=[
            "apps",
            "celery_monitoring",
            "mitlearn",
            "mitx",
            "mitx-staging",
            "mitxonline",
            "open",
            "open_metadata",
            "xpro",
        ],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "opik": SimplePulumiParams(
        app_name="opik",
        pulumi_project_path="applications/opik/",
        pulumi_project_name="ol-application-opik",
        description=(
            "Deploys Opik, the LLM tracing/evaluation observability platform, "
            "via Pulumi."
        ),
        category="core-platform",
        stages=["CI", "QA", "Production"],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "paypal-adapter": SimplePulumiParams(
        app_name="paypal-adapter",
        pulumi_project_path="applications/paypal_adapter/",
        pulumi_project_name="ol-application-paypal-adapter",
        description=(
            "Deploys the Stripe-written PayPal adapter that brokers PayPal "
            "payments for Stripe Checkout via Pulumi. No CI stage: each stack "
            "needs its own custom payment method in a Stripe account we do not "
            "control. Both stages are preview-gated because the adapter is in "
            "the payment path and the first deploys run before real "
            "credentials exist."
        ),
        category="applications",
        stages=["QA", "Production"],
        topology="preview-gated",
        auto_deploy_stages=[],
    ),
    "qdrant-cloud": SimplePulumiParams(
        app_name="qdrant-cloud",
        pulumi_project_path="infrastructure/qdrant_cloud/",
        pulumi_project_name="ol-infrastructure-qdrant-cloud",
        description="Provisions the Qdrant Cloud vector database used by MIT Learn via Pulumi.",
        category="data-platform",
        stack_prefix="mitlearn",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "rootly": SimplePulumiParams(
        app_name="rootly",
        pulumi_project_path="saas/rootly/",
        pulumi_project_name="ol-saas-rootly",
        description=(
            "Manages Rootly incident-management configuration (~160 API-backed "
            "resources: schedules, escalation policies, alert routing) via "
            "Pulumi."
        ),
        category="core-platform",
        additional_watched_paths=["sdks/rootly/"],
        stages=["default"],
        topology="preview-gated",
        # The stack manages ~160 Rootly-API-backed resources. `pulumi refresh`
        # fans out GETs for all of them at once, which blows past Rootly's
        # per-account rate/concurrency limits and fails every read with an
        # empty error message before `up` even runs. Same failure mode as
        # the Sentry stack above; skipping refresh avoids the burst and lets
        # `up` still diff/apply whatever actually changed.
        refresh_stack=False,
    ),
    "sentry": SimplePulumiParams(
        app_name="sentry",
        pulumi_project_path="infrastructure/sentry/",
        pulumi_project_name="ol-infrastructure-sentry",
        description=(
            "Manages Sentry project configuration (~350 API-backed "
            "resources: code mappings, dashboards). Single `default` stack, "
            "preview-gated. Skips `pulumi refresh` for the same reason as "
            "Rootly: refreshing fans out a GET per resource and 429s against "
            "Sentry's per-org rate limit before `up` runs."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
        # The stack manages ~350 Sentry-API-backed resources (code mappings,
        # dashboards). `pulumi refresh` fans out GETs for all of them at once,
        # which blows past Sentry's per-org rate/concurrency limits (429s) and
        # fails the deploy before `up` even runs. Skipping refresh avoids that
        # burst; `up` still diffs/applies whatever it actually changes.
        refresh_stack=False,
    ),
    "starrocks": SimplePulumiParams(
        app_name="starrocks",
        pulumi_project_path="applications/starrocks/",
        pulumi_project_name="ol-application-starrocks",
        deployment_groups=[
            "lakehouse",
        ],
        description="Deploys the StarRocks lakehouse query engine via Pulumi.",
        category="data-platform",
        stages=["CI", "QA", "Production"],
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    # The substructure stack makes direct TCP connections to the StarRocks NLB, which
    # is internal to the data VPC.  Each ops VPC is only peered with its same-env data
    # VPC, so each stage must run on the Concourse instance living in that same env.
    # See starrocks-substructure-{qa,ci} below for the QA/CI-Concourse entries.
    "starrocks-substructure": SimplePulumiParams(
        app_name="starrocks_substructure",
        pulumi_project_path="substructure/starrocks/",
        pulumi_project_name="ol-substructure-starrocks",
        deployment_groups=[
            "lakehouse",
        ],
        description=(
            "Deploys the StarRocks substructure (networking, NLB) for "
            "Production via Pulumi, from the prod Concourse instance since it "
            "makes direct TCP connections to the data VPC's internal NLB."
        ),
        category="data-platform",
        stages=["Production"],
        prior_stage_stack="lakehouse.QA",
        topology="preview-gated",
    ),
    "starrocks-substructure-qa": SimplePulumiParams(
        app_name="starrocks_substructure",
        pulumi_project_path="substructure/starrocks/",
        pulumi_project_name="ol-substructure-starrocks",
        deployment_groups=[
            "lakehouse",
        ],
        description=(
            "Deploys the StarRocks substructure for QA via Pulumi, from the "
            "QA Concourse instance since each stage must run on the instance "
            "peered with its same-env data VPC."
        ),
        category="data-platform",
        stages=["QA"],
        topology="preview-gated",
        # starrocks-substructure (prod Concourse) triggers on this pipeline's
        # "lakehouse.QA deployed." issue being closed.
        record_deployments=True,
    ),
    "starrocks-substructure-ci": SimplePulumiParams(
        app_name="starrocks_substructure",
        pulumi_project_path="substructure/starrocks/",
        pulumi_project_name="ol-substructure-starrocks",
        deployment_groups=[
            "lakehouse",
        ],
        description=(
            "Deploys the StarRocks substructure for CI via Pulumi, from the "
            "CI Concourse instance -- same reasoning as "
            "starrocks-substructure-qa, for the CI-env data VPC."
        ),
        category="data-platform",
        stages=["CI"],
    ),
    "tika": SimplePulumiParams(
        app_name="tika",
        pulumi_project_path="applications/tika/",
        pulumi_project_name="ol-application-tika",
        description="Deploys Apache Tika (document text/metadata extraction) via Pulumi.",
        category="data-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "tika-platform": SimplePulumiParams(
        app_name="tika-platform",
        pulumi_project_path="applications/tika/",
        pulumi_project_name="ol-application-tika",
        description=(
            "Deploys the data platform's Apache Tika in the data EKS cluster via "
            "Pulumi."
        ),
        category="data-platform",
        stack_prefix="platform",
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "toolhive-apps": SimplePulumiParams(
        app_name="toolhive-apps",
        pulumi_project_path="applications/toolhive_apps/",
        pulumi_project_name="ol-application-toolhive-apps",
        description="Deploys ToolHive-managed MCP servers for application tooling via Pulumi.",
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "toolhive-data": SimplePulumiParams(
        app_name="toolhive-data",
        pulumi_project_path="applications/toolhive_data/",
        pulumi_project_name="ol-application-toolhive-data",
        description=(
            "Deploys the ToolHive MCP server registry for data-team tools via Pulumi."
        ),
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "toolhive-operator": SimplePulumiParams(
        app_name="toolhive-operator",
        pulumi_project_path="applications/toolhive_operator/",
        pulumi_project_name="ol-application-toolhive-operator",
        description=(
            "Deploys the ToolHive Kubernetes operator (manages MCP server "
            "workloads cluster-wide) via Pulumi."
        ),
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "toolhive-swe": SimplePulumiParams(
        app_name="toolhive-swe",
        pulumi_project_path="applications/toolhive_swe/",
        pulumi_project_name="ol-application-toolhive-swe",
        description=(
            "Deploys the ToolHive MCP server registry for the SWE/"
            "agent-tooling team via Pulumi."
        ),
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    # NOTE: omnigraph and witan are deliberately NOT simple_pulumi (deploy-only)
    # apps. Each builds a container image from a foreign repo (agent-kit) and
    # the deploy must gate on that build, so each has a dedicated build+deploy
    # pipeline: src/ol_concourse/pipelines/infrastructure/{omnigraph,witan}/.
    "vector-log-proxy": SimplePulumiParams(
        app_name="vector-log-proxy",
        pulumi_project_path="infrastructure/vector_log_proxy/",
        pulumi_project_name="ol-infrastructure-vector-log-proxy",
        description="Deploys Vector Log Proxy, which forwards logs into the observability pipeline, via Pulumi.",
        category="core-platform",
        stack_prefix="operations",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "observability-archive": SimplePulumiParams(
        app_name="observability-archive",
        pulumi_project_path="applications/observability_archive/",
        pulumi_project_name="ol-application-observability-archive",
        description=(
            "Deploys the self-hosted Loki/Mimir telemetry archive (ADR-0014) on the "
            "operations EKS cluster via Pulumi."
        ),
        category="core-platform",
        topology="preview-gated",
        stages=["QA", "Production"],
    ),
    "aws-ecr": SimplePulumiParams(
        app_name="aws-ecr",
        pulumi_project_path="infrastructure/aws/ecr/",
        pulumi_project_name="ol-infrastructure-ecr",
        description=(
            "Deploys the shared ECR repositories and lifecycle policy via Pulumi."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
    ),
    "aws-sftp": SimplePulumiParams(
        app_name="aws-sftp",
        pulumi_project_path="infrastructure/aws/sftp_servers/",
        pulumi_project_name="ol-infrastructure-aws-sftp",
        description=(
            "Deploys the AWS Transfer Family SFTP server(s) for a single "
            "partner integration, via Pulumi. QA/Production only -- no CI "
            "stack exists for this project."
        ),
        category="core-platform",
        # No CI stack exists for this project (`pulumi stack ls` shows only
        # QA and Production) -- a single-partner SFTP integration that's
        # barely changed in a year never needed one. The default CI stage
        # was failing every run with StackNotFoundError.
        stages=["QA", "Production"],
        topology="preview-gated",
    ),
    "b2b-partners-storage": SimplePulumiParams(
        app_name="b2b-partners-storage",
        pulumi_project_path="applications/b2b_partners_storage/",
        pulumi_project_name="ol-application-b2b-partners-storage",
        description="Deploys B2B partner file-storage infrastructure via Pulumi.",
        category="applications",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "mailgun": SimplePulumiParams(
        app_name="mailgun",
        pulumi_project_path="applications/mailgun/",
        pulumi_project_name="ol-application-mailgun",
        description="Deploys Mailgun domain/routing configuration via Pulumi.",
        category="core-platform",
        topology="preview-gated",
        auto_deploy_stages=["CI"],
    ),
    "monitoring": SimplePulumiParams(
        app_name="monitoring",
        pulumi_project_path="infrastructure/monitoring/",
        pulumi_project_name="ol-infrastructure-monitoring",
        description=(
            "Deploys shared monitoring infrastructure (Grafana/Prometheus "
            "config not owned by a more specific pipeline) via Pulumi."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
    ),
    "starburst": SimplePulumiParams(
        app_name="starburst",
        pulumi_project_path="applications/starburst/",
        pulumi_project_name="ol-application-starburst",
        description=(
            "Deploys the Starburst (Trino) federated-query engine via Pulumi."
        ),
        category="data-platform",
        stages=["Production"],
        topology="preview-gated",
    ),
    "xpro-partner-dns": SimplePulumiParams(
        app_name="xpro-partner-dns",
        pulumi_project_path="substructure/xpro_partner_dns/",
        pulumi_project_name="ol-substructure-xpro-partner-dns",
        description="Deploys DNS records for xPro partner-facing domains via Pulumi.",
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
    ),
    "release-bot": SimplePulumiParams(
        app_name="release-bot",
        pulumi_project_path="applications/release_bot/",
        pulumi_project_name="ol-infrastructure-release-bot",
        description=(
            "Builds and deploys the release bot (the Slack-driven "
            "deploy-promotion tool that also powers the nine "
            "release_bot-referenced pipeline slash commands) via Pulumi. "
            "Watches bridge/settings/apps.py so an app's channel or "
            "workflow-flag change redeploys it."
        ),
        category="core-platform",
        stages=["default"],
        topology="preview-gated",
        # __main__.py builds REPOS_CONFIG out of bridge.settings.apps, so an
        # edit there (an app's channel, or the release_resource_workflow flag
        # that migrates it) has to redeploy the bot. Nothing else watched here
        # covers it: the registry is outside PULUMI_WATCHED_PATHS and outside
        # this app's own project path.
        #
        # This also re-triggers the image build, which does not need it -- the
        # Dockerfile copies only release_bot/*.py, so the registry is not in
        # the image. Accepted rather than adding a deploy-only path list for
        # one app: the cost is one redundant build per registry edit, and the
        # deploy that follows was going to happen anyway.
        #
        # The same goes for the security fix owners job's repo list and
        # non-developer logins, which __main__.py passes in as env vars; the
        # latter include team_members.DEVOPS.
        additional_watched_paths=[
            "src/bridge/settings/apps.py",
            "src/bridge/settings/security_fix_owners.py",
            "src/bridge/settings/github/team_members.py",
        ],
        # __main__.py is a singleton (stack "default") and always creates the
        # ECR repository named "release-bot-production" regardless of stage.
        docker_image=DockerImageConfig(
            image_repository="release-bot-production",
            ecr_region=ECR_REGION,
            env_var_for_digest="RELEASE_BOT_DOCKER_SHA",
        ),
        build=BuildConfig(dockerfile_path="./Dockerfile"),
    ),
    "vuln-scanner": SimplePulumiParams(
        app_name="vuln-scanner",
        pulumi_project_path="applications/vuln_scanner/",
        pulumi_project_name="ol-application-vuln-scanner",
        description=(
            "Deploys the vulnerability scanner (ZAP + Nuclei DAST) that scans "
            "MIT Learn's QA endpoint, via Pulumi. Preview-gated since it runs "
            "active attack payloads with S3-write/Security-Hub credentials."
        ),
        category="core-platform",
        # Only Pulumi.QA.yaml exists -- this scans MIT Learn's QA endpoint
        # specifically, deliberately not Production (see __main__.py's
        # module docstring).
        stages=["QA"],
        # Same reasoning as release-bot: don't auto-deploy a tool that runs
        # active attack payloads and holds real S3-write/Security-Hub
        # credentials on every push -- gate it on a reviewed preview instead.
        topology="preview-gated",
        # The reporter image's Dockerfile lives in a `reporter/` subdirectory
        # of pulumi_project_path, not at its root like release-bot's --
        # dockerfile_path is relative to pulumi_project_path (this job's
        # build CONTEXT), so the Dockerfile's own COPY sources are
        # `reporter/...`, not bare filenames.
        docker_image=DockerImageConfig(
            image_repository="vuln-scanner-reporter",
            ecr_region=ECR_REGION,
            env_var_for_digest="VULN_SCANNER_REPORTER_DOCKER_SHA",
        ),
        build=BuildConfig(dockerfile_path="./reporter/Dockerfile"),
    ),
}


def _stack_names(params: SimplePulumiParams) -> set[str]:
    """Return the stack names a pipeline deploys, without reading the filesystem."""
    scopes = params.deployment_groups or (
        [params.stack_prefix] if params.stack_prefix else [""]
    )
    return {
        f"{scope}.{stage}" if scope else stage
        for scope in scopes
        for stage in params.stages
    }


def _validate_prior_stage_producers(params_map: dict[str, SimplePulumiParams]) -> None:
    """Fail if a prior_stage_stack has no pipeline posting its "deployed." issue.

    The consuming pipeline only triggers once that issue is closed, so a missing
    producer leaves its first stage with nothing to trigger on and no error.
    """
    for name, consumer in params_map.items():
        if not consumer.prior_stage_stack:
            continue
        producers = [
            producer_name
            for producer_name, producer in params_map.items()
            if producer.pulumi_project_name == consumer.pulumi_project_name
            and consumer.prior_stage_stack in _stack_names(producer)
            and (producer.topology == "deploy-chained" or producer.record_deployments)
        ]
        if not producers:
            msg = (
                f"{name}: prior_stage_stack {consumer.prior_stage_stack} has no "
                f"{consumer.pulumi_project_name} pipeline posting its "
                '"deployed." issue; set record_deployments=True on the '
                "pipeline that deploys that stack."
            )
            raise ValueError(msg)


_validate_prior_stage_producers(pipeline_params)


def build_simple_pulumi_pipeline(app_name: str) -> Pipeline:
    """Generate a simple Pulumi-only pipeline for a given application.

    Args:
        app_name: The name of the application to generate a pipeline for.

    Returns:
        A complete Concourse Pipeline object.

    Raises:
        ValueError: If app_name is not found in pipeline_params.
    """
    if app_name not in pipeline_params:
        msg = (
            f"Application '{app_name}' not found in pipeline_params. "
            f"Available apps: {', '.join(pipeline_params.keys())}"
        )
        raise ValueError(msg)

    params = pipeline_params[app_name]

    # Define git resource for Pulumi code
    pulumi_code = git_repo(
        name=Identifier(f"ol-infrastructure-pulumi-{app_name}"),
        uri="https://github.com/mitodl/ol-infrastructure",
        branch=params.branch,
        paths=[
            *PULUMI_WATCHED_PATHS,
            str(PULUMI_CODE_PATH.joinpath(params.pulumi_project_path)),
            *project_version_paths(params.pulumi_project_path),
            *project_secrets_paths(params.pulumi_project_path),
            *params.additional_watched_paths,
        ],
    )

    # Set up Docker image resource if configured
    docker_image_resource = None
    docker_dependencies = []
    docker_env_vars_from_files = {}
    build_job: Job | None = None
    build_source = None

    if params.docker_image:
        docker_image_resource = registry_image(
            name=Identifier(f"{app_name}-docker-image"),
            image_repository=params.docker_image.image_repository,
            image_tag=params.docker_image.image_tag,
            username=params.docker_image.username,
            password=params.docker_image.password,
            ecr_region=params.docker_image.ecr_region,
        )

        # When this app builds and pushes its own image (rather than depending on
        # an externally-published one), add that build job ahead of the deploy
        # chain and gate the deploy chain's GetStep on it via `passed` -- so a
        # redeploy only fires off images this pipeline itself built.
        get_params: dict[str, Any] = {}
        if params.build:
            # Dedicated resource scoped to just this app's own subdirectory (and
            # secrets), separate from pulumi_code's broad PULUMI_WATCHED_PATHS --
            # otherwise an unrelated shared-lib change or another app's secrets
            # changing triggers a redundant rebuild+push of this app's image.
            build_source = git_repo(
                name=Identifier(f"{app_name}-docker-source"),
                uri="https://github.com/mitodl/ol-infrastructure",
                branch=params.branch,
                paths=[
                    str(PULUMI_CODE_PATH.joinpath(params.pulumi_project_path)),
                    *params.additional_watched_paths,
                ],
            )
            build_job = _build_docker_image_job(
                app_name=app_name,
                build_source=build_source,
                docker_image_resource=docker_image_resource,
                build_config=params.build,
                pulumi_project_path=params.pulumi_project_path,
            )
            get_params["passed"] = [build_job.name]

        docker_dependencies.append(
            GetStep(get=docker_image_resource.name, trigger=True, **get_params)
        )

        # Set up environment variables from docker image files if configured
        if params.docker_image.env_var_for_digest:
            docker_env_vars_from_files[params.docker_image.env_var_for_digest] = (
                f"{docker_image_resource.name}/digest"
            )
        if params.docker_image.env_var_for_tag:
            docker_env_vars_from_files[params.docker_image.env_var_for_tag] = (
                f"{docker_image_resource.name}/tag"
            )

    # deploy-chained always posts the "deployed." issue (it is that topology's
    # promotion gate) and the library rejects record_deployments=False for it.
    record_deployments = (
        params.topology == "deploy-chained" or params.record_deployments
    )

    # Build cross-environment GitHub issue gate if this pipeline continues a chain
    # that started in a different Concourse environment.  The prior stage's deployment
    # posts a GitHub issue on success; this pipeline watches for it to be closed before
    # allowing the first job here to run, preserving the normal promotion gate.
    cross_env_custom_deps: dict[int, list[GetStep]] = {}
    cross_env_resources = []
    if params.prior_stage_stack:
        prior_trigger = github_issues(
            auth_method="token",
            name=Identifier(
                f"github-issues-{params.pulumi_project_name}-{params.prior_stage_stack.lower()}-trigger"
            ),
            repository=GH_ISSUES_DEFAULT_REPOSITORY,
            issue_title_template=(
                f"[bot] Pulumi {params.pulumi_project_name}"
                f" {params.prior_stage_stack} deployed."
            ),
            issue_prefix=(
                f"[bot] Pulumi {params.pulumi_project_name}"
                f" {params.prior_stage_stack} deployed."
            ),
            issue_state="closed",
            poll_frequency=GH_ISSUES_ENTERPRISE_POLL_FREQUENCY,
        )
        cross_env_resources.append(prior_trigger)
        cross_env_custom_deps = {0: [GetStep(get=prior_trigger.name, trigger=True)]}

    # Determine stack names to use
    if params.auto_discover_stacks:
        # Auto-discover stacks from the repository
        # Find repository root by looking for .git directory
        repo_root = Path(__file__).resolve()
        while repo_root.parent != repo_root:
            if (repo_root / ".git").exists():
                break
            repo_root = repo_root.parent

        project_full_path = (
            repo_root / "src/ol_infrastructure" / params.pulumi_project_path
        )
        discovered_stacks = discover_pulumi_stacks(
            project_full_path, params.deployment_groups
        )
        if not discovered_stacks:
            msg = f"No stacks discovered for {app_name} at {project_full_path}"
            raise ValueError(msg)

        # Filter discovered stacks to only the configured stages.  This ensures
        # that stages=["Production"] works correctly even when auto_discover_stacks
        # is enabled (which would otherwise include all stage YAML files on disk).
        # An empty stages list means "all stages" (no filtering).
        if params.stages:
            allowed = set(params.stages)
            if isinstance(discovered_stacks, dict):
                discovered_stacks = {
                    group: [
                        s
                        for s in stacks
                        if any(
                            s == stage or s.endswith(f".{stage}") for stage in allowed
                        )
                    ]
                    for group, stacks in discovered_stacks.items()
                }
                # Drop any groups that became empty after filtering
                discovered_stacks = {g: s for g, s in discovered_stacks.items() if s}
            else:
                discovered_stacks = [
                    s
                    for s in discovered_stacks
                    if any(s == stage or s.endswith(f".{stage}") for stage in allowed)
                ]
        if not discovered_stacks:
            msg = (
                f"No stacks discovered for {app_name} at {project_full_path} "
                f"after filtering for stages {params.stages}"
            )
            raise ValueError(msg)

        # If deployment groups are used, create separate chains for parallel execution
        if isinstance(discovered_stacks, dict):
            all_resource_types = []
            all_resources = []
            all_jobs = []

            # Share a single git resource across all deployment groups
            for group_stacks in discovered_stacks.values():
                # Create a job chain for this deployment group
                group_fragment = pulumi_jobs_chain(
                    pulumi_code,
                    refresh_stack=params.refresh_stack,
                    project_name=params.pulumi_project_name,
                    stack_names=group_stacks,
                    project_source_path=PULUMI_CODE_PATH.joinpath(
                        params.pulumi_project_path
                    ),
                    dependencies=docker_dependencies,
                    env_vars_from_files=docker_env_vars_from_files or None,
                    custom_dependencies=cross_env_custom_deps or None,
                    topology=params.topology,
                    auto_deploy_stages=params.auto_deploy_stages,
                    record_deployments=record_deployments,
                )

                # Collect resources and jobs
                all_resource_types.extend(group_fragment.resource_types)
                all_resources.extend(group_fragment.resources)
                all_jobs.extend(group_fragment.jobs)

            # Combine all fragments
            all_pipeline_resources = [pulumi_code, *cross_env_resources, *all_resources]
            if docker_image_resource:
                all_pipeline_resources.append(docker_image_resource)
            if build_source:
                all_pipeline_resources.append(build_source)

            combined_fragment = PipelineFragment(
                resource_types=all_resource_types,
                resources=all_pipeline_resources,
                jobs=[*([build_job] if build_job else []), *all_jobs],
            )
        else:
            # Single chain for simple discovered stacks
            pulumi_fragment = pulumi_jobs_chain(
                pulumi_code,
                refresh_stack=params.refresh_stack,
                project_name=params.pulumi_project_name,
                stack_names=discovered_stacks,
                project_source_path=PULUMI_CODE_PATH.joinpath(
                    params.pulumi_project_path
                ),
                dependencies=docker_dependencies,
                env_vars_from_files=docker_env_vars_from_files or None,
                custom_dependencies=cross_env_custom_deps or None,
                topology=params.topology,
                auto_deploy_stages=params.auto_deploy_stages,
                record_deployments=record_deployments,
            )

            all_pipeline_resources = [
                pulumi_code,
                *cross_env_resources,
                *pulumi_fragment.resources,
            ]
            if docker_image_resource:
                all_pipeline_resources.append(docker_image_resource)
            if build_source:
                all_pipeline_resources.append(build_source)

            combined_fragment = PipelineFragment(
                resource_types=pulumi_fragment.resource_types,
                resources=all_pipeline_resources,
                jobs=[*([build_job] if build_job else []), *pulumi_fragment.jobs],
            )
    else:
        # Use explicitly configured stages - single chain.
        # When stack_prefix is set (e.g. "mitlearn", "operations"), the stack
        # name is "{prefix}.{stage}"; otherwise it is just the stage.
        stack_names = [
            f"{params.stack_prefix}.{stage}" if params.stack_prefix else stage
            for stage in params.stages
        ]

        pulumi_fragment = pulumi_jobs_chain(
            pulumi_code,
            refresh_stack=params.refresh_stack,
            project_name=params.pulumi_project_name,
            stack_names=stack_names,
            project_source_path=PULUMI_CODE_PATH.joinpath(params.pulumi_project_path),
            dependencies=docker_dependencies,
            env_vars_from_files=docker_env_vars_from_files or None,
            custom_dependencies=cross_env_custom_deps or None,
            topology=params.topology,
            auto_deploy_stages=params.auto_deploy_stages,
            record_deployments=record_deployments,
        )

        all_pipeline_resources = [
            pulumi_code,
            *cross_env_resources,
            *pulumi_fragment.resources,
        ]
        if docker_image_resource:
            all_pipeline_resources.append(docker_image_resource)
        if build_source:
            all_pipeline_resources.append(build_source)

        combined_fragment = PipelineFragment(
            resource_types=pulumi_fragment.resource_types,
            resources=all_pipeline_resources,
            jobs=[*([build_job] if build_job else []), *pulumi_fragment.jobs],
        )

    return combined_fragment.to_pipeline()


if __name__ == "__main__":
    min_args = 2
    if len(sys.argv) < min_args:
        msg = (
            "Please provide an app name as a command line argument.\n"
            f"Available apps: {', '.join(pipeline_params.keys())}"
        )
        raise ValueError(msg)

    app_name = sys.argv[1]

    try:
        pipeline = build_simple_pulumi_pipeline(app_name)
        app_params = pipeline_params[app_name]
        output = pipeline_json_with_user_data(
            pipeline,
            user_data={
                "description": app_params.description,
                "team": "infrastructure",
                "category": app_params.category,
            },
        )
        with open("definition.json", "w") as definition:  # noqa: PTH123
            definition.write(output)
        sys.stdout.write(output)
        print()  # noqa: T201
        print(f"fly -t pr-inf sp -p pulumi-{app_name} -c definition.json")  # noqa: T201
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(1)
