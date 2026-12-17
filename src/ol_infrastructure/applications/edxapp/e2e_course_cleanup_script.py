"""Delete the courses the openedx/end-to-end-tests suite created on this install.

Runs inside the CMS image, through ``python manage.py cms shell -c``: the
scheduled job built in ``e2e_course_cleanup.py`` sends this file's text with a
``run(...)`` call appended. Everything at module level is standard library, so
the selection rules can be unit tested without edx-platform; the edx-platform
imports live inside ``run``.

What counts as a suite course. The suite names every course it creates the same
way (src/api/course-factory.ts ``newCourseIdentity``, src/config/run-id.ts):

* org ``E2E`` (``DEFAULT_COURSE_ORG``; the job sets no ``ORG``), or a per-run
  ``E2EAUTHZ<runId>...`` org for the RBAC migration specs;
* number ``E2E`` + run id + slot, upper-cased, where the run id is
  ``Date.now().toString(36)``: 8 base-36 characters that encode when the run
  started;
* run ``e2e``, or a re-run's own run name, so the run is not checked.

A name is a convention, not a tag, so a course is deleted only when all of
these hold:

1. the org and number match the patterns above;
2. the run id decodes to a plausible time (after ``RUN_ID_FLOOR``, not in the
   future);
3. the course was created close to that time (a person who types an
   ``E2E...`` number by hand does not also encode its creation time in it);
4. the run is older than the retention window, so a build that is running,
   or one that just failed and is being looked at, keeps its courses;
5. the key is not in the keep list (the job's own ``COURSE_KEY``);
6. every user with a role or an enrollment in the course is an e2e account
   (username prefix), so a course a real person has touched is left alone.

Deletion is edx-platform's own ``contentstore.utils.delete_course``, the call
behind the ``delete_course`` management command, run in the CMS process so every
``course_deleted`` receiver fires (course overview, search index, block
structures). Split modulestore deletion drops the course index only: the
course's structures stay in Mongo, and ``HistoricalSplitModulestoreCourseIndex``
keeps the index row, so a deleted course can be restored by hand. Its staff and
instructor roles are removed too and have to be granted again.

``delete_course`` also leaves rows keyed by the course behind: enrollments
(``student_courseenrollment``), course modes, ``learning_sequences_*``,
``bookmarks_xblockcache``, ``course_apps_courseappstatus``, the discussion role
and id-mapping tables and ``experiments_experimentdata``, plus documents in the
legacy ``tutor_courseware_content`` search index. This job does not clean them
up, so they grow with every course it deletes.
"""

import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

LOG_PREFIX = "e2e-course-cleanup"

ORG_PATTERN = re.compile(r"^E2E[0-9A-Z]*$")
NUMBER_PATTERN = re.compile(r"^E2E(?P<run_id>[0-9A-Z]{8})[0-9A-Z_.\-]*$")

# The suite's run ids are 8 base-36 characters from 1972 to 2059; anything that
# decodes before the job existed was not made by it.
RUN_ID_FLOOR = datetime(2026, 1, 1, tzinfo=UTC)

# How far a course's creation time may sit from its run id. A run creates its
# courses (re-runs included) within its own duration, which the job caps at
# four hours; the slack allows for clock skew and a restarted task.
CREATED_BEFORE_RUN = timedelta(hours=1)
CREATED_AFTER_RUN = timedelta(hours=12)

# Stop after this many failed or unverified courses in a row rather than
# repeating one fault across the whole backlog.
MAX_CONSECUTIVE_FAILURES = 5

# Pause between deletions so a large backlog doesn't load Studio's databases in
# one burst.
PAUSE_SECONDS = 0.2


@dataclass(frozen=True)
class Candidate:
    """A course the install knows about, with what the rules need to judge it."""

    key: str
    org: str
    number: str
    created: datetime | None


@dataclass(frozen=True)
class Verdict:
    """Whether a candidate is a suite course old enough to delete, and why not."""

    key: str
    run_time: datetime | None
    delete: bool
    reason: str


def run_id_time(number: str) -> datetime | None:
    """Return when the suite run that named this course number started, if any."""
    match = NUMBER_PATTERN.match(number)
    if not match:
        return None
    millis = int(match.group("run_id").lower(), 36)
    return datetime.fromtimestamp(millis / 1000, tz=UTC)


def judge(  # noqa: PLR0911
    candidate: Candidate,
    *,
    now: datetime,
    retention: timedelta,
    keep: frozenset[str],
) -> Verdict:
    """Apply rules 1-5 of the module docstring to one course."""

    def verdict(*, delete: bool, reason: str, run_time: datetime | None = None):
        return Verdict(candidate.key, run_time, delete, reason)

    if candidate.key in keep:
        return verdict(delete=False, reason="keep-list")
    if not ORG_PATTERN.match(candidate.org):
        return verdict(delete=False, reason="not-suite-org")
    run_time = run_id_time(candidate.number)
    if run_time is None:
        return verdict(delete=False, reason="not-suite-number")
    if not RUN_ID_FLOOR <= run_time <= now:
        return verdict(delete=False, reason="implausible-run-id", run_time=run_time)
    if candidate.created is not None and not (
        run_time - CREATED_BEFORE_RUN
        <= candidate.created
        <= run_time + CREATED_AFTER_RUN
    ):
        return verdict(delete=False, reason="created-far-from-run", run_time=run_time)
    if now - run_time < retention:
        return verdict(delete=False, reason="within-retention", run_time=run_time)
    return verdict(delete=True, reason="suite-course", run_time=run_time)


def select(
    candidates: list[Candidate],
    *,
    now: datetime,
    retention: timedelta,
    keep: frozenset[str],
) -> tuple[list[Verdict], list[Verdict]]:
    """Split candidates into suite courses to delete (oldest first) and the rest."""
    verdicts = [
        judge(candidate, now=now, retention=retention, keep=keep)
        for candidate in candidates
    ]
    chosen = sorted(
        (v for v in verdicts if v.delete),
        key=lambda v: (v.run_time, v.key),
    )
    return chosen, [v for v in verdicts if not v.delete]


def foreign_users(usernames: list[str], prefix: str) -> int:
    """Count users that are not e2e accounts (rule 6)."""
    return sum(1 for name in usernames if not name.lower().startswith(prefix))


def describe(error: Exception) -> str:
    """Quote an error's type and message so it stays one logfmt value."""
    return json.dumps(repr(error))


def log(event: str, **fields) -> None:
    """Print one logfmt line; the job's log is the only record of a run."""
    parts = [f"{LOG_PREFIX} {event}"]
    parts.extend(f"{name}={value}" for name, value in fields.items())
    print(" ".join(parts), flush=True)  # noqa: T201


def run(config: dict) -> None:  # noqa: C901, PLR0915
    """Select the suite's old courses on this install and delete them.

    ``config`` is the dict ``cleanup_command`` builds; the defaults live there.
    """
    from cms.djangoapps.contentstore.utils import delete_course  # noqa: PLC0415
    from common.djangoapps.split_modulestore_django.models import (  # noqa: PLC0415
        SplitModulestoreCourseIndex,
    )
    from common.djangoapps.student.models import (  # noqa: PLC0415
        CourseAccessRole,
        CourseEnrollment,
    )
    from django.conf import settings  # noqa: PLC0415
    from openedx.core.djangoapps.content.course_overviews.models import (  # noqa: PLC0415
        CourseOverview,
    )
    from xmodule.modulestore import ModuleStoreEnum  # noqa: PLC0415

    dry_run = config["dry_run"]
    retention = timedelta(hours=config["retention_hours"])
    max_courses = config["max_courses"]
    keep = frozenset(config["keep"])
    user_prefix = config["user_prefix"].lower()

    cms_base = getattr(settings, "CMS_BASE", None)
    if cms_base != config["expected_cms_base"]:
        log(
            "refused",
            reason="unexpected-cms-base",
            cms_base=cms_base,
            expected=config["expected_cms_base"],
        )
        sys.exit(2)

    now = datetime.now(tz=UTC)
    # Every course the install knows of, from both the course index and the
    # overview table, so a course that an interrupted deletion left in one of the
    # two is still found and finished.
    overviews = list(CourseOverview.objects.values_list("id", "created"))
    created_by_key = {str(key): created for key, created in overviews}
    candidates: dict[str, Candidate] = {}
    # The CourseKey objects themselves: delete_course and the CourseKeyField
    # lookups below take keys, not their strings.
    course_keys = {}
    index_keys = SplitModulestoreCourseIndex.objects.values_list("course_id", flat=True)
    for key in [*index_keys, *(key for key, _ in overviews)]:
        key_str = str(key)
        if not key_str.startswith("course-v1:") or key_str in candidates:
            continue
        course_keys[key_str] = key
        candidates[key_str] = Candidate(
            key=key_str,
            org=key.org,
            number=key.course,
            created=created_by_key.get(key_str),
        )
    chosen, rest = select(
        list(candidates.values()), now=now, retention=retention, keep=keep
    )
    held = {
        reason: sum(1 for v in rest if v.reason == reason)
        for reason in sorted({v.reason for v in rest})
    }
    log(
        "selected",
        dry_run=dry_run,
        courses=len(candidates),
        suite_courses_due=len(chosen),
        max_courses=max_courses,
        retention_hours=int(retention.total_seconds() // 3600),
        not_selected=json.dumps(held, separators=(",", ":")),
    )

    def process(key) -> tuple[str, dict]:  # noqa: PLR0911
        """Handle one due course; return the outcome and its log fields.

        Each step has its own ``try``, so that a lost database connection is
        counted and stops the run instead of crashing it, and a deletion that
        worked but could not be checked is not reported as a failed one.
        """
        try:
            users = [
                *CourseAccessRole.objects.filter(course_id=key).values_list(
                    "user__username", flat=True
                ),
                *CourseEnrollment.objects.filter(course_id=key).values_list(
                    "user__username", flat=True
                ),
            ]
        except Exception as error:  # noqa: BLE001
            return "failed", {"step": "user-lookup", "error": describe(error)}
        foreign = foreign_users(users, user_prefix)
        if foreign:
            return "foreign_users", {"reason": "foreign-users", "count": foreign}
        if dry_run:
            return "would_delete", {"users": len(users)}
        try:
            delete_course(key, ModuleStoreEnum.UserID.mgmt_command, False)  # noqa: FBT003
        except Exception as error:  # noqa: BLE001
            return "failed", {"step": "delete", "error": describe(error)}
        try:
            in_index = SplitModulestoreCourseIndex.objects.filter(
                course_id=key
            ).exists()
            in_overview = CourseOverview.objects.filter(id=key).exists()
        except Exception as error:  # noqa: BLE001
            return "unverified", {"step": "check", "error": describe(error)}
        if in_index or in_overview:
            left = [
                *(["index"] if in_index else []),
                *(["overview"] if in_overview else []),
            ]
            return "failed", {"step": "check", "left": ",".join(left)}
        return "deleted", {}

    stats = {
        "deleted": 0,
        "would_delete": 0,
        "foreign_users": 0,
        "failed": 0,
        "unverified": 0,
    }
    consecutive_failures = 0
    for chosen_verdict in chosen:
        # max_courses caps deletions, not courses looked at: a course skipped for
        # its users stays due and sorts first every night, so counting it would
        # let a few such courses use up the whole run. A dry run deletes nothing,
        # so it lists every due course instead of the same oldest few each night.
        # Failed and unverified courses do count, as attempts.
        attempted = stats["deleted"] + stats["failed"] + stats["unverified"]
        if not dry_run and attempted >= max_courses:
            break
        key = course_keys[chosen_verdict.key]
        # Set on every chosen verdict; `or now` only narrows the type.
        run_time = chosen_verdict.run_time or now
        age_hours = int((now - run_time).total_seconds() // 3600)
        started = time.monotonic()
        outcome, fields = process(key)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        stats[outcome] += 1
        log(
            "skip" if outcome == "foreign_users" else outcome.replace("_", "-"),
            key=key,
            age_hours=age_hours,
            **fields,
            ms=elapsed_ms,
        )
        if outcome in {"failed", "unverified"}:
            consecutive_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                log("stopped", reason="consecutive-failures")
                break
        elif outcome != "foreign_users":
            # A skipped course says nothing about whether deletions work.
            consecutive_failures = 0
        if not dry_run and outcome != "foreign_users":
            time.sleep(PAUSE_SECONDS)

    log(
        "done",
        dry_run=dry_run,
        # Still due on the next run: skipped, failed and unverified included.
        remaining_due=len(chosen) - stats["deleted"],
        **stats,
    )
    if stats["failed"] or stats["unverified"]:
        sys.exit(1)
