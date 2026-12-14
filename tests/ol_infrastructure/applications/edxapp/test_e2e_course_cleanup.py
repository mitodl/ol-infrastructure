"""Tests for the e2e course-cleanup CronJob and the script it runs."""

import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ol_infrastructure.applications.edxapp import e2e_course_cleanup_script as script
from ol_infrastructure.applications.edxapp.e2e_course_cleanup import (
    E2ECourseCleanupConfig,
    cleanup_command,
)

EDXAPP_DIR = Path(script.__file__).parent
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
RETENTION = timedelta(hours=72)
KEEP = frozenset({"course-v1:E2E+DemoX+DemoCourse"})


def run_id(at: datetime) -> str:
    """Encode a time the way the suite's getRunId() does, upper-cased."""
    millis = int(at.timestamp() * 1000)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while millis:
        millis, rem = divmod(millis, 36)
        out = digits[rem] + out
    return out.upper()


def candidate(
    org: str, number: str, run: str = "e2e", created: datetime | None = None
) -> script.Candidate:
    return script.Candidate(f"course-v1:{org}+{number}+{run}", org, number, created)


def verdict(c: script.Candidate) -> script.Verdict:
    return script.judge(c, now=NOW, retention=RETENTION, keep=KEEP)


OLD_RUN = NOW - timedelta(days=10)
OLD_ID = run_id(OLD_RUN)


def test_run_id_decodes_to_the_run_start():
    """Run ids seen on mitxonline QA decode to their builds' start times."""
    # nightly #22 started 2026-12-11 06:15 UTC; its suite run id is MXILEOTY.
    started = script.run_id_time("E2EMXILEOTYW0C")
    assert started is not None
    assert started.strftime("%Y-%m-%d %H:%M") == "2026-12-11 06:16"
    assert script.run_id_time("DemoX") is None
    assert script.run_id_time("E2ESHORT") is None


@pytest.mark.parametrize(
    ("org", "number", "run"),
    [
        ("E2E", f"E2E{OLD_ID}W0C", "e2e"),  # worker content course
        ("E2E", f"E2E{OLD_ID}A7A4118R0", "e2e"),  # per-test authoring course
        ("E2E", f"E2E{OLD_ID}W1", "rerun"),  # a re-run keeps the number
        (f"E2EAUTHZ{OLD_ID}M0R0", f"E2E{OLD_ID}M0R0", "e2e"),  # per-run RBAC org
    ],
)
def test_suite_courses_past_retention_are_deleted(org, number, run):
    v = verdict(candidate(org, number, run, created=OLD_RUN + timedelta(minutes=20)))
    assert v.delete, v.reason
    assert v.run_time is not None


@pytest.mark.parametrize(
    ("c", "reason"),
    [
        # The job's own COURSE_KEY, on the keep list.
        (candidate("E2E", "DemoX", "DemoCourse"), "keep-list"),
        # A real course.
        (candidate("MITx", "14.100x", "1T2027"), "not-suite-org"),
        # A course in org E2E that someone named by hand.
        (candidate("E2E", "MANUAL1", "2026"), "not-suite-number"),
        # An E2E number whose 8 characters are a word, not a timestamp: it
        # decodes to 2043.
        (candidate("E2E", "E2ETEST2026X"), "implausible-run-id"),
        # Looks like a suite course, but was created weeks away from the time
        # its number encodes.
        (
            candidate("E2E", f"E2E{OLD_ID}W0C", created=OLD_RUN + timedelta(days=20)),
            "created-far-from-run",
        ),
        # A suite course from a run still inside the retention window.
        (
            candidate(
                "E2E",
                f"E2E{run_id(NOW - timedelta(hours=5))}W0C",
                created=NOW - timedelta(hours=5),
            ),
            "within-retention",
        ),
    ],
)
def test_courses_that_are_not_deleted(c, reason):
    v = verdict(c)
    assert not v.delete
    assert v.reason == reason


def test_a_course_without_an_overview_is_judged_by_its_run_id():
    """Index-only leftovers of an interrupted deletion are still finished."""
    assert verdict(candidate("E2E", f"E2E{OLD_ID}W0C", created=None)).delete


def test_select_returns_oldest_first():
    newer = NOW - timedelta(days=4)
    courses = [
        candidate("E2E", f"E2E{run_id(newer)}W0C", created=newer),
        candidate("MITx", "14.100x", "1T2027"),
        candidate("E2E", f"E2E{OLD_ID}W0C", created=OLD_RUN),
    ]
    chosen, rest = script.select(courses, now=NOW, retention=RETENTION, keep=KEEP)
    assert [v.key for v in chosen] == [courses[2].key, courses[0].key]
    assert [v.reason for v in rest] == ["not-suite-org"]


def test_foreign_users_counts_non_e2e_accounts():
    names = ["e2e_0123456789ab", "e2e-admin-rc", "E2Epro0a1b2c3d4e5f", "jsmith"]
    assert script.foreign_users(names, "e2e") == 1
    assert script.foreign_users(names[:3], "e2e") == 0


def test_command_runs_the_script_in_a_cms_shell():
    config = E2ECourseCleanupConfig(
        expected_cms_base="studio.example.com", keep=list(KEEP), dry_run=True
    )
    command = cleanup_command(config)
    assert command[:5] == ["python", "manage.py", "cms", "shell", "--command"]
    source = command[5]
    compile(source, "e2e_course_cleanup", "exec")
    params = json.loads(source.rsplit("json.loads(", 1)[1].rsplit(")", 2)[0][1:-1])
    assert params["dry_run"] is True
    assert params["expected_cms_base"] == "studio.example.com"
    assert params["keep"] == ["course-v1:E2E+DemoX+DemoCourse"]


def test_retention_cannot_go_below_a_day():
    with pytest.raises(ValidationError):
        E2ECourseCleanupConfig(
            expected_cms_base="studio.example.com", retention_hours=6
        )


def test_unknown_config_keys_are_rejected():
    """A misspelt key (here dry_run) fails the deploy instead of being ignored."""
    with pytest.raises(ValidationError):
        E2ECourseCleanupConfig.model_validate(
            {"expected_cms_base": "studio.example.com", "dryrun": False}
        )


def test_only_mitxonline_qa_enables_the_job():
    """A production stack must never delete courses by name pattern."""
    enabled = sorted(
        path.name
        for path in EDXAPP_DIR.glob("Pulumi.*.yaml")
        if "edxapp:e2e_course_cleanup"
        in (yaml.safe_load(path.read_text()).get("config") or {})
    )
    assert enabled == ["Pulumi.mitxonline.QA.yaml"]


def test_qa_config_is_valid_and_targets_rc():
    config = yaml.safe_load((EDXAPP_DIR / "Pulumi.mitxonline.QA.yaml").read_text())
    cleanup = E2ECourseCleanupConfig.model_validate(
        config["config"]["edxapp:e2e_course_cleanup"]
    )
    assert cleanup.expected_cms_base == "studio.courses.rc.learn.mit.edu"
    assert "course-v1:E2E+DemoX+DemoCourse" in cleanup.keep


class _Key:
    """Enough of a CourseKey for run(): org, course and its string."""

    def __init__(self, org: str, course: str, run: str) -> None:
        self.org, self.course, self.run = org, course, run

    def __str__(self) -> str:
        return f"course-v1:{self.org}+{self.course}+{self.run}"

    def __eq__(self, other: object) -> bool:
        return str(self) == str(other)

    def __hash__(self) -> int:
        return hash(str(self))


class _QuerySet(list):
    def values_list(self, *_fields, flat=False):  # noqa: ARG002
        return _QuerySet(self)

    def exists(self) -> bool:
        return bool(self)


class _Manager:
    """The few ORM calls run() makes, over {key: (created, role usernames)}."""

    def __init__(self, kind: str, courses: dict) -> None:
        self.kind, self.courses = kind, courses

    def values_list(self, *_fields, flat=False):
        if self.kind == "overview" and not flat:
            return _QuerySet((key, c[0]) for key, c in self.courses.items())
        return _QuerySet(self.courses)

    def filter(self, **lookup):
        key = lookup.get("course_id") or lookup.get("id")
        if self.kind in {"index", "overview"}:
            return _QuerySet([key] if key in self.courses else [])
        if self.kind == "role" and key in self.courses:
            return _QuerySet(self.courses[key][1])
        return _QuerySet()


def _stub_cms(monkeypatch, courses: dict) -> list:
    """Stand in for the edx-platform modules run() imports; return deletions."""
    deleted: list = []

    def delete_course(key, _user_id, _keep_instructors):
        deleted.append(key)
        courses.pop(key)

    def model(kind: str) -> type:
        return type(kind, (), {"objects": _Manager(kind, courses)})

    modules = {
        "cms.djangoapps.contentstore.utils": {"delete_course": delete_course},
        "common.djangoapps.split_modulestore_django.models": {
            "SplitModulestoreCourseIndex": model("index")
        },
        "common.djangoapps.student.models": {
            "CourseAccessRole": model("role"),
            "CourseEnrollment": model("enrollment"),
        },
        "django.conf": {"settings": types.SimpleNamespace(CMS_BASE="studio.x")},
        "openedx.core.djangoapps.content.course_overviews.models": {
            "CourseOverview": model("overview")
        },
        "xmodule.modulestore": {
            "ModuleStoreEnum": types.SimpleNamespace(
                UserID=types.SimpleNamespace(mgmt_command=-1)
            )
        },
    }
    for name, attrs in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(script.time, "sleep", lambda _s: None)
    return deleted


def _suite_courses(users_per_course: list[list[str]]) -> dict:
    """Due suite courses, oldest first, each with the given role usernames."""
    start = datetime.now(tz=UTC) - timedelta(days=30)
    courses = {}
    for i, users in enumerate(users_per_course):
        run_start = start + timedelta(minutes=i)
        key = _Key("E2E", f"E2E{run_id(run_start)}W{i}", "e2e")
        courses[key] = (run_start, users)
    return courses


def _run(*, dry_run: bool, max_courses: int) -> None:
    script.run(
        {
            "expected_cms_base": "studio.x",
            "dry_run": dry_run,
            "retention_hours": 72,
            "max_courses": max_courses,
            "keep": [],
        }
    )


def _summary(output: str) -> str:
    return next(line for line in output.splitlines() if " done " in line)


def test_a_run_deletes_at_most_max_courses_oldest_first(monkeypatch, capsys):
    courses = _suite_courses([["e2e_x"]] * 5)
    oldest = list(courses)[:2]
    deleted = _stub_cms(monkeypatch, courses)

    _run(dry_run=False, max_courses=2)

    assert deleted == oldest
    summary = _summary(capsys.readouterr().out)
    assert "deleted=2 " in summary
    assert "remaining_due=3 " in summary


def test_courses_skipped_for_their_users_do_not_use_up_the_cap(monkeypatch, capsys):
    # The oldest suite courses have a real user, so they are skipped every night
    # and always sort first. They must not stop the clean ones being deleted,
    # and they still count as due.
    courses = _suite_courses([["e2e_x", "jsmith"]] * 3 + [["e2e_x"]] * 3)
    clean = list(courses)[3:]
    deleted = _stub_cms(monkeypatch, courses)

    _run(dry_run=False, max_courses=3)

    assert deleted == clean
    summary = _summary(capsys.readouterr().out)
    assert "foreign_users=3 " in summary
    assert "remaining_due=3 " in summary


def test_a_dry_run_lists_every_due_course_and_deletes_none(monkeypatch, capsys):
    courses = _suite_courses([["e2e_x"]] * 5)
    deleted = _stub_cms(monkeypatch, courses)

    _run(dry_run=True, max_courses=2)

    assert deleted == []
    output = capsys.readouterr().out
    assert output.count(" would-delete ") == 5
    assert "remaining_due=5 " in _summary(output)


def test_an_empty_user_prefix_is_rejected():
    """An empty prefix matches every username, which would turn rule 6 off."""
    with pytest.raises(ValidationError):
        E2ECourseCleanupConfig(expected_cms_base="studio.example.com", user_prefix="")
