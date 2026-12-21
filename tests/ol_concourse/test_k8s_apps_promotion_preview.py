"""Guard the QA job's Production preview and the release issue it composes.

The QA job of a release-workflow app previews the Production stack and folds
that diff, plus the app checklist, into the one release issue the gate waits
on. These tests pin where those steps sit in the generated plan, that the
Production job is unchanged apart from its serial group, and what the script
that makes the decision does.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bridge.settings.apps import APPS, release_kind, release_resource_workflow
from ol_concourse.pipelines.infrastructure.k8s_apps.pipeline import (
    _CLASSIFY_SCRIPT,
    CACHE_BUST_TASK_NAME,
    CLASSIFY_TASK_NAME,
    build_app_pipeline,
)
from ol_concourse.pipelines.infrastructure.k8s_apps.scripts import (
    assert_gate_names_deploy,
    classify_promotion,
)
from tests.ol_concourse.git_helpers import run_git as _git
from tests.ol_concourse.legacy_app import legacy_app  # noqa: F401

APP = "ol-analytics-api"
PULUMI = f"pulumi-ol-application-{APP}"
DOCKER_TAG_ENV = "OL_ANALYTICS_API_DOCKER_TAG"
DOCKER_SHA_ENV = "OL_ANALYTICS_API_DOCKER_SHA"
RELEASE_VERSION_ENV = "OL_ANALYTICS_API_RELEASE_VERSION"
RELEASE_IMAGE = f"{APP}-app-release-ecr-image"
RELEASE_APPS = [
    app for app in APPS if release_resource_workflow(app) and release_kind(app) == "k8s"
]
VERSION = "2026.10.2.1"
LIVE = "2026.10.1.1"
SHA = "c" * 40
MARKER = f"<!-- ol-infrastructure-revision: {SHA} -->"


def _job(app_name: str, job_suffix: str) -> dict[str, Any]:
    pipeline = json.loads(build_app_pipeline(app_name).model_dump_json())
    # The full name, not a suffix: an app's static frontend jobs also end in
    # "-qa" and "-production".
    name = f"deploy-ol-application-{app_name}{job_suffix}"
    (job,) = [j for j in pipeline["jobs"] if j["name"] == name]
    return job


def _index(plan: list[dict[str, Any]], key: str, name: str, nth: int = 0) -> int:
    matches = [i for i, step in enumerate(plan) if step.get(key) == name]
    if len(matches) <= nth:
        steps = [next(iter(step.items())) for step in plan]
        msg = f"no {key!r} step #{nth} named {name!r}; steps are {steps}"
        raise AssertionError(msg)
    return matches[nth]


def test_qa_previews_production_then_posts_the_issue():
    """Preview, then a fresh read of Production, then classify, issue, RC finish."""
    plan = _job(APP, "-qa")["plan"]

    qa_up = _index(plan, "put", PULUMI, 0)
    preview = _index(plan, "put", PULUMI, 1)
    bust = _index(plan, "task", CACHE_BUST_TASK_NAME)
    current = _index(plan, "get", f"{APP}-release-current")
    classify = _index(plan, "task", CLASSIFY_TASK_NAME)
    issue = _index(plan, "put", f"{APP}-release-issue")
    finish = _index(plan, "put", f"{APP}-deployment-rc", 1)

    assert qa_up < preview < bust < current < classify < issue < finish


def test_qa_preview_is_a_production_preview_at_the_cut_version():
    """It previews what Production would deploy: the latest cut version."""
    plan = _job(APP, "-qa")["plan"]
    preview = plan[_index(plan, "put", PULUMI, 1)]

    assert preview["params"]["stack_name"] == "Production"
    assert preview["params"]["preview"] is True
    assert preview["params"]["env_os"][DOCKER_SHA_ENV] == "((.:image_digest))"
    assert DOCKER_TAG_ENV not in preview["params"]["env_os"]
    assert preview["params"]["env_os"][RELEASE_VERSION_ENV] == "((.:image_tag))"
    assert preview["get_params"]["summary_file"] == "preview_summary.md"
    assert preview["get_params"]["preview_stack"] == "Production"
    assert preview["get_params"]["read_outputs"] is False
    assert preview["inputs"] == "all"
    # Fail-closed: nothing may swallow a failed preview.
    assert not any("try" in step for step in plan)


def test_qa_still_deploys_the_cut_version_to_qa():
    """The Production preview does not change what the QA deploy itself does."""
    plan = _job(APP, "-qa")["plan"]
    qa_up = plan[_index(plan, "put", PULUMI, 0)]

    assert qa_up["params"]["stack_name"] == "QA"
    assert qa_up["params"]["env_os"][DOCKER_SHA_ENV] == "((.:image_digest))"
    assert DOCKER_TAG_ENV not in qa_up["params"]["env_os"]
    assert qa_up["params"]["env_os"][RELEASE_VERSION_ENV] == "((.:image_tag))"


def test_production_state_is_read_with_a_cache_busting_get():
    """Concourse caches a get by version and params, so the params must vary."""
    plan = _job(APP, "-qa")["plan"]
    current = plan[_index(plan, "get", f"{APP}-release-current")]
    bust_var = plan[_index(plan, "load_var", "cache_bust")]

    assert current["resource"] == f"{APP}-release"
    assert current["params"] == {"cache_bust": "((.:cache_bust))"}
    assert bust_var["file"] == "cache-bust/value"
    assert _index(plan, "load_var", "cache_bust") < _index(
        plan, "get", f"{APP}-release-current"
    )


def test_classify_reads_the_fresh_production_state_and_the_preview():
    """The classify task is wired to the fresh Production state and the preview."""
    plan = _job(APP, "-qa")["plan"]
    task = plan[_index(plan, "task", CLASSIFY_TASK_NAME)]
    params = task["config"]["params"]

    assert params["VERSION_FILE"] == f"{APP}-release/version"
    assert params["PRODUCTION_VERSION_FILE"] == (
        f"{APP}-release-current/production_version"
    )
    assert params["PRODUCTION_STATE_FILE"] == f"{APP}-release-current/production_state"
    assert params["PREVIEW_SUMMARY_FILE"] == f"{PULUMI}/preview_summary.md"
    assert params["NO_CHANGES_MARKER_FILE"] == f"{PULUMI}/preview_summary.md.no-changes"


def test_classify_reads_the_ol_infra_commit_qa_previewed():
    """The commit in the body is the checkout the Production preview ran from."""
    plan = _job(APP, "-qa")["plan"]
    task = plan[_index(plan, "task", CLASSIFY_TASK_NAME)]
    params = task["config"]["params"]
    code_get = _index(plan, "get", f"ol-infra-{APP}")

    assert code_get < _index(plan, "put", PULUMI, nth=1)
    assert params["INFRA_REF_FILE"] == f"ol-infra-{APP}/.git/ref"
    assert params["INFRA_REPO_URL"] == "https://github.com/mitodl/ol-infrastructure"
    assert f"ol-infra-{APP}" in {i["name"] for i in task["config"]["inputs"]}


def test_issue_put_carries_the_composed_body_and_skip_marker():
    """The issue put posts the composed body, or nothing when there is none."""
    plan = _job(APP, "-qa")["plan"]
    issue = plan[_index(plan, "put", f"{APP}-release-issue")]

    assert issue["params"] == {
        "body_file": "promotion/body.md",
        "labels": ["ops:release"],
        "title_template": "((.:promotion_title))",
        "skip_if_file": "promotion/skip",
        "skip_if_tag_missing": "((.:release_tag))",
        "carry_checks_unless_labeled": ["ops:abandoned", "abandoned"],
    }
    # An issue that does not exist must not auto-close: closing approves it.
    assert "close_if_file" not in issue["params"]


def test_issue_put_loads_the_release_tag_classify_wrote():
    """The tag the put checks is the one classify-promotion named."""
    plan = _job(APP, "-qa")["plan"]
    load = plan[_index(plan, "load_var", "release_tag")]

    assert load["file"] == "promotion/release_tag"
    assert (
        _index(plan, "task", CLASSIFY_TASK_NAME)
        < _index(plan, "load_var", "release_tag")
        < _index(plan, "put", f"{APP}-release-issue")
    )


def test_production_deploys_the_cut_version_the_gate_names():
    """The gate assertion binds the version, so Production needs no resolution."""
    plan = _job(APP, "-production")["plan"]
    up = plan[_index(plan, "put", PULUMI)]

    assert up["params"]["env_os"][DOCKER_SHA_ENV] == "((.:image_digest))"
    assert DOCKER_TAG_ENV not in up["params"]["env_os"]
    assert up["params"]["env_os"][RELEASE_VERSION_ENV] == "((.:image_tag))"
    assert not any(step.get("task") == CLASSIFY_TASK_NAME for step in plan)
    assert not any(step.get("task") == CACHE_BUST_TASK_NAME for step in plan)


@pytest.mark.parametrize(
    ("job_suffix", "passed"),
    [
        ("-qa", [f"build-{APP}-release-image"]),
        ("-production", [f"deploy-ol-application-{APP}-qa"]),
    ],
)
def test_release_deploys_pin_the_image_digest_qa_ran(job_suffix, passed):
    """Deploy the pushed digest, not the calver tag.

    Abandoning a release deletes its tag, so a same-day re-cut gets the same
    version and overwrites the same image tag. A tag-pinned pod spec would not
    change, nothing would roll out, and RC would keep the abandoned build.
    Production's image get is passed through QA, so it deploys the digest QA
    ran.
    """
    plan = _job(APP, job_suffix)["plan"]
    image_get = _index(plan, "get", RELEASE_IMAGE)
    load = _index(plan, "load_var", "image_digest")

    assert plan[image_get]["passed"] == passed
    assert plan[load]["file"] == f"{RELEASE_IMAGE}/digest"
    assert image_get < load < _index(plan, "put", PULUMI)


def test_qa_and_production_share_the_production_stack_serial_group():
    """A Production preview takes the stack lock a real deploy needs."""
    qa = _job(APP, "-qa")
    production = _job(APP, "-production")

    shared = f"ol-application-{APP}-production"
    assert shared in qa["serial_groups"]
    assert production["serial_groups"] == [shared]


@pytest.mark.parametrize("app_name", RELEASE_APPS)
def test_every_release_workflow_app_gets_the_preview(app_name):
    """Each app on the release-resource workflow gets the new steps."""
    plan = _job(app_name, "-qa")["plan"]
    assert _index(plan, "task", CLASSIFY_TASK_NAME) > 0


def test_legacy_pipelines_are_untouched(legacy_app):  # noqa: F811
    """Legacy pipelines have no release issue, so they get none of it."""
    pipeline = json.dumps(json.loads(build_app_pipeline(legacy_app).model_dump_json()))
    assert CLASSIFY_TASK_NAME not in pipeline
    assert CACHE_BUST_TASK_NAME not in pipeline
    assert "serial_groups" not in pipeline


@pytest.mark.parametrize(
    ("version", "production", "state", "expected"),
    [
        # Cut and not yet live: the release waiting for approval.
        (VERSION, LIVE, "known", True),
        # Already live: nothing new to approve.
        (LIVE, LIVE, "known", False),
        # Never deployed: the first release.
        (VERSION, "", "none", True),
    ],
)
def test_is_new_release(version, production, state, expected):
    """A release is new unless Production already runs this exact version."""
    assert classify_promotion.is_new_release(version, production, state) is expected


@pytest.mark.parametrize(
    ("version", "production", "state"),
    [
        (VERSION, "", "unknown"),
        (VERSION, "", ""),
        (VERSION, "", "garbage"),
        # `known` with no version is a contradiction, not a free pass.
        (VERSION, "", "known"),
        ("", LIVE, "known"),
    ],
)
def test_is_new_release_refuses_to_guess(version, production, state):
    """An undeterminable Production state raises instead of guessing."""
    with pytest.raises(ValueError, match=r"could not tell|no version"):
        classify_promotion.is_new_release(version, production, state)


@pytest.mark.parametrize(
    ("new_release", "has_diff", "title", "skip"),
    [
        (True, True, f"Release {APP} {VERSION}", False),
        (True, False, f"Release {APP} {VERSION}", False),
        (False, True, f"Release {APP} infrastructure @ {VERSION}", False),
        (False, False, "", True),
    ],
)
def test_classify_covers_the_four_rows(new_release, has_diff, title, skip):
    """The four rows of the promotion table map to a title and a skip flag."""
    assert classify_promotion.classify(
        APP, VERSION, new_release=new_release, has_diff=has_diff
    ) == (title, skip)


def _classify(  # noqa: PLR0913
    tmp_path: Path,
    *,
    production: str,
    state: str,
    summary: str | None,
    no_changes: bool,
    version: str = VERSION,
    revision: str = SHA,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    (tmp_path / "version").write_text(version + "\n")
    (tmp_path / "ref").write_text(revision + "\n")
    (tmp_path / "production_version").write_text(production)
    (tmp_path / "production_state").write_text(state)
    (tmp_path / "checklist.md").write_text(f"## Release {version}\n\n- [ ] a by b\n")
    if summary is not None:
        (tmp_path / "preview_summary.md").write_text(summary)
    if no_changes:
        (tmp_path / "preview_summary.md.no-changes").write_text("")
    out = tmp_path / "promotion"
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _CLASSIFY_SCRIPT],
        env={
            **os.environ,
            "APP_NAME": APP,
            "VERSION_FILE": str(tmp_path / "version"),
            "PRODUCTION_VERSION_FILE": str(tmp_path / "production_version"),
            "PRODUCTION_STATE_FILE": str(tmp_path / "production_state"),
            "CHECKLIST_FILE": str(tmp_path / "checklist.md"),
            "PREVIEW_SUMMARY_FILE": str(tmp_path / "preview_summary.md"),
            "NO_CHANGES_MARKER_FILE": str(tmp_path / "preview_summary.md.no-changes"),
            "INFRA_REF_FILE": str(tmp_path / "ref"),
            "INFRA_REPO_URL": "https://github.com/mitodl/ol-infrastructure",
            "OUTPUT_DIR": str(out),
            **(extra_env or {}),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, out


def test_classify_release_with_a_diff_leads_with_the_checklist(tmp_path):
    """The checklist leads, after the hidden marker, so its header shows first."""
    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    marker, rest = body.split("\n\n", 1)
    assert marker == MARKER
    assert rest.startswith(f"## Release {VERSION}")
    assert "+ 1 to update" in body
    assert not (out / "skip").exists()
    # The put posts it only while the release is still alive.
    assert (out / "release_tag").read_text() == VERSION


def test_classify_release_without_a_diff_says_so(tmp_path):
    """A release with an empty diff still posts, stating there is no diff."""
    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="No changes.",
        no_changes=True,
    )

    assert result.returncode == 0, result.stderr
    assert "No infrastructure changes" in (out / "body.md").read_text()
    assert (out / "title").read_text() == f"Release {APP} {VERSION}"


def test_classify_a_finished_release_after_a_rollback_is_still_gated(tmp_path):
    """Production rolled back past a finished release: it is waiting again.

    Finishing deleted its branch but kept its tag, so the put must check the
    tag; a branch check would post nothing and the release could not ship.
    """
    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
    )

    assert result.returncode == 0, result.stderr
    assert (out / "title").read_text() == f"Release {APP} {VERSION}"
    assert (out / "release_tag").read_text() == VERSION
    assert not (out / "skip").exists()


def test_classify_first_release_is_a_release(tmp_path):
    """Production never deployed: the release is new even with no live version."""
    result, out = _classify(
        tmp_path, production="", state="none", summary="+ 3 to create", no_changes=False
    )

    assert result.returncode == 0, result.stderr
    assert (out / "title").read_text() == f"Release {APP} {VERSION}"


def test_classify_infrastructure_only_has_no_checklist(tmp_path):
    """An infrastructure-only issue shows the diff, not a stale checklist."""
    result, out = _classify(
        tmp_path,
        production=VERSION,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    assert "## Release" not in body
    assert "+ 1 to update" in body
    assert (out / "title").read_text() == f"Release {APP} infrastructure @ {VERSION}"
    # An infrastructure-only issue names the live release: no check.
    assert (out / "release_tag").read_text() == ""


def test_classify_nothing_to_approve_writes_the_skip_marker(tmp_path):
    """Row four posts nothing: the skip marker is written, no body is."""
    result, out = _classify(
        tmp_path,
        production=VERSION,
        state="known",
        summary="No changes.",
        no_changes=True,
    )

    assert result.returncode == 0, result.stderr
    assert (out / "skip").exists()
    assert not (out / "body.md").exists()
    # load_var still needs both files to read.
    assert (out / "title").exists()
    assert (out / "release_tag").read_text() == ""


def test_classify_fails_closed_when_production_is_unknown(tmp_path):
    """An unreadable Production must not become a release issue or a skip."""
    result, out = _classify(
        tmp_path, production="", state="unknown", summary="x", no_changes=False
    )

    assert result.returncode != 0
    assert "could not tell" in result.stderr
    assert not (out / "title").exists()


def test_classify_fails_closed_without_a_preview_summary(tmp_path):
    """A preview that left no summary must not be read as no changes."""
    result, out = _classify(
        tmp_path, production=LIVE, state="known", summary=None, no_changes=False
    )

    assert result.returncode != 0
    assert "left no summary" in result.stderr
    assert not (out / "title").exists()


@pytest.mark.parametrize(("production", "no_changes"), [(LIVE, True), (VERSION, False)])
def test_classify_body_opens_with_the_previewed_revision(
    tmp_path, production, no_changes
):
    """Every posted body names the previewed commit first.

    First, because the issue put truncates an oversized body from the end. The
    Production job's gate check refuses to deploy any other commit under it.
    """
    result, out = _classify(
        tmp_path,
        production=production,
        state="known",
        summary="+ 1 to update",
        no_changes=no_changes,
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    assert body.startswith(MARKER + "\n")
    assert f"/commit/{SHA})" in body
    assert assert_gate_names_deploy.approved_revision(body) == SHA


def test_classify_fails_closed_without_a_commit_sha(tmp_path):
    """An issue that cannot name its commit could never be deployed; post none."""
    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
        revision="main",
    )

    assert result.returncode != 0
    assert "not a full commit SHA" in result.stderr
    assert not (out / "title").exists()


def _classify_tag_only(
    tmp_path: Path, *, production: str, state: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run classify for a tag-only release: no preview, no ol-infrastructure."""
    (tmp_path / "version").write_text(VERSION + "\n")
    (tmp_path / "production_version").write_text(production)
    (tmp_path / "production_state").write_text(state)
    checklist = f"## Release {VERSION}\n\n- [ ] a by b\n"
    (tmp_path / "checklist.md").write_text(checklist)
    out = tmp_path / "promotion"
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _CLASSIFY_SCRIPT],
        env={
            **os.environ,
            "APP_NAME": APP,
            "VERSION_FILE": str(tmp_path / "version"),
            "PRODUCTION_VERSION_FILE": str(tmp_path / "production_version"),
            "PRODUCTION_STATE_FILE": str(tmp_path / "production_state"),
            "CHECKLIST_FILE": str(tmp_path / "checklist.md"),
            "OUTPUT_DIR": str(out),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, out


@pytest.mark.parametrize(("production", "state"), [(LIVE, "known"), ("", "none")])
def test_classify_tag_only_release_is_the_checklist_alone(tmp_path, production, state):
    """No preview, so no marker and no infrastructure section."""
    result, out = _classify_tag_only(tmp_path, production=production, state=state)

    assert result.returncode == 0, result.stderr
    assert (out / "title").read_text() == f"Release {APP} {VERSION}"
    assert (out / "body.md").read_text() == f"## Release {VERSION}\n\n- [ ] a by b\n"
    assert (out / "release_tag").read_text() == VERSION
    assert not (out / "skip").exists()


def test_classify_tag_only_release_already_in_production_posts_nothing(tmp_path):
    """There is no infrastructure-only issue for a tag-only release."""
    result, out = _classify_tag_only(tmp_path, production=VERSION, state="known")

    assert result.returncode == 0, result.stderr
    assert (out / "skip").exists()
    assert not (out / "body.md").exists()
    assert (out / "release_tag").read_text() == ""


def test_classify_tag_only_still_fails_closed_when_production_is_unknown(tmp_path):
    result, out = _classify_tag_only(tmp_path, production="", state="unknown")

    assert result.returncode != 0
    assert "could not tell" in result.stderr
    assert not (out / "title").exists()


def test_classify_reads_the_ol_infra_history_since_production_was_deployed():
    """The checklist is built from the checkout, its watched paths, and the
    commit the Pulumi resource says Production was last deployed from.
    """
    pipeline = json.loads(build_app_pipeline(APP).model_dump_json())
    (infra,) = [r for r in pipeline["resources"] if r["name"] == f"ol-infra-{APP}"]
    plan = _job(APP, "-qa")["plan"]
    params = plan[_index(plan, "task", CLASSIFY_TASK_NAME)]["config"]["params"]

    assert params["INFRA_REPO_DIR"] == f"ol-infra-{APP}"
    assert json.loads(params["INFRA_PATHS"]) == infra["source"]["paths"]
    assert params["DEPLOYED_REVISION_FILE"] == (
        f"{PULUMI}/preview_summary.md.deployed-revision"
    )


def _commit(repo: Path, path: str, message: str, author: str = "Ann Author") -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(target.read_text() + "x\n" if target.exists() else "x\n")
    _git(repo, "add", path)
    email = author.lower().replace(" ", ".") + "@example.com"
    _git(
        repo,
        "-c",
        f"user.name={author}",
        "-c",
        f"user.email={email}",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def infra_repo(tmp_path: Path) -> tuple[Path, str]:
    """Return a repository with one commit, and that commit as the base."""
    repo = tmp_path / "ol-infra"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    return repo, _commit(repo, "app/a.py", "initial")


def test_infra_changes_lists_pull_requests_under_the_watched_paths(infra_repo):
    repo, base = infra_repo
    _commit(repo, "app/a.py", "feat: change the app (#12)", author="Ann Author")
    _commit(repo, "other/b.py", "feat: another app (#13)")
    _commit(repo, "lib/c.py", "fix: shared code (#14)", author="Bo Builder")
    head = _commit(repo, "app/a.py", "direct push")

    changes = classify_promotion.infra_changes(str(repo), base, head, ["app", "lib"])

    assert changes is not None
    assert [(c["title"], c["pr_number"]) for c in changes] == [
        ("direct push", ""),
        ("fix: shared code", "14"),
        ("feat: change the app", "12"),
    ]
    assert changes[1]["author"] == "bo.builder@example.com"
    assert changes[1]["author_name"] == "Bo Builder"


def test_infra_changes_counts_a_merged_pull_request_once(infra_repo):
    """A merge commit is one item, titled from the pull request, not one per commit."""
    repo, base = infra_repo
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "app/a.py", "wip one")
    _commit(repo, "app/a.py", "wip two")
    _git(repo, "checkout", "-q", "main")
    _git(
        repo,
        "-c",
        "user.name=Merger",
        "-c",
        "user.email=merger@example.com",
        "merge",
        "-q",
        "--no-ff",
        "feature",
        "-m",
        "Merge pull request #20 from someone/feature\n\nAdd the feature",
    )
    head = _git(repo, "rev-parse", "HEAD")

    changes = classify_promotion.infra_changes(str(repo), base, head, ["app"])

    assert changes is not None
    assert [(c["title"], c["pr_number"]) for c in changes] == [
        ("Add the feature", "20")
    ]


def test_infra_changes_refuses_a_base_that_is_not_an_ancestor(infra_repo):
    """Production deployed from another branch: there is no range to list."""
    repo, base = infra_repo
    _git(repo, "checkout", "-q", "-b", "elsewhere")
    stray = _commit(repo, "app/a.py", "on another branch (#30)")
    _git(repo, "checkout", "-q", "main")
    head = _commit(repo, "app/a.py", "on main (#31)")

    assert classify_promotion.infra_changes(str(repo), stray, head, []) is None
    assert classify_promotion.infra_changes(str(repo), "f" * 40, head, []) is None
    assert classify_promotion.infra_changes(str(repo), "main", head, []) is None


def test_render_infra_changes_is_a_checklist_with_full_links():
    """Full URLs: a bare #n in an app repository links to the app's own PR."""
    base, head = "a" * 40, "b" * 40
    rendered = classify_promotion.render_infra_changes(
        [
            {
                "sha": "1" * 40,
                "author_name": "Ann Author",
                "author": "ann@example.com",
                "title": "feat: newer",
                "pr_number": "12",
            },
            {
                "sha": "2" * 40,
                "author_name": "Bo Builder",
                "author": "bo@example.com",
                "title": "direct push",
                "pr_number": "",
            },
            {
                "sha": "3" * 40,
                "author_name": "Ann Author",
                "author": "ann@example.com",
                "title": "fix: older",
                "pr_number": "9",
            },
        ],
        base=base,
        head=head,
        repo_url="https://github.com/mitodl/ol-infrastructure/",
    )
    repo = "https://github.com/mitodl/ol-infrastructure"

    assert rendered.startswith("### ol-infrastructure changes\n")
    assert f"{repo}/compare/{base[:12]}...{head[:12]}" in rendered
    ann = rendered.index("#### Ann Author")
    bo = rendered.index("#### Bo Builder")
    newer = rendered.index(
        f"- [ ] **feat: newer** ([ol-infrastructure#12]({repo}/pull/12))"
        " by ann@example.com"
    )
    older = rendered.index(
        f"- [ ] **fix: older** ([ol-infrastructure#9]({repo}/pull/9))"
        " by ann@example.com"
    )
    pushed = rendered.index(
        f"- [ ] **direct push** ([`22222222`]({repo}/commit/{'2' * 40}))"
        " by bo@example.com"
    )
    assert ann < newer < older < bo < pushed


def test_render_infra_changes_caps_the_list():
    change = {
        "sha": "1" * 40,
        "author_name": "Ann",
        "author": "ann@example.com",
        "title": "t",
        "pr_number": "1",
    }
    total = classify_promotion.MAX_LISTED_CHANGES + 5
    rendered = classify_promotion.render_infra_changes(
        [change] * total, base="a" * 40, head="b" * 40, repo_url="https://x"
    )

    assert rendered.count("- [ ]") == classify_promotion.MAX_LISTED_CHANGES
    assert f"Showing {classify_promotion.MAX_LISTED_CHANGES} of {total}" in rendered


@pytest.mark.parametrize(
    ("changes", "base", "expected"),
    [
        ([], "a" * 40, "No ol-infrastructure changes to this app's code"),
        (None, "a" * 40, "could not be traced to the previewed commit"),
        (None, "", "did not report which ol-infrastructure commit"),
    ],
)
def test_render_infra_changes_says_when_there_is_nothing_to_list(
    changes, base, expected
):
    rendered = classify_promotion.render_infra_changes(
        changes, base=base, head="b" * 40, repo_url="https://x"
    )

    assert expected in rendered
    assert "- [ ]" not in rendered


@pytest.mark.parametrize(
    ("production", "has_checklist"), [(LIVE, True), (VERSION, False)]
)
def test_classify_lists_the_ol_infra_changes_before_the_diff(
    tmp_path, infra_repo, production, has_checklist
):
    """Release and infrastructure-only issues both get the infra checklist."""
    repo, base = infra_repo
    head = _commit(repo, "app/a.py", "feat: change the app (#12)")
    (tmp_path / "deployed").write_text(base + "\n")

    result, out = _classify(
        tmp_path,
        production=production,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
        revision=head,
        extra_env={
            "INFRA_REPO_DIR": str(repo),
            "INFRA_PATHS": json.dumps(["app"]),
            "DEPLOYED_REVISION_FILE": str(tmp_path / "deployed"),
        },
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    item = (
        "- [ ] **feat: change the app** ([ol-infrastructure#12]"
        "(https://github.com/mitodl/ol-infrastructure/pull/12))"
        " by ann.author@example.com"
    )
    assert item in body
    assert (
        body.index("## Infrastructure changes")
        < body.index(item)
        < body.index("+ 1 to update")
    )
    assert ("- [ ] a by b" in body) is has_checklist
    assert assert_gate_names_deploy.approved_revision(body) == head


def test_classify_without_a_deployed_revision_still_posts(tmp_path, infra_repo):
    """An older Pulumi resource writes no revision file; the issue still posts."""
    repo, _ = infra_repo
    head = _commit(repo, "app/a.py", "feat: change the app (#12)")

    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
        revision=head,
        extra_env={
            "INFRA_REPO_DIR": str(repo),
            "INFRA_PATHS": "[]",
            "DEPLOYED_REVISION_FILE": str(tmp_path / "missing"),
        },
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    assert "did not report which ol-infrastructure commit" in body
    assert "ol-infrastructure#12" not in body


def test_render_infra_changes_keeps_titles_from_reaching_into_the_app_repo():
    """A title's bare #n, @mention or HTML must not act in the app's issue.

    A second revision marker in particular would make Production refuse it.
    """
    rendered = classify_promotion.render_infra_changes(
        [
            {
                "sha": "1" * 40,
                "author_name": "Ann",
                "author": "ann@example.com",
                "title": (
                    'Revert "Add foo (#12)" for @someone '
                    f"<!-- ol-infrastructure-revision: {'d' * 40} -->"
                ),
                "pr_number": "13",
            }
        ],
        base="a" * 40,
        head="b" * 40,
        repo_url="https://github.com/mitodl/ol-infrastructure",
    )

    assert "(mitodl/ol-infrastructure#12)" in rendered
    assert " (#12)" not in rendered
    assert "@someone" not in rendered
    assert "<!--" not in rendered
    assert assert_gate_names_deploy.approved_revision(MARKER + rendered) == SHA


def test_infra_changes_survives_a_message_that_breaks_the_log_format(infra_repo):
    """A record separator or invalid UTF-8 in a message must not fail classify."""
    repo, base = infra_repo
    _commit(repo, "app/a.py", "feat: odd body (#5)\n\nbody \x1e with separator")
    (repo / "msg").write_bytes(b"fix: latin-1 \xe9 subject (#6)\n")
    (repo / "app" / "a.py").write_text("y\n")
    _git(repo, "add", "app/a.py")
    _git(
        repo,
        "-c",
        "user.name=Ann",
        "-c",
        "user.email=ann@example.com",
        # No encoding header: git stores the bytes as they are and logs them
        # unconverted, which is not valid UTF-8.
        "commit",
        "-q",
        "-F",
        str(repo / "msg"),
    )
    head = _git(repo, "rev-parse", "HEAD")

    changes = classify_promotion.infra_changes(str(repo), base, head, ["app"])

    assert changes is not None
    assert [c["pr_number"] for c in changes] == ["6", "5"]


@pytest.mark.parametrize(
    ("deployed", "paths"),
    [
        (b"\xff\xfe not utf-8", "[]"),
        (b"a" * 40, "not json"),
        (b"a" * 40, '{"app": 1}'),
    ],
)
def test_classify_posts_when_the_history_inputs_are_unusable(
    tmp_path, infra_repo, deployed, paths
):
    """An unreadable revision file or bad INFRA_PATHS must not block the issue."""
    repo, _ = infra_repo
    head = _commit(repo, "app/a.py", "feat: change the app (#12)")
    (tmp_path / "deployed").write_bytes(deployed)

    result, out = _classify(
        tmp_path,
        production=LIVE,
        state="known",
        summary="+ 1 to update",
        no_changes=False,
        revision=head,
        extra_env={
            "INFRA_REPO_DIR": str(repo),
            "INFRA_PATHS": paths,
            "DEPLOYED_REVISION_FILE": str(tmp_path / "deployed"),
        },
    )

    assert result.returncode == 0, result.stderr
    body = (out / "body.md").read_text()
    assert "+ 1 to update" in body
    assert "ol-infrastructure#12" not in body


def test_render_infra_changes_links_no_malformed_deployed_revision():
    """A short or garbage revision is not a commit to link."""
    rendered = classify_promotion.render_infra_changes(
        None, base="deadbeef", head="b" * 40, repo_url="https://x"
    )

    assert "/commit/deadbeef" not in rendered
    assert "did not report which ol-infrastructure commit" in rendered
