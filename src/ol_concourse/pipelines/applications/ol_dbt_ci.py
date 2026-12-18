import sys

from ol_concourse.lib.constants import REGISTRY_IMAGE
from ol_concourse.lib.models.pipeline import (
    AnonymousResource,
    Cache,
    Command,
    DoStep,
    GetStep,
    Identifier,
    Input,
    Job,
    Output,
    Pipeline,
    Platform,
    PutStep,
    RegistryImage,
    Resource,
    ResourceType,
    TaskConfig,
    TaskStep,
    TryStep,
)
from ol_concourse.lib.resources import git_repo

from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data

# Builds each ol-data-platform pull request's changed dbt models, everything
# downstream and their parents on CI StarRocks with `ol-dbt ci build`, into
# ol_data_lake_ci.ol_warehouse_ci_pr_<n>_*, and drops those schemas afterwards.
# What it selects is in ol-data-platform's ol_dbt_cli/lib/ci_plan.py. Set on
# cicd-ci only, in the dbt-ci team: the credentials are CI StarRocks admin from
# vault-ci.
#
# The build runs the PR's dbt project as CI StarRocks admin, so:
# - PRs from forks are not built (disable_forks);
# - its steps run only on the dbt-ci worker pool, which registers for the dbt-ci
#   team alone. Its Vault role, concourse-dbt-ci, reads the CI StarRocks admin
#   credentials (dbt_ci_vault_policy.hcl) and the pool's own worker key (the
#   concourse-dbt-ci-tsa-key policy in the concourse stack), nothing else. Its
#   IAM can't touch other pools' workers, and its security group can't reach
#   them;
# - ol-dbt itself and dbt run from main's checkout, so a PR can't change what
#   logs in to Vault or skip revoking the token. ol-dbt revokes it at the end,
#   which drops the StarRocks user Vault issued, and the token's 3 hour TTL
#   drops it for a build that was killed first.
#
# A build that does not pass runs `ol-dbt ci teardown` afterwards: on SIGTERM
# `ol-dbt ci build` revokes its token but leaves the PR's schemas, and a build
# that was killed outright drops nothing.
#
# The commit status is advisory until the check has run clean on real PRs: it
# is not in the main branch ruleset.
#
# Each build replaces the CI raw schema's tables with the committed fixtures,
# so builds are serial.

DBT_CI_TAGS = ["dbt-ci"]
STATUS_CONTEXT = "dbt-ci"
BUILD_TIMEOUT = "2h"

pull_request_type = ResourceType(
    name=Identifier("pull-request"),
    type=REGISTRY_IMAGE,
    source=RegistryImage(repository="cfcommunity/github-pr-resource", tag="0.26.0"),
    tags=DBT_CI_TAGS,
)

pull_request = Resource(
    name=Identifier("ol-data-platform-pr"),
    type="pull-request",
    icon="source-pull",
    check_every="2m",
    tags=DBT_CI_TAGS,
    source={
        "repository": "mitodl/ol-data-platform",
        # Sets the commit status and posts the summary comment. The dbt-ci
        # team's own secret, secret-concourse/dbt-ci/github.
        "access_token": "((github.public_repo_access_token))",
        "base_branch": "main",
        "disable_forks": True,
        "paths": ["src/ol_dbt/"],
    },
)

ol_data_platform_main = git_repo(
    name=Identifier("ol-data-platform-main"),
    uri="https://github.com/mitodl/ol-data-platform",
    branch="main",
    check_every="10m",
)

SCRIPT_PRELUDE = """\
set -euo pipefail
export UV_CACHE_DIR="$PWD/uv-cache" UV_LINK_MODE=copy
pr_dir="$PWD/ol-data-platform-pr"
pr_number="$(cat "$pr_dir/.git/resource/pr")"
"""
# Leaves the shell in main's checkout, with main's ol-dbt and dbt in .venv.
INSTALL_OL_DBT = """\
cd ol-data-platform-main
uv sync --frozen
"""

# The resource's get merges the PR into the latest main, which leaves
# origin/main in the checkout for ol-dbt to diff from.
BUILD_SCRIPT = f"""\
{SCRIPT_PRELUDE}\
# Replaced by the build's own summary once it has a plan.
echo "\\`ol-dbt ci build\\` stopped before it wrote a summary." \\
    "See the Concourse build." > summary/summary.md
summary_file="$PWD/summary/summary.md"
{INSTALL_OL_DBT}\
.venv/bin/dbt deps --project-dir "$pr_dir/src/ol_dbt"
# exec, so the SIGTERM Concourse sends on abort or timeout reaches ol-dbt, which
# then revokes the Vault token in the 10s before SIGKILL.
exec .venv/bin/ol-dbt ci build \\
    --pr "$pr_number" \\
    --base-ref origin/main \\
    --project-dir "$pr_dir/src/ol_dbt" \\
    --summary-file "$summary_file"
"""

TEARDOWN_SCRIPT = f"""\
{SCRIPT_PRELUDE}\
{INSTALL_OL_DBT}\
exec .venv/bin/ol-dbt ci teardown --pr "$pr_number" --project-dir "$pr_dir/src/ol_dbt"
"""


def ol_dbt_task(name: str, script: str, *, summary: bool) -> TaskStep:
    """Run `script` on the dbt-ci pool with main's ol-dbt and the PR checked out.

    :param name: The task name.
    :param script: The bash script, run from the task's working directory.
    :param summary: Whether the task writes summary/summary.md.
    :returns: The task step.
    :rtype: TaskStep
    """
    return TaskStep(
        task=Identifier(name),
        tags=DBT_CI_TAGS,
        timeout=BUILD_TIMEOUT,
        config=TaskConfig(
            platform=Platform.linux,
            # Not the debian-slim tag: ol-dbt diffs the PR with git.
            image_resource=AnonymousResource(
                type=REGISTRY_IMAGE,
                source=RegistryImage(
                    repository="ghcr.io/astral-sh/uv", tag="python3.13-bookworm"
                ),
            ),
            inputs=[
                Input(name=pull_request.name),
                Input(name=ol_data_platform_main.name),
            ],
            outputs=[Output(name="summary")] if summary else None,
            caches=[Cache(path="uv-cache")],
            params={
                "AWS_DEFAULT_REGION": "us-east-1",
                "VAULT_AWS_AUTH_ROLE": "concourse-dbt-ci",
            },
            run=Command(path="bash", args=["-c", script]),
        ),
    )


def set_status(status: str, *, comment: bool) -> PutStep:
    """Set the dbt-ci commit status on the PR, and post the build's summary.

    :param status: SUCCESS, PENDING, FAILURE or ERROR.
    :param comment: Whether to post summary/summary.md, replacing the previous
        build's comment. Only after the build task ran, which writes it.
    :returns: The put step.
    :rtype: PutStep
    """
    params = {
        "path": pull_request.name,
        "status": status,
        "context": STATUS_CONTEXT,
    }
    if comment:
        params |= {
            "comment_file": "summary/summary.md",
            "delete_previous_comments": True,
        }
    # no_get: the implicit get would clone and merge the PR again.
    return PutStep(put=pull_request.name, params=params, no_get=True)


def teardown_then(status: str, *, comment: bool) -> DoStep:
    """Drop whatever the build left of the PR's schemas, then set the status.

    A failed build has usually dropped them itself, but not one that was killed
    (e.g. out of memory) or whose own teardown failed. The try keeps a failed
    teardown from skipping the status.

    :param status: FAILURE or ERROR.
    :param comment: As for set_status.
    :returns: The step.
    :rtype: DoStep
    """
    return DoStep(
        do=[
            TryStep(
                try_=ol_dbt_task("ol-dbt-ci-teardown", TEARDOWN_SCRIPT, summary=False)
            ),
            set_status(status, comment=comment),
        ]
    )


build_job = Job(
    name=Identifier("build-changed-dbt-models"),
    serial=True,
    plan=[
        GetStep(get=pull_request.name, trigger=True, version="every"),
        GetStep(get=ol_data_platform_main.name),
        set_status("PENDING", comment=False),
        ol_dbt_task("ol-dbt-ci-build", BUILD_SCRIPT, summary=True),
    ],
    on_success=set_status("SUCCESS", comment=True),
    on_failure=teardown_then("FAILURE", comment=True),
    on_error=teardown_then("ERROR", comment=False),
    on_abort=teardown_then("ERROR", comment=False),
)

dbt_ci_pipeline = Pipeline(
    resource_types=[pull_request_type],
    resources=[pull_request, ol_data_platform_main],
    jobs=[build_job],
)

if __name__ == "__main__":
    output = pipeline_json_with_user_data(
        dbt_ci_pipeline,
        user_data={
            "description": (
                "Builds each `ol-data-platform` pull request's changed dbt models "
                "on CI StarRocks with `ol-dbt ci build` and reports a `dbt-ci` "
                "commit status."
            ),
            "team": "dbt-ci",
            "category": "data-platform",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(output)
    sys.stdout.write(output)
    sys.stdout.write(
        "\nfly -t cicd-ci -n dbt-ci set-pipeline -p ol-dbt-ci -c definition.json\n"
    )
