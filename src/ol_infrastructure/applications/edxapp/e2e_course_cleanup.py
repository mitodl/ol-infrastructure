"""Daily deletion of the courses the end-to-end test job creates on a stage.

The Concourse e2e jobs (``ol_concourse/pipelines/open_edx/edx_platform_v3/e2e.py``)
run openedx/end-to-end-tests against a stage after each deploy and nightly. Each
run creates about 75 courses in Studio and deletes none: Open edX has no API to
delete a course, and the suite leaves purging to the operator of a long-lived
install. Without this job they pile up (2,607 on mitxonline QA by 2026-12-11,
72% of its courses).

This builds a CronJob on the CMS app that runs ``e2e_course_cleanup_script.py``
in the CMS image. It exists only on a stack that sets
``edxapp:e2e_course_cleanup``; see ``E2ECourseCleanupConfig`` for the keys. The
script's docstring says how it tells suite courses from everything else.
"""

import json
from pathlib import Path
from typing import Annotated

from pulumi import Config
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ol_infrastructure.components.services.k8s import (
    OLApplicationK8sScheduledJobConfig,
)

SCRIPT_PATH = Path(__file__).parent / "e2e_course_cleanup_script.py"

JOB_NAME = "delete-e2e-courses"

# A key in any other shape would match no course and so protect nothing.
CourseKeyString = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        pattern=r"^course-v1:[\w\-~.:]+\+[\w\-~.:]+\+[\w\-~.:]+$",
    ),
]


class E2ECourseCleanupConfig(BaseModel):
    """The ``edxapp:e2e_course_cleanup`` stack config."""

    model_config = ConfigDict(extra="forbid")

    expected_cms_base: str = Field(
        description=(
            "The stage's CMS_BASE. The script refuses to run anywhere else, so a "
            "config copied to another stack does nothing until this is changed too."
        )
    )
    schedule: str = Field(
        default="0 4 * * *",
        description=(
            "Cron schedule (UTC). The default runs before the nightly e2e job's "
            "06:00-07:00 UTC start window (e2e.py)."
        ),
    )
    retention_hours: int = Field(
        default=72,
        ge=24,
        description=(
            "Keep a run's courses this long, so a running build keeps its courses "
            "and a failed one can still be looked at (72h covers a weekend)."
        ),
    )
    max_courses: int = Field(
        default=200,
        ge=1,
        # Tied to active_deadline_seconds below; raise them together.
        le=500,
        description=(
            "Most courses deleted in one run; the rest wait for the next. A dry run "
            "lists every due course."
        ),
    )
    dry_run: bool = Field(
        default=True,
        description="Log what would be deleted and delete nothing.",
    )
    keep: list[CourseKeyString] = Field(
        default_factory=list,
        description="Course keys never to delete, e.g. the e2e job's COURSE_KEY.",
    )
    user_prefix: str = Field(
        default="e2e",
        # An empty prefix matches every username and turns the check off.
        min_length=1,
        description=(
            "Username prefix of the suite's accounts. A course in which any other "
            "user has a role or an enrollment is skipped."
        ),
    )
    suspend: bool = Field(
        default=False, description="Create the CronJob but do not schedule it."
    )


def cleanup_command(config: E2ECourseCleanupConfig) -> list[str]:
    """Build the command that runs the cleanup script in a CMS Django shell."""
    params = json.dumps(
        {
            "expected_cms_base": config.expected_cms_base,
            "retention_hours": config.retention_hours,
            "max_courses": config.max_courses,
            "dry_run": config.dry_run,
            "keep": config.keep,
            "user_prefix": config.user_prefix,
        },
        sort_keys=True,
    )
    script = SCRIPT_PATH.read_text()
    return [
        "python",
        "manage.py",
        "cms",
        "shell",
        "--command",
        f"{script}\nrun(json.loads({params!r}))\n",
    ]


def e2e_course_cleanup_jobs(
    edxapp_config: Config,
    *,
    resource_requests: dict[str, str],
    resource_limits: dict[str, str],
) -> list[OLApplicationK8sScheduledJobConfig]:
    """Return the cleanup CronJob for this stack, or none if it is not configured."""
    raw = edxapp_config.get_object("e2e_course_cleanup")
    if not raw:
        return []
    config = E2ECourseCleanupConfig.model_validate(raw)
    return [
        OLApplicationK8sScheduledJobConfig(
            name=JOB_NAME,
            schedule=config.schedule,
            command=cleanup_command(config),
            resource_requests=resource_requests,
            resource_limits=resource_limits,
            # A failed run is reported, not retried: the next day's run picks up
            # whatever is left, and a retry would repeat the same fault at once.
            backoff_limit=0,
            # max_courses bounds the work: at its limit of 500, three hours
            # allows about 20 s per course.
            active_deadline_seconds=3 * 60 * 60,
            suspend=config.suspend,
        )
    ]
