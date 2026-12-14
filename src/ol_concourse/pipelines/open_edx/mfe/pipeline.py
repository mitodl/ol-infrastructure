"""Concourse pipeline for building and deploying Open edX Micro-Frontends (MFEs).

Builds are run via lehrer's Dagger module
(``dagger call mfe build-legacy-configured``) inside a privileged
Docker-in-Docker container.  Slot configuration files and the per-deployment
build config (``build_config.yaml``) come from
``deployments/mit-ol/mfe_slot_config/legacy/`` in the lehrer repo.

Promotion through CI → QA → Production is gated by GitHub Issues (same as the
OEP-65 site pipeline).
"""

import shlex
import sys
import textwrap
from collections import defaultdict
from itertools import chain
from typing import Literal, cast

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
    Resource,
    Step,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resource_types import (
    fastly_resource_type,
    github_issues_resource,
    rclone,
)
from ol_concourse.lib.resources import fastly_service, git_repo, github_issues
from pydantic import BaseModel

from bridge.settings.github.team_members import DEVOPS_MIT
from bridge.settings.openedx.accessors import fetch_applications_by_type
from bridge.settings.openedx.types import (
    DeploymentEnvRelease,
    EnvStage,
    OpenEdxApplicationVersion,
    OpenEdxDeploymentName,
    OpenEdxMicroFrontend,
    OpenEdxSupportedRelease,
)
from bridge.settings.openedx.version_matrix import OpenLearningOpenEdxDeployment
from ol_concourse.pipelines.constants import (
    GH_ISSUES_ENTERPRISE_POLL_FREQUENCY,
    OPENEDX_GH_ISSUES_REPOSITORY,
)
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data

LEHRER_URI = "https://github.com/mitodl/lehrer"
LEHRER_LEGACY_SLOT_CONFIG = "./deployments/mit-ol/mfe_slot_config/legacy"


class OpenEdxVars(BaseModel):
    """Open edX environment variables for MFE configuration."""

    about_us_url: str | None = None
    accessibility_url: str | None = None
    account_settings_url: str | None = None
    contact_url: str | None = None
    enable_certificate_page: Literal["true", "false"] | None = None
    deployment_name: OpenEdxDeploymentName
    display_feedback_widget: str | None = None
    environment: str
    environment_stage: EnvStage
    favicon_url: str
    honor_code_url: str | None = None
    learning_base_url: str | None = None
    lms_domain: str
    logo_url: str
    marketing_site_domain: str
    mit_open_learning_site_link: str | None = None
    mit_base_url: str | None = None
    mit_learn_base_url: str | None = None
    mit_learn_api_url: str | None = None
    privacy_policy_url: str | None = None
    schedule_email_section: str | None = None
    site_name: str
    studio_domain: str
    support_url: str
    terms_of_service_url: str
    trademark_text: str | None = None
    logo_trademark_url: str | None = None
    enable_video_upload_page_link_in_content_dropdown: (
        Literal["true", "false"] | None
    ) = None
    enable_jumpnav: Literal["true", "false"] | None = None
    enable_ai_drawer_slot: Literal["true", "false"] | None = None
    feedback_csrf_cookie_name: str | None = None
    # Not derived from mit_learn_api_url like FEEDBACK_SUBMIT_URL: that URL is
    # set on mitxonline CI too, so deriving would enable CI.
    contact_us_support_api_url: str | None = None
    enable_auto_language_selection: Literal["true", "false"] | None = None
    enable_tagging_taxonomy_pages: Literal["true", "false"] | None = None
    enable_course_import_in_library: Literal["true", "false"] | None = None
    purge_fastly_cache: bool = True

    @property
    def release_name(self) -> OpenEdxSupportedRelease:
        """Return the Open edX release name for the current environment stage."""
        release = OpenLearningOpenEdxDeployment.get_item(
            self.deployment_name
        ).release_by_env(self.environment_stage)
        if release is None:
            msg = f"{self.deployment_name} has no release for {self.environment_stage}"
            raise ValueError(msg)
        return release


def _mfe_path(mfe: OpenEdxApplicationVersion) -> str:
    """Return the URL path the MFE is served under."""
    if not isinstance(mfe.application, OpenEdxMicroFrontend):
        msg = f"{mfe.application} is not a micro-frontend"
        raise TypeError(msg)
    return mfe.application.path


def mfe_params(
    open_edx: OpenEdxVars, mfe: OpenEdxApplicationVersion
) -> dict[str, str | None]:
    """Generate MFE-specific parameters for the build process."""
    mfe_path = _mfe_path(mfe)
    learning_mfe_path = OpenEdxMicroFrontend.learn.path
    discussion_mfe_path = OpenEdxMicroFrontend.discussion.path
    return {
        "APP_ID": mfe.application.value,
        "ABOUT_US_URL": open_edx.about_us_url,
        "ACCESSIBILITY_URL": open_edx.accessibility_url,
        "ACCESS_TOKEN_COOKIE_NAME": (
            f"{open_edx.environment}-edx-jwt-cookie-header-payload"
        ),
        "ACCOUNT_SETTINGS_URL": open_edx.account_settings_url,
        "BASE_URL": (
            f"https://{open_edx.studio_domain}/{mfe_path}"
            if mfe.application == OpenEdxMicroFrontend.course_authoring
            else f"https://{open_edx.lms_domain}/{mfe_path}"
        ),
        "CONTACT_URL": open_edx.contact_url,
        "CSRF_TOKEN_API_PATH": "/csrf/api/v1/token",
        "DISPLAY_FEEDBACK_WIDGET": open_edx.display_feedback_widget,
        "ENABLE_CERTIFICATE_PAGE": open_edx.enable_certificate_page,
        "ENVIRONMENT_STAGE": open_edx.environment_stage,
        "DEPLOYMENT_NAME": open_edx.deployment_name,
        "DISCUSSIONS_MFE_BASE_URL": (
            f"https://{open_edx.lms_domain}/{discussion_mfe_path}"
        ),
        "FAVICON_URL": open_edx.favicon_url,
        "HONOR_CODE_URL": open_edx.honor_code_url,
        "LANGUAGE_PREFERENCE_COOKIE_NAME": (
            f"{open_edx.environment}-openedx-language-preference"
        ),
        "LMS_BASE_URL": f"https://{open_edx.lms_domain}",
        "LEARNING_BASE_URL": f"https://{open_edx.lms_domain}/{learning_mfe_path}",
        "LOGIN_URL": f"https://{open_edx.lms_domain}/login",
        "LOGOUT_URL": f"https://{open_edx.lms_domain}/logout",
        "LOGO_ALT_TEXT": None,
        "LOGO_TRADEMARK_URL": open_edx.logo_trademark_url or open_edx.logo_url,
        "LOGO_URL": open_edx.logo_url,
        "LOGO_WHITE_URL": open_edx.logo_url,
        "MARKETING_SITE_BASE_URL": f"https://{open_edx.marketing_site_domain}",
        "MIT_OPEN_LEARNING_SITE_LINK": open_edx.mit_open_learning_site_link or "",
        "MIT_BASE_URL": open_edx.mit_base_url,
        "MIT_LEARN_BASE_URL": open_edx.mit_learn_base_url or "",
        "ORDER_HISTORY_URL": None,  # Intentionally left blank to turn off a menu entry
        "PRIVACY_POLICY_URL": open_edx.privacy_policy_url,
        "PUBLIC_PATH": f"/{mfe_path}/",
        "REFRESH_ACCESS_TOKEN_ENDPOINT": f"https://{open_edx.lms_domain}/login_refresh",
        "SCHEDULE_EMAIL_SECTION": open_edx.schedule_email_section,
        "SEARCH_CATALOG_URL": f"https://{open_edx.lms_domain}/courses",
        "SESSION_COOKIE_DOMAIN": open_edx.lms_domain,
        "SITE_NAME": open_edx.site_name,
        "ADMIN_CONSOLE_URL": f"https://{open_edx.lms_domain}/{OpenEdxMicroFrontend.admin_console.path}",
        "COURSE_AUTHORING_MICROFRONTEND_URL": f"https://{open_edx.studio_domain}/authoring",
        "STUDIO_BASE_URL": f"https://{open_edx.studio_domain}",
        "SUPPORT_URL": open_edx.support_url,
        "TERMS_OF_SERVICE_URL": open_edx.terms_of_service_url,
        "TRADEMARK_TEXT": open_edx.trademark_text,
        "USER_INFO_COOKIE_NAME": f"{open_edx.environment}-edx-user-info",
        "ENABLE_VIDEO_UPLOAD_PAGE_LINK_IN_CONTENT_DROPDOWN": (
            open_edx.enable_video_upload_page_link_in_content_dropdown
        ),
        "ENABLE_AUTO_LANGUAGE_SELECTION": (open_edx.enable_auto_language_selection),
        "ENABLE_TAGGING_TAXONOMY_PAGES": (open_edx.enable_tagging_taxonomy_pages),
        "ENABLE_COURSE_IMPORT_IN_LIBRARY": (open_edx.enable_course_import_in_library),
        "PARAGON_THEME_URLS": "{}",
        "ENABLE_JUMPNAV": open_edx.enable_jumpnav,
        "ENABLE_AI_DRAWER_SLOT": open_edx.enable_ai_drawer_slot,
        "CONTACT_US_SUPPORT_API_URL": open_edx.contact_us_support_api_url,
        "FEEDBACK_CSRF_COOKIE_NAME": open_edx.feedback_csrf_cookie_name,
        "FEEDBACK_SUBMIT_URL": (
            f"{open_edx.mit_learn_api_url}/api/v0/content_feedback/"
            if open_edx.mit_learn_api_url
            else None
        ),
        "FEEDBACK_CSRF_PRIME_URL": (
            f"{open_edx.mit_learn_api_url}/api/v0/users/me/"
            if open_edx.mit_learn_api_url
            else None
        ),
    }


def _build_dagger_legacy_cmd(
    lehrer_input: str,
    mfe_name: str,
    mfe: OpenEdxApplicationVersion,
    open_edx: OpenEdxVars,
    open_edx_deployment: DeploymentEnvRelease,
) -> str:
    """Return a bash script that runs build-legacy-configured and exports dist."""
    # Build from the pinned MFE checkout (a sibling Concourse input) rather than
    # re-cloning, so the exact revision that passed CI is what gets promoted.
    args: list[str] = [
        "dagger",
        "call",
        "mfe",
        "build-legacy-configured",
        "--progress",
        "plain",
        "--mfe-name",
        mfe_name,
        "--mfe-source",
        f"../mfe-app-{mfe_name}",
        "--node-version",
        str(mfe.runtime_version),
        "--deployment-name",
        open_edx_deployment.deployment_name,
        "--release-name",
        open_edx.release_name,
        "--slot-config",
        LEHRER_LEGACY_SLOT_CONFIG,
    ]

    for key, val in mfe_params(open_edx, mfe).items():
        if val is not None:
            args.extend(["--env-vars", f"{key}={val}"])

    for cmd in mfe.translation_overrides or []:
        args.extend(["--pre-build-commands", cmd])

    args.extend(["export", "--path", "../compiled-mfe/"])

    dagger_cmd = shlex.join(args)
    return textwrap.dedent(
        f"""\
        source /docker-lib.sh
        start_docker
        cd {lehrer_input}
        {dagger_cmd}
        """
    )


def mfe_job(
    open_edx: OpenEdxVars,
    mfe: OpenEdxApplicationVersion,
    open_edx_deployment: DeploymentEnvRelease,
    previous_job: Job | None = None,
    github_issue_resource_name_for_trigger: Identifier | None = None,
) -> PipelineFragment:
    """Generate a Concourse job for building and deploying a single MFE."""
    mfe_name = mfe.application.value
    mfe_path = _mfe_path(mfe)

    # mfe_repo is kept as a trigger-only resource so CI jobs fire on upstream changes.
    mfe_repo = git_repo(
        name=Identifier(f"mfe-app-{mfe_name}"),
        uri=mfe.git_origin,
        branch=mfe.release_branch,
    )
    lehrer = git_repo(
        name=Identifier("lehrer"),
        uri=LEHRER_URI,
        branch="main",
        paths=[
            "deployments/mit-ol/mfe_slot_config/legacy/",
            "src/lehrer/core/mfe.py",
        ],
    )

    is_ci = previous_job is None and open_edx.environment_stage != "Production"
    clone_lehrer = GetStep(get=lehrer.name, trigger=is_ci)
    clone_mfe_repo = GetStep(get=mfe_repo.name, trigger=is_ci)

    if previous_job:
        clone_lehrer.passed = [previous_job.name]
        clone_mfe_repo.passed = [previous_job.name]

    plan: list[Step] = [clone_lehrer, clone_mfe_repo]

    if github_issue_resource_name_for_trigger:
        plan.append(GetStep(get=github_issue_resource_name_for_trigger, trigger=True))

    lehrer_input = str(lehrer.name)
    build_script = _build_dagger_legacy_cmd(
        lehrer_input, mfe_name, mfe, open_edx, open_edx_deployment
    )

    plan.append(
        TaskStep(
            attempts=3,
            task=Identifier(f"build-mfe-{mfe_name}-{open_edx.environment}"),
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
                inputs=[Input(name=lehrer.name), Input(name=mfe_repo.name)],
                outputs=[Output(name=Identifier("compiled-mfe"))],
                run=Command(
                    path="bash",
                    args=["-c", build_script],
                ),
            ),
        )
    )

    mfe_serving_domain = (
        open_edx.studio_domain
        if mfe.application == OpenEdxMicroFrontend.course_authoring
        else open_edx.lms_domain
    )
    fastly_resource = (
        fastly_service(
            name=Identifier(f"fastly-{open_edx.environment}"),
            domain=mfe_serving_domain,
            check_every="never",
        )
        if open_edx.purge_fastly_cache
        else None
    )

    plan.append(
        PutStep(
            put="mfe-app-bucket",
            params={
                "source": "compiled-mfe",
                "destination": [
                    {
                        "command": "sync",
                        "dir": (
                            f"s3-remote:{open_edx.environment}-edxapp-mfe/{mfe_path}/"
                        ),
                    }
                ],
            },
        )
    )

    if fastly_resource is not None:
        plan.append(
            PutStep(
                put=fastly_resource.name,
                params={
                    "mode": "url",
                    "url": f"https://{mfe_serving_domain}/{mfe_path}/",
                },
                no_get=True,
            )
        )

    gh_issues_post = github_issues(
        auth_method="token",
        name=Identifier(
            f"github-issues-{mfe_name}-{open_edx.environment_stage.lower()}-post"
        ),
        repository=OPENEDX_GH_ISSUES_REPOSITORY[open_edx_deployment.deployment_name],
        issue_title_template=(
            f"[bot] MFE {mfe_name} deployed to {open_edx.environment_stage} "
            f"for {open_edx_deployment.deployment_name}"
        ),
        issue_prefix=(
            f"[bot] MFE {mfe_name} deployed to {open_edx.environment_stage} "
            f"for {open_edx_deployment.deployment_name}"
        ),
        issue_state="open",
        poll_frequency=GH_ISSUES_ENTERPRISE_POLL_FREQUENCY,
    )

    default_github_issue_labels = [
        "product:infrastructure",
        "DevOps",
        "pipeline-workflow",
    ]
    if open_edx.environment_stage.lower() == "ci":
        default_github_issue_labels.append("promotion-to-qa")
    elif open_edx.environment_stage.lower() == "qa":
        default_github_issue_labels.append("promotion-to-production")
    elif open_edx.environment_stage.lower() == "production":
        default_github_issue_labels.append("finalized-deployment")

    mfe_job_definition = Job(
        name=Identifier(f"compile-and-deploy-mfe-{mfe_name}-to-{open_edx.environment}"),
        plan=plan,
        on_success=PutStep(
            put=gh_issues_post.name,
            params={
                "labels": default_github_issue_labels,
                "assignees": DEVOPS_MIT,
            },
        ),
    )

    fragment_resources = [lehrer, mfe_repo, gh_issues_post]
    if fastly_resource is not None:
        fragment_resources.append(fastly_resource)
    return PipelineFragment(
        resources=fragment_resources,
        jobs=[mfe_job_definition],
    )


def mfe_pipeline(
    deployment_name: OpenEdxDeploymentName, release_name: OpenEdxSupportedRelease
) -> Pipeline:
    """Generate a Concourse pipeline for building and deploying Open edX MFEs."""
    deployment = OpenLearningOpenEdxDeployment.get_item(deployment_name)
    mfes = fetch_applications_by_type(release_name, deployment_name, "MFE")
    fragments: dict[str, list[PipelineFragment]] = defaultdict(list)
    deploy_envs = deployment.envs_by_release(release_name)
    edx_vars = [
        edx_var
        for edx_var in deployments[deployment_name]
        if edx_var.environment_stage in deploy_envs
    ]

    sorted_edx_vars = sorted(
        edx_vars, key=lambda x: deploy_envs.index(x.environment_stage)
    )

    last_gh_issue_resource_name_per_mfe: dict[str, Identifier | None] = defaultdict(
        lambda: None
    )

    for index, edx_var in enumerate(sorted_edx_vars):
        for mfe in mfes:
            mfe_app_name = mfe.application.value
            prev_job = None
            github_issue_trigger_name = last_gh_issue_resource_name_per_mfe[
                mfe_app_name
            ]

            if fragments.get(mfe_app_name):
                prev_job = fragments[mfe_app_name][-1].jobs[0]

            mfe_fragment = mfe_job(
                edx_var,
                mfe,
                deployment,
                prev_job,
                github_issue_resource_name_for_trigger=github_issue_trigger_name,
            )
            if index < len(sorted_edx_vars) - 1:
                issue_title = (
                    f"[bot] MFE {mfe_app_name} deployed to {edx_var.environment_stage} "
                    f"for {deployment.deployment_name}"
                )
                gh_issues_trigger = github_issues(
                    auth_method="token",
                    name=Identifier(
                        f"github-issues-{mfe_app_name}-{edx_var.environment_stage.lower()}-trigger"
                    ),
                    repository=OPENEDX_GH_ISSUES_REPOSITORY[deployment_name],
                    issue_title_template=issue_title,
                    issue_prefix=issue_title,
                    issue_state="closed",
                    poll_frequency=GH_ISSUES_ENTERPRISE_POLL_FREQUENCY,
                )
                mfe_fragment.resources.append(gh_issues_trigger)
                last_gh_issue_resource_name_per_mfe[mfe_app_name] = (
                    gh_issues_trigger.name
                )
            fragments[mfe_app_name].append(mfe_fragment)

    combined_fragments = PipelineFragment.combine_fragments(
        *chain.from_iterable(fragments.values()),
    )
    return Pipeline(
        resource_types=[
            rclone(),
            github_issues_resource(),
            fastly_resource_type(),
            *combined_fragments.resource_types,
        ],
        resources=[
            Resource(
                name=Identifier("mfe-app-bucket"),
                type="rclone",
                source={
                    "config": textwrap.dedent(
                        "                        [s3-remote]\n                        type = s3\n                        provider = AWS\n                        env_auth = true\n                        region = us-east-1\n                        "  # noqa: E501
                    )
                },
            ),
            *combined_fragments.resources,
        ],
        jobs=combined_fragments.jobs,
    )


if __name__ == "__main__":
    from ol_concourse.pipelines.open_edx.mfe.values import deployments

    # get_item rejects any other name before the pipeline is built.
    deployment = cast("OpenEdxDeploymentName", sys.argv[1])
    release_name = OpenEdxSupportedRelease[sys.argv[2]]
    pipeline = mfe_pipeline(deployment, release_name)
    output = pipeline_json_with_user_data(
        pipeline,
        user_data={
            "description": (
                f"Builds and deploys the {deployment} MFEs for the "
                f"{release_name} Open edX release: runs lehrer's Dagger "
                "`build-legacy-configured` module per MFE, syncs the compiled "
                "dist to that environment's S3 bucket, and purges Fastly. "
                "Promotion CI -> QA -> Production is gated on closing a "
                "GitHub issue at each stage."
            ),
            "team": deployment,
            "category": "open-edx",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(output)
    sys.stdout.write(output)
