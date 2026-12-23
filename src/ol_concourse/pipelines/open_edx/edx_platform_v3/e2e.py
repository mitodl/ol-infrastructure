"""Non-blocking end-to-end tests for an edxapp stage.

After a stage's deploy job, and once a night, run `openedx/end-to-end-tests`
against that stage, from two jobs that share a serial group. Nothing lists either
in `passed`, so a red run holds up no promotion: it shows what broke for someone
to look at, and Production's preview and deploy keep waiting on the stage's deploy
job alone.
"""

from pathlib import Path

from ol_concourse.lib.models.fragment import PipelineFragment
from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Command,
    GetStep,
    Identifier,
    InParallelStep,
    Job,
    Platform,
    Resource,
    TaskConfig,
    TaskStep,
)
from ol_concourse.lib.resources import schedule
from pydantic import BaseModel

from ol_concourse.pipelines.canaries.pipeline import PLAYWRIGHT_IMAGE_REPOSITORY

E2E_SUITE_URI = "https://github.com/openedx/end-to-end-tests"

# The suite commit that runs. Pinned rather than tracking `main`: the suite runs
# with the stage's admin login on infrastructure-team workers, so a new suite
# commit (or a dependency in its lockfile) should be read before it runs here.
# Bump it together with E2E_PLAYWRIGHT_IMAGE_TAG, to the image matching that
# commit's @playwright/test in package-lock.json.
E2E_SUITE_REF = "1db53056cf5eb2bdd41c9bf21e915664bee2471f"  # pragma: allowlist secret

# The suite pins @playwright/test in its own repository, so this tag cannot be
# derived from a package.json here the way the canaries derive theirs. The run
# calls `npx playwright install chromium` after `npm ci`: a no-op while the
# suite's Playwright matches this image, and a browser download -- rather than
# "browserType.launch: Executable doesn't exist" -- if the two ever differ.
E2E_PLAYWRIGHT_IMAGE_TAG = "v1.65.1-noble"

# An account backend, in the suite's plugin format, that sends the gateway's
# registration token when it creates a learner.
REGISTRATION_TOKEN_PLUGIN = Path(__file__).parent / "registration_token.plugin.ts"


class E2ETarget(BaseModel):
    """One edxapp stage the suite runs against.

    Attributes:
        deployment_name: The edxapp deployment, e.g. ``mitxonline``.
        stage: The stage whose deploy job triggers a run, e.g. ``QA``.
        settings: The suite's non-secret configuration (its ``.env`` keys:
            base URLs, MFE mounts, ``CAPABILITIES``, ...), passed to the run as
            environment variables. Public source: never a credential.
        admin_credential: Name of the Concourse credential holding an LMS
            superuser that has an LMS password, with ``username`` and
            ``password`` keys. Surfaced to the suite as ``ADMIN_USERNAME`` and
            ``ADMIN_PASSWORD``.
        registration_token_credential: Name of the Concourse credential whose
            ``registration_access_token`` key holds the X-Access-Token the
            stage's gateway asks for on account creation (edxapp's
            registration_gateway.py). Learners are then created through
            ``REGISTRATION_TOKEN_PLUGIN``, in place of the ``ACCOUNT_BACKEND``
            in ``settings``.
        grep_invert: What to leave out, as ``--grep-invert`` takes it (tags, spec
            paths or titles): surfaces the stage does not deploy, or replaces
            with its own, and specs that fail on the stage for a known reason
            with a linked issue.
        workers: Playwright workers. The stage is shared, so kept low.
        retries: Retries per failing test, so a one-off flake does not turn the
            run red.
        timeout: Budget for the whole run.
        nightly_start: Start of the nightly window, ``HH:MM`` UTC.
        nightly_stop: End of the nightly window, ``HH:MM`` UTC.
    """

    deployment_name: str
    stage: str
    settings: dict[str, str]
    admin_credential: str
    registration_token_credential: str | None = None
    grep_invert: str | None = None
    workers: int = 2
    retries: int = 1
    timeout: str = "4h"
    nightly_start: str = "06:00"
    nightly_stop: str = "07:00"

    @property
    def job_name(self) -> str:
        """The job's name, e.g. ``e2e-tests-mitxonline-qa``."""
        return f"e2e-tests-{self.deployment_name}-{self.stage.lower()}"

    @property
    def nightly_job_name(self) -> str:
        """The nightly job's name, e.g. ``e2e-tests-mitxonline-qa-nightly``."""
        return f"{self.job_name}-nightly"


E2E_TARGETS: list[E2ETarget] = [
    E2ETarget(
        deployment_name="mitxonline",
        stage="QA",
        settings={
            "LMS_BASE_URL": "https://courses.rc.learn.mit.edu",
            "APPS_BASE_URL": "https://courses.rc.learn.mit.edu",
            "CMS_BASE_URL": "https://studio.courses.rc.learn.mit.edu",
            # Learners register, and the admin signs in, through the LMS
            # registration and login APIs, which mitxonline's
            # MITX_REDIRECT_ALLOW_RE_LIST leaves open (`api`, `user_api`). No
            # Keycloak access needed.
            # No authn MFE (AUTHN_MICROFRONTEND_URL is unset): sign-in goes
            # through the ol-oauth2 SSO backend. Special exams are on for every
            # deployment (config_builder.py's ENABLE_SPECIAL_EXAMS). lehrer's
            # mitxonline image installs the SCORM and SGA XBlocks, and the
            # courseware navigation sidebar ships with edx-platform master.
            # Content libraries v1 and v2 are both enabled (Studio home reports
            # libraries_v1_enabled and libraries_v2_enabled). Creating a legacy
            # library is not: Studio home has no Legacy Libraries tab, so
            # content-libraries-v1-create stays undeclared.
            # COURSES_INVITE_ONLY is on (config_builder.py), so a learner cannot
            # enroll themselves: -self-enrollment has the admin enroll them.
            # Capabilities left undeclared make their specs skip, not fail.
            "CAPABILITIES": (
                "-mfe-authn,-self-enrollment,"
                "studio,teams,notes,ora,cohorts,special-exams,"
                "scorm,edx-sga,courseware-navigation-sidebar,"
                "content-libraries,content-libraries-v1"
            ),
            "LEARNING_MFE_URL": "https://courses.rc.learn.mit.edu/learn",
            "AUTHORING_MFE_URL": "https://studio.courses.rc.learn.mit.edu/authoring",
            "INSTRUCTOR_DASHBOARD_MFE_URL": (
                "https://courses.rc.learn.mit.edu/apps/instructor-dashboard"
            ),
            "DISCUSSIONS_MFE_URL": "https://courses.rc.learn.mit.edu/discuss",
            # No learner dashboard MFE: the notifications tray is reached from
            # the course home.
            "NOTIFICATION_TRAY_HOST": "course-home",
            # edxapp names its JWT cookies per stack (secrets_builder.py's
            # JWT_AUTH_COOKIE_HEADER_PAYLOAD), not Open edX's default.
            "JWT_AUTH_COOKIE_HEADER_PAYLOAD": (
                "mitxonline-qa-edx-jwt-cookie-header-payload"
            ),
            # The suite's demo course, imported into RC once and kept. The specs
            # that read it skip while COURSE_KEY is unset.
            "COURSE_KEY": "course-v1:E2E+DemoX+DemoCourse",
        },
        # The Concourse credential's NAME, not a credential. Resolves from Vault
        # at secret-concourse/infrastructure/e2e_mitxonline_rc for pr-inf.
        admin_credential="e2e_mitxonline_rc",  # pragma: allowlist secret
        registration_token_credential="e2e_mitxonline_rc",  # noqa: S106  # pragma: allowlist secret
        # MFEs mitxonline does not deploy: account (ACCOUNT_MICROFRONTEND_URL is
        # None), learner dashboard (no LEARNER_HOME_MICROFRONTEND_URL), catalog
        # and profile (neither is in Pulumi.mitxonline.QA.yaml's enabled_mfes).
        # These are tags rather than capabilities, so CAPABILITIES cannot turn
        # them off.
        #
        # Specs whose RC failure is mitxonline's own front end, matched by file
        # or title:
        # - the catalog (discovery.spec.ts, most of whose tests lack
        #   @mfe-catalog) and /dashboard redirect to the mitxonline app
        # - the course header links the dashboard and account to the mitxonline
        #   app, and the logo spec does not find RC's header
        # - the course progress API answers 404 on RC, which the completion and
        #   progress specs read
        #   (https://github.com/mitodl/hq/issues/14620: likely the legacy progress
        #   page waffle flag on the demo course; bring these three back once the
        #   API answers)
        grep_invert=(
            "@mfe-account|@mfe-learner-dashboard|@mfe-catalog|@mfe-profile"
            r"|catalog/discovery\.spec\.ts|dashboard/dashboard\.spec\.ts"
            r"|chrome/logo\.spec\.ts"
            "|header links the dashboard and the account"
            "|in-course header names the course and links the account"
            r"|course-home/(progress|unit-completion|course-completion)\.spec\.ts"
        ),
    ),
]


def e2e_target(deployment_name: str, stage: str) -> E2ETarget | None:
    """Return the target for a deployment's stage, if it runs the suite."""
    return next(
        (
            target
            for target in E2E_TARGETS
            if target.deployment_name == deployment_name
            and target.stage.lower() == stage.lower()
        ),
        None,
    )


def stage_deploy_job(job_names: list[str], deployment_name: str, stage: str) -> str:
    """Return the deploy job of ``deployment_name``'s ``stage`` among ``job_names``.

    :raises ValueError: when no job, or more than one, deploys that stage, naming
        the stage and the candidates rather than failing on an unpack.
    """
    suffix = f"-{deployment_name}-{stage}".lower()
    matches = [
        name
        for name in job_names
        if name.startswith("deploy-") and name.endswith(suffix)
    ]
    if len(matches) != 1:
        msg = (
            f"Expected one deploy job for {deployment_name} {stage} (a name "
            f"starting 'deploy-' and ending {suffix!r}), found {matches or 'none'}."
        )
        raise ValueError(msg)
    return matches[0]


def _run_script(target: E2ETarget) -> str:
    """Build the task script: wait for the stage, then run the pinned suite."""
    test_args = [f"--retries={target.retries}"]
    if target.grep_invert:
        test_args.append(f'--grep-invert "{target.grep_invert}"')
    write_plugin = (
        [
            f"cat > plugins/{REGISTRATION_TOKEN_PLUGIN.name} <<'PLUGIN'",
            REGISTRATION_TOKEN_PLUGIN.read_text().rstrip("\n"),
            "PLUGIN",
        ]
        if target.registration_token_credential
        else []
    )
    return "\n".join(
        [
            "set -euo pipefail",
            # The deploy job returns once Pulumi has seen the rollout through,
            # but a nightly run can land during an outage: give each app up to
            # 10 minutes to answer (so up to 20 when both are down) before
            # reporting every test as failed.
            'for url in "$LMS_BASE_URL/heartbeat" "$CMS_BASE_URL/heartbeat"; do',
            "  curl -fsS -o /dev/null --retry 40 --retry-delay 15"
            ' --retry-all-errors "$url"',
            "done",
            f"git clone --quiet {E2E_SUITE_URI} suite",
            "cd suite",
            f"git checkout --quiet {E2E_SUITE_REF}",
            *write_plugin,
            # The image does not ship @playwright/test, so npm ci is mandatory.
            "npm ci",
            # A no-op while the suite's Playwright matches the image; see
            # E2E_PLAYWRIGHT_IMAGE_TAG.
            "npx playwright install chromium",
            # The results are this build's log. Reports and traces stay in the
            # container: a trace records the admin sign-in's form fields and
            # session cookies, so none of it is uploaded anywhere.
            f"npx playwright test {' '.join(test_args)}",
        ]
    )


def _run_task(target: E2ETarget) -> TaskStep:
    """Build the task both jobs run: wait for the stage, then run the pinned suite."""
    registration_params = (
        {
            "ACCOUNT_BACKEND": "registration-token",
            "CUSTOM_ACCOUNT_BACKEND_PLUGINS": (
                f"./plugins/{REGISTRATION_TOKEN_PLUGIN.name}"
            ),
            "REGISTRATION_ACCESS_TOKEN": (
                f"(({target.registration_token_credential}.registration_access_token))"
            ),
        }
        if target.registration_token_credential
        else {}
    )
    return TaskStep(
        task=Identifier("run-end-to-end-tests"),
        timeout=target.timeout,
        config=TaskConfig(
            platform=Platform.linux,
            image_resource=AnonymousResource(
                type="registry-image",
                source={
                    "repository": PLAYWRIGHT_IMAGE_REPOSITORY,
                    "tag": E2E_PLAYWRIGHT_IMAGE_TAG,
                },
            ),
            params={
                **target.settings,
                "WORKERS": str(target.workers),
                # Resolved by Concourse's Vault credential manager at task start,
                # so the values never appear in the pipeline definition.
                "ADMIN_USERNAME": f"(({target.admin_credential}.username))",
                "ADMIN_PASSWORD": f"(({target.admin_credential}.password))",
                **registration_params,
            },
            run=Command(path="bash", args=["-c", _run_script(target)]),
        ),
    )


def e2e_fragment(
    target: E2ETarget,
    *,
    deploy_job: str,
    image: Resource,
    pulumi_code: Resource,
) -> PipelineFragment:
    """Build the jobs that run the suite after ``deploy_job``, and nightly.

    Two jobs rather than one with both triggers: a job cannot schedule while any
    of its inputs has no version, and a time resource with a start/stop window has
    none until its first window opens, so a schedule get in the post-deploy job
    would hold every post-deploy run on a new pipeline until that first tick.

    :param target: The stage to test.
    :param deploy_job: The stage's deploy job. A run tests what it deployed.
    :param image: The edxapp image resource the deploy job takes.
    :param pulumi_code: The Pulumi code resource the deploy job takes, so a
        configuration-only deploy is tested too.
    :returns: The two jobs, with the resource they add.
    """
    nightly = schedule(
        name=Identifier(f"e2e-nightly-{target.deployment_name}-{target.stage.lower()}"),
        interval="24h",
        start=target.nightly_start,
        stop=target.nightly_stop,
    )
    # A nightly run and a deploy-triggered one would share the stage's courses,
    # users and site-wide switches, and their failures would interleave.
    serial_groups = [Identifier(f"e2e-{target.deployment_name}-{target.stage.lower()}")]

    post_deploy = Job(
        name=target.job_name,
        build_log_retention={"builds": 30},
        serial_groups=serial_groups,
        plan=[
            InParallelStep(
                in_parallel=[
                    GetStep(
                        get=image.name,
                        trigger=True,
                        passed=[deploy_job],
                        params={"skip_download": True},
                    ),
                    GetStep(get=pulumi_code.name, trigger=True, passed=[deploy_job]),
                ]
            ),
            _run_task(target),
        ],
    )
    nightly_job = Job(
        name=target.nightly_job_name,
        build_log_retention={"builds": 30},
        serial_groups=serial_groups,
        plan=[GetStep(get=nightly.name, trigger=True), _run_task(target)],
    )

    return PipelineFragment(resources=[nightly], jobs=[post_deploy, nightly_job])
