"""Show which deployment pipeline stages a GitHub PR has reached.

Run it as ``ol pr where <PR URL>``, or from this checkout as ``uv run python -m
ol_infrastructure.cli.pr_where <PR URL>``. ``--json`` prints the result as one JSON
object on stdout and moves the readable report to stderr.

Maps a PR's GitHub repo to its ol-infrastructure Concourse pipeline via the
canonical app registry (``bridge.settings.apps``), then checks git ancestry
of the PR's merge commit against that pipeline's stage branches:

* ``main`` -> CI (deployed automatically on every merge)
* ``release-candidate`` -> RC / QA
* ``release`` -> Production

These are the branch names used by every app on the legacy release-candidate
pipeline shape (``k8s_apps/pipeline.py``'s ``AppPipelineParams`` defaults;
none of the current per-app overrides change them). Apps on the newer
GitHub Deployment-based pipeline shape (``use_release_resource_workflow``)
don't have these branches, so those stages are skipped for those apps, but
their GitHub Deployments are checked instead.

Ancestry is checked via GitHub's compare API rather than a local clone, so
no repo checkout is needed for the target app.

When `fly` is logged in with a role on the "infrastructure" Concourse team, each
stage's *last successful build* is also inspected directly (via `fly curl`
against Concourse's API) to find the exact commit it deployed -- this is
strictly more precise than the branch-tip check, since a branch can move
ahead of what was actually last deployed. That live check is used when
available; the branch-tip check is the fallback otherwise. Before checking
anything, the script works out whether `fly` is installed, logged in, and
holds a role on that team, and if not, prints which one is missing and how
to fix it.

PRs against ol-infrastructure itself are handled differently: rather than
mapping the *repo* to an app, the PR's *changed files* are inspected to
find which apps' Pulumi code (``src/ol_infrastructure/applications/{app}/``)
or shared infrastructure code (``PULUMI_WATCHED_PATHS`` -- consumed by every
app's ``ol-infra-{app}`` pipeline resource) it touches, and each affected
app pipeline's stages are checked for whether they've picked up this commit.

Changes to any other Pulumi project (``src/ol_infrastructure/{project}/``,
e.g. ``applications/ocw_site/`` or ``infrastructure/vault/``, which deploy via
dedicated or simple-Pulumi pipelines rather than an ``{app}-pipeline``) are
traced the same way as SOPS files: every live Concourse job that runs a
Pulumi update for that project is discovered, and its last successful build
is checked for whether it deployed this commit.

Repos with no app pipeline (e.g. ``ol-keycloakify``, published as a GitHub
release and baked into the Keycloak image) are traced through any live
pipeline with a ``git`` or ``github-release`` resource for that repo. Each
job fed by that resource -- directly, or through ``passed`` constraints -- has
its last successful build traced back through the artifacts it used (e.g. the
deployed image -> the image build that fetched the release), and the source
version found there is compared with the PR's commit.

SOPS files under ``src/bridge/secrets/`` are mapped to candidate Pulumi consumers
using ``PROJECT_SECRETS`` (including shared files and provider-credential
exceptions). Live Concourse configurations supply the actual project, stack,
deploy job and git input, without hard-coded pipeline names. Environment and
stack-group names in filenames narrow the checks; shared files check all matching
stacks. Registry watches can cover entire directories: successful build ancestry
is pipeline evidence, not proof a particular key was written to Vault. No SOPS
decryption or Vault read-back is performed.
"""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path
from typing import Annotated, Any, NoReturn
from urllib.parse import quote, urlencode

import cyclopts

from bridge.settings.apps import APPS, github_repo, release_kind, repo_main_branch
from ol_concourse.pipelines.constants import PULUMI_WATCHED_PATHS
from ol_concourse.pipelines.secrets_map import (
    DEPLOY_CREDENTIAL_SECRETS,
    PROJECT_SECRETS,
    SECRETS_ROOT,
)

app = cyclopts.App(
    help="Show which ol-infrastructure deployment pipeline stages a GitHub PR has reached."
)

# The exit code `ol` commands use when they couldn't run, as opposed to 1 for a
# check that ran and found a problem.
USAGE_ERROR = 2

CONCOURSE_URL = "https://cicd.odl.mit.edu"
CONCOURSE_TEAM = "infrastructure"
RC_BRANCH = "release-candidate"
RELEASE_BRANCH = "release"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OL_INFRA_REPO = "mitodl/ol-infrastructure"

# app_name.replace("-", "_") -> app_name, matching the applications/{dir}
# naming AppPipelineParams.project_source_path assumes for every app.
APP_DIR_TO_NAME = {name.replace("-", "_"): name for name in APPS}
APPLICATIONS_DIR_RE = re.compile(r"^src/ol_infrastructure/applications/([^/]+)/")
PULUMI_ROOT = "src/ol_infrastructure"

PR_URL_RE = re.compile(
    r"github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)"
)


@dataclass(frozen=True)
class SecretsRoute:
    """A deployed Pulumi update and the checkout supplying its source directory."""

    pipeline: str
    project: str
    stack: str
    job: str
    resource: str
    input_name: str
    previews: tuple[str, ...] = ()
    instance_query: str = ""

    def job_url(self, job: str, build: str | None = None) -> str:
        """Return a link, including the pipeline instance selector when present."""
        return _job_url(self.pipeline, job, build, self.instance_query)


SECRETS_ENV_RE = re.compile(r"[.-](ci|qa|production)\.(yaml|yml|json|env)$")
ENV_ORDER = {"ci": 0, "qa": 1, "production": 2}


def _route_order(route: SecretsRoute) -> tuple[str, str, str, int, str, str]:
    """Sort routes by pipeline, then in promotion order (CI, QA, Production)."""
    group, _, env = route.stack.rpartition(".")
    return (
        route.project,
        route.pipeline,
        route.instance_query,
        ENV_ORDER.get(env.lower(), len(ENV_ORDER)),
        group,
        route.job,
    )


@dataclass
class PullRequest:
    """A GitHub PR's identity, merge state, and the commit to check ancestry against."""

    owner: str
    repo: str
    number: int
    title: str
    state: str
    merged: bool
    commit: str
    merged_at: str | None


class GhNotFoundError(Exception):
    """The requested GitHub ref/resource doesn't exist (HTTP 404)."""


def _gh_json(*args: str) -> Any:
    """Run `gh <args>` and parse its stdout as JSON.

    Raises GhNotFoundError specifically for an HTTP 404 (e.g. a branch that
    doesn't exist for a given app's pipeline shape), so callers can treat
    that one expected case differently from a genuine failure (auth, rate
    limit, network) -- which raises a plain RuntimeError and is left to
    surface loudly rather than being silently swallowed the same way, which
    would otherwise misreport a stage as "not applicable" instead of "GitHub
    was unreachable".
    """
    result = subprocess.run(  # noqa: S603
        ["gh", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            raise GhNotFoundError(result.stderr.strip())
        msg = f"gh {' '.join(args)} failed: {result.stderr.strip()}"
        raise RuntimeError(msg)
    return json.loads(result.stdout)


def _compare_status(owner: str, repo: str, base: str, head: str) -> str | None:
    """Return the compare status of `head` relative to `base`.

    Returns None only when `head` doesn't resolve to a ref (HTTP 404) -- e.g.
    a release-candidate branch that a release-resource-workflow app never
    had. Any other failure raises (see _gh_json) instead of being treated
    the same way.
    """
    try:
        data = _gh_json("api", f"repos/{owner}/{repo}/compare/{base}...{head}")
    except GhNotFoundError:
        return None
    return data["status"]


def _is_ancestor(status: str | None) -> bool | None:
    """Interpret a compare status as "is base an ancestor of (or equal to) head"."""
    if status is None:
        return None
    return status in {"ahead", "identical"}


LOGIN_COMMAND = f"fly -t {CONCOURSE_TEAM} login -c {CONCOURSE_URL} -n {CONCOURSE_TEAM}"
RELOGIN_COMMAND = f"fly -t {CONCOURSE_TEAM} logout && {LOGIN_COMMAND}"
# Both connectors on the login page work, but only the GitHub one grants every
# mitodl member read access; the Keycloak one needs a hand-assigned realm role.
GITHUB_ORG_ADVICE = (
    "Check that you belong to the mitodl GitHub org: "
    "https://github.com/orgs/mitodl/people",
    "Check that Concourse can see that membership: open "
    "https://github.com/settings/applications, select the Concourse app, and "
    "under 'Organization access' grant (or request) access for mitodl.",
)
CONNECTOR_ADVICE = (
    "When the browser opens, choose GitHub. Any mitodl GitHub org member gets access.",
    "If GitHub login fails with \"you are not a member of 'infrastructure'\", "
    "Concourse can't see your mitodl membership. Check that you're in the org "
    "(https://github.com/orgs/mitodl/people) and that the Concourse app has "
    "mitodl access (https://github.com/settings/applications, then Concourse, "
    "then grant or request mitodl under 'Organization access'), then log in "
    "again.",
    "'OL Platform Engineering' (Keycloak) works only if your Keycloak account "
    "has the 'developer' or 'admin' role. Without one, login fails with the "
    'same "not a member" error; use GitHub, or ask the DevOps team for the '
    "'developer' role.",
)
# Markers gh prints when it has no token or GitHub rejects the one it has.
GH_AUTH_ERRORS = ("gh auth login", "HTTP 401", "Bad credentials")


@dataclass(frozen=True)
class FlyAccess:
    """Whether live Concourse checks can run and, if not, how the user can fix it."""

    ok: bool
    summary: str = ""
    fix: tuple[str, ...] = ()


def _fly_download_url() -> str:
    """Link to the fly binary that matches this Concourse server and this machine."""
    system = {"darwin": "darwin", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "amd64"
    return f"{CONCOURSE_URL}/api/v1/cli?{urlencode({'arch': arch, 'platform': system})}"


def _run_fly(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run `fly -t CONCOURSE_TEAM <args>`, or return None if it can't run in time."""
    try:
        return subprocess.run(  # noqa: S603
            ["fly", "-t", CONCOURSE_TEAM, *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _no_role_access(user: dict[str, Any]) -> FlyAccess:
    """Explain a successful login that holds no role on CONCOURSE_TEAM."""
    connector = user.get("connector") or "unknown"
    who = user.get("user_name") or user.get("name") or "you"
    if connector == "github":
        return FlyAccess(
            ok=False,
            summary=(
                f"you're logged in to Concourse with GitHub as {who}, but "
                f"Concourse doesn't see you as a mitodl org member, so you have "
                f"no role on the '{CONCOURSE_TEAM}' team"
            ),
            fix=(*GITHUB_ORG_ADVICE, f"Log in again: {RELOGIN_COMMAND}"),
        )
    if connector == "oidc":
        return FlyAccess(
            ok=False,
            summary=(
                f"you're logged in to Concourse with Keycloak (OL Platform "
                f"Engineering) as {who}, but your account has neither the "
                f"'developer' nor the 'admin' role, so you have no role on the "
                f"'{CONCOURSE_TEAM}' team"
            ),
            fix=(
                f"Log in again with GitHub instead: {RELOGIN_COMMAND}, then "
                "choose GitHub in the browser.",
                "Or ask the DevOps team to give your Keycloak account the "
                "'developer' role in the ol-platform-engineering realm.",
            ),
        )
    return FlyAccess(
        ok=False,
        summary=(
            f"you're logged in to Concourse as {who} (via {connector}), which "
            f"has no role on the '{CONCOURSE_TEAM}' team"
        ),
        fix=(f"Log in again: {RELOGIN_COMMAND}", *CONNECTOR_ADVICE),
    )


def _diagnose_fly_access() -> FlyAccess:
    """Check fly is installed, logged in, and holds a role on CONCOURSE_TEAM.

    The target's own team doesn't matter: API paths name CONCOURSE_TEAM
    explicitly, and any role there (or Concourse admin) can read it.
    """
    login_steps = (f"Log in: {LOGIN_COMMAND}", *CONNECTOR_ADVICE)
    if shutil.which("fly") is None:
        return FlyAccess(
            ok=False,
            summary="the Concourse CLI `fly` isn't installed (or isn't on your PATH)",
            fix=(
                f"Download the fly that matches our Concourse: {_fly_download_url()}",
                "Make it executable (chmod +x fly) and put it on your PATH.",
                *login_steps,
            ),
        )
    status = _run_fly("status")
    if status is None:
        return FlyAccess(
            ok=False,
            summary=f"`fly status` didn't finish in time (is {CONCOURSE_URL} reachable?)",
            fix=("Check your network or VPN, then re-run this script.",),
        )
    output = f"{status.stdout}\n{status.stderr}"
    if "unknown target" in output:
        return FlyAccess(
            ok=False,
            summary=f"fly has no '{CONCOURSE_TEAM}' target yet",
            fix=login_steps,
        )
    if "out of sync" in output and status.returncode != 0:
        return FlyAccess(
            ok=False,
            summary="your fly version doesn't match our Concourse server's",
            fix=(f"Update it: fly -t {CONCOURSE_TEAM} sync",),
        )
    if status.returncode != 0:
        detail = next((line for line in output.splitlines() if line.strip()), "")
        detail = detail.strip().rstrip(".")
        return FlyAccess(
            ok=False,
            summary=(
                "your fly login has expired or isn't valid"
                + (f" ({detail})" if detail else "")
            ),
            fix=login_steps,
        )
    # `fly status` skips the version check; `fly curl` refuses any major or
    # minor mismatch with the server ("... is out of sync with the target").
    # A patch-only mismatch prints the same text as a warning but succeeds.
    lookup = _run_fly("curl", "/api/v1/user", "--", "-s")
    if lookup is None:
        return FlyAccess(
            ok=False,
            summary=f"fly couldn't fetch your user info from {CONCOURSE_URL} in time",
            fix=("Check your network or VPN, then re-run this script.",),
        )
    if lookup.returncode != 0 and "out of sync" in f"{lookup.stdout}\n{lookup.stderr}":
        return FlyAccess(
            ok=False,
            summary="your fly version doesn't match our Concourse server's",
            fix=(f"Update it: fly -t {CONCOURSE_TEAM} sync",),
        )
    try:
        user = json.loads(lookup.stdout) if lookup.returncode == 0 else None
    except json.JSONDecodeError:
        user = None
    if not isinstance(user, dict):
        return FlyAccess(
            ok=False,
            summary="fly is logged in, but Concourse wouldn't return your user info",
            fix=login_steps,
        )
    if user.get("is_admin") or (user.get("teams") or {}).get(CONCOURSE_TEAM):
        return FlyAccess(ok=True)
    return _no_role_access(user)


@dataclass
class Stage:
    """Whether one stage has the PR. ``reached`` is None when that is unknown."""

    stage: str
    reached: bool | None
    detail: str
    # The build that was checked, or the job when no build could be. None when no
    # known Concourse job stands for the stage (a GitHub release or deployment, or
    # an app that releases by tag).
    url: str | None = None


@dataclass
class Target:
    """A deployment the PR feeds, and how far it got there."""

    name: str
    pipeline: str
    url: str
    # The PR's files that feed this deployment, where they were matched one by one.
    paths: list[str] = field(default_factory=list)
    stages: list[Stage] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    # A preview applies nothing, so only a deploy job's stage says the PR is live.
    gated_on_preview: bool = False


@dataclass
class Report:
    """What ``--json`` prints: the same findings as the readable report."""

    targets: list[Target] = field(default_factory=list)
    # Anything that couldn't be checked, so a gap doesn't read as "not deployed".
    unknowns: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unmapped_files: list[str] = field(default_factory=list)

    def clear(self) -> None:
        """Forget the previous PR."""
        for findings in vars(self).values():
            findings.clear()


_report = Report()


def _add_target(
    name: str, pipeline: str, url: str, heading: str, paths: list[str] | None = None
) -> Target:
    print(f"\n=== {heading} ===")
    target = Target(name, pipeline, url, paths or [])
    _report.targets.append(target)
    return target


def _add_stage(
    label: str, reached: bool | None, detail: str, url: str | None = None
) -> None:
    """Report a stage of the target added last."""
    print(_format_stage(label, reached, detail))
    _record_stage(label, reached, detail, url)


def _record_stage(
    label: str, reached: bool | None, detail: str, url: str | None = None
) -> None:
    _report.targets[-1].stages.append(Stage(label, reached, detail, url))


def _add_unknown(text: str, target: Target | None = None) -> None:
    """Report a gap in one target's checks, or in the whole run's."""
    print(f"    ?  {text}")
    (target or _report).unknowns.append(text)


def _add_note(text: str) -> None:
    print(f"\n{text}")
    _report.notes.append(text)


@cache
def _fly_access() -> FlyAccess:
    """Diagnose Concourse access once per run."""
    return _diagnose_fly_access()


def _fly_ready() -> bool:
    """Whether live Concourse checks can run against CONCOURSE_TEAM."""
    return _fly_access().ok


def _print_access_report() -> None:
    """Explain once, up front, why live checks are off and how to turn them on."""
    access = _fly_access()
    if access.ok:
        return
    print(
        f"\nConcourse access: {access.summary}.\n"
        "Live build checks are off, so stages fall back to GitHub branch tips "
        "where possible, and some stages can't be checked at all."
    )
    print("To fix this:")
    for number, step in enumerate(access.fix, start=1):
        print(f"  {number}. {step}")
    print("Then re-run this script.")


def _fly_curl(path: str) -> Any | None:
    """GET a Concourse API path via `fly curl`, or None on any failure."""
    try:
        result = subprocess.run(  # noqa: S603
            ["fly", "-t", CONCOURSE_TEAM, "curl", path, "--", "-s"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return json.loads(result.stdout)
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
    ):
        return None


def _pipeline_path(pipeline: str, tail: str = "") -> str:
    """Construct a Concourse pipeline path shared by API and UI URLs."""
    return f"/teams/{CONCOURSE_TEAM}/pipelines/{quote(pipeline, safe='')}{tail}"


def _job_url(
    pipeline: str, job: str, build: str | None = None, instance_query: str = ""
) -> str:
    """Link to a job, or to one of its builds."""
    tail = f"/jobs/{quote(job, safe='')}"
    if build is not None:
        tail += f"/builds/{quote(build, safe='')}"
    return f"{CONCOURSE_URL}{_pipeline_path(pipeline, tail)}{instance_query}"


def _app_job_url(app_name: str, job: str, build: str | None = None) -> str | None:
    """Link to an app pipeline's job, unless the app releases by tag.

    Those pipelines name their jobs differently (``release_job_names``), so the
    jobs this module looks for don't exist there.
    """
    if release_kind(app_name) == "tag":
        return None
    return _job_url(f"{app_name}-pipeline", job, build)


def _latest_successful_build(
    pipeline: str, job: str, instance_query: str = ""
) -> dict[str, Any] | None:
    path = _pipeline_path(pipeline, f"/jobs/{quote(job, safe='')}/builds")
    query = f"{instance_query}&limit=10" if instance_query else "?limit=10"
    builds = _fly_curl(f"/api/v1{path}{query}")
    if not builds:
        return None
    return next((b for b in builds if b.get("status") == "succeeded"), None)


def _build_resource_commit(build_id: int, candidate_resources: list[str]) -> str | None:
    """Return the deployed commit sha for the first matching resource input."""
    data = _fly_curl(f"/api/v1/builds/{build_id}/resources")
    if not data:
        return None
    by_name = {i["name"]: i["version"] for i in data.get("inputs", [])}
    for name in candidate_resources:
        version = by_name.get(name)
        if not version:
            continue
        commit = version.get("commit") or version.get("ref")
        if commit and COMMIT_SHA_RE.match(commit):
            return commit
    return None


@dataclass
class LiveStage:
    """The exact commit last successfully deployed to a Concourse job's stage."""

    reached: bool | None
    build_name: str
    end_time: int | None
    deployed_commit: str


def _live_stage(
    pr: PullRequest,
    pipeline: str,
    job: str,
    candidate_resources: list[str],
    instance_query: str = "",
) -> LiveStage | None:
    build = _latest_successful_build(pipeline, job, instance_query)
    if build is None:
        return None
    commit = _build_resource_commit(build["id"], candidate_resources)
    if commit is None:
        return None
    return LiveStage(
        reached=_is_ancestor(_compare_status(pr.owner, pr.repo, pr.commit, commit)),
        build_name=build["name"],
        end_time=build.get("end_time"),
        deployed_commit=commit,
    )


def _parse_pr_url(url: str) -> tuple[str, str, int]:
    match = PR_URL_RE.search(url)
    if not match:
        msg = f"Not a GitHub PR URL: {url}"
        raise ValueError(msg)
    return match["owner"], match["repo"], int(match["number"])


def _fetch_pr(url: str) -> PullRequest:
    owner, repo, number = _parse_pr_url(url)
    data = _gh_json(
        "pr",
        "view",
        url,
        "--json",
        "number,title,state,mergedAt,mergeCommit,headRefOid",
    )
    merged = data["state"] == "MERGED"
    commit = data["mergeCommit"]["oid"] if merged else data["headRefOid"]
    return PullRequest(
        owner=owner,
        repo=repo,
        number=number,
        title=data["title"],
        state=data["state"],
        merged=merged,
        commit=commit,
        merged_at=data.get("mergedAt"),
    )


def _matching_apps(owner: str, repo: str) -> list[str]:
    target = f"{owner}/{repo}".lower()
    return sorted(name for name in APPS if github_repo(name).lower() == target)


# The only environment names the release-resource pipeline shape
# (k8s_apps/pipeline.py's github_deployment() calls) ever creates. Querying
# by exact environment server-side avoids scanning a repo's full deployment
# history, which for apps with per-PR review-app deployments can be
# thousands of unrelated entries (e.g. "mitxonline-ci-pr-2528").
DEPLOYMENT_ENVIRONMENTS = ("RC", "Production")


def _matching_deployments(owner: str, repo: str, commit: str) -> list[dict[str, Any]]:
    """Find the most recent matching GitHub Deployment per environment.

    Only relevant for apps on the release-resource pipeline shape, which
    records deployments via the GitHub Deployments API instead of
    RC/release branches.
    """
    matches = []
    for env in DEPLOYMENT_ENVIRONMENTS:
        try:
            deployments = _gh_json(
                "api", f"repos/{owner}/{repo}/deployments?environment={env}&per_page=1"
            )
        except GhNotFoundError:
            continue
        if not deployments:
            continue
        deployment = deployments[0]
        if _is_ancestor(_compare_status(owner, repo, commit, deployment["sha"])):
            matches.append(deployment)
    return matches


def _changed_files(owner: str, repo: str, number: int) -> list[str]:
    pages = _gh_json(
        "api", "--paginate", "--slurp", f"repos/{owner}/{repo}/pulls/{number}/files"
    )
    return [f["filename"] for page in pages for f in page]


def _pulumi_project(path: str) -> str | None:
    """Return the Pulumi project (as keyed in PROJECT_SECRETS) containing `path`.

    PROJECT_SECRETS is test-enforced to list every Pulumi project on disk, so
    it doubles as the project registry here.
    """
    relative = path.removeprefix(f"{PULUMI_ROOT}/")
    if relative == path:
        return None
    return next((p for p in PROJECT_SECRETS if relative.startswith(p)), None)


def _impacted_apps(
    paths: list[str],
) -> tuple[set[str], bool, dict[str, list[str]], list[str]]:
    """Map an ol-infrastructure PR's changed files to affected pipelines.

    Returns (directly modified apps, whether shared infra code was touched,
    changed files by Pulumi project for projects outside the app registry,
    changed files that don't map to any known pipeline).
    """
    direct: set[str] = set()
    shared_hit = False
    projects: dict[str, list[str]] = {}
    other: list[str] = []
    for path in paths:
        match = APPLICATIONS_DIR_RE.match(path)
        if match and match.group(1) in APP_DIR_TO_NAME:
            direct.add(APP_DIR_TO_NAME[match.group(1)])
            continue
        if any(path.startswith(prefix) for prefix in PULUMI_WATCHED_PATHS):
            shared_hit = True
            continue
        project = _pulumi_project(path)
        if project is not None:
            projects.setdefault(project, []).append(path)
            continue
        other.append(path)
    return direct, shared_hit, projects, other


def _report_ol_infra_app(pr: PullRequest, app_name: str) -> None:
    """Check whether an app pipeline's stages have picked up this ol-infra commit.

    Every app's ``ol-infra-{app_name}`` resource always tracks ol-infrastructure's
    main branch (there's no RC/release lifecycle for infra code itself), so this
    only makes sense as a live build check -- there's no meaningful branch-tip
    fallback beyond "is it merged to main", which is checked once already.
    """
    pipeline = f"{app_name}-pipeline"
    url = f"{CONCOURSE_URL}{_pipeline_path(pipeline)}"
    target = _add_target(app_name, pipeline, url, f"{app_name} ({pipeline})")
    print(f"    {url}")

    if not _fly_ready():
        _print_fly_login_hint("verify live builds", target)
        return

    resource = f"ol-infra-{app_name}"
    for label, job in (
        ("CI", f"deploy-ol-application-{app_name}-ci"),
        ("RC / QA", f"deploy-ol-application-{app_name}-qa"),
        ("Production", f"deploy-ol-application-{app_name}-production"),
    ):
        live = _live_stage(pr, pipeline, job, [resource])
        if live is None:
            _add_stage(
                label,
                None,
                f"no successful build found for {job}",
                _app_job_url(app_name, job),
            )
            continue
        _add_stage(
            label,
            live.reached,
            f"build #{live.build_name} used ol-infra {live.deployed_commit[:8]}",
            _app_job_url(app_name, job, live.build_name),
        )


def _is_secrets_file(path: str) -> bool:
    """Recognize secret data paths, not the Python helpers alongside them."""
    return path.startswith(f"{SECRETS_ROOT}/") and Path(path).suffix in {
        ".yaml",
        ".yml",
        ".json",
        ".env",
    }


def _secret_entry_matches(relative: str, entry: str) -> bool:
    """Match registry directories, exact files or path-segment-local globs."""
    if entry.endswith("/"):
        return relative.startswith(entry)
    parts, patterns = relative.split("/"), entry.split("/")
    return len(parts) == len(patterns) and all(
        fnmatchcase(part, pattern) for part, pattern in zip(parts, patterns)
    )


def _secret_projects(path: str) -> set[str]:
    """Reverse the audited watched-path registry, including credential overrides."""
    relative = path.removeprefix(f"{SECRETS_ROOT}/")
    return {
        project
        for project, entries in PROJECT_SECRETS.items()
        if any(_secret_entry_matches(relative, entry) for entry in entries)
    }


def _plan_steps(plan: Any) -> Iterator[dict[str, Any]]:
    """Walk required plan steps, never optional/error hooks or try wrappers.

    A successful job does not prove that an update inside ``try`` or an error
    hook succeeded. Only normal steps can provide deployment evidence.
    """
    if isinstance(plan, list):
        for step in plan:
            yield from _plan_steps(step)
    elif isinstance(plan, dict):
        yield plan
        for key in ("do", "aggregate", "in_parallel"):
            nested = plan.get(key, [])
            if isinstance(nested, dict):
                nested = nested.get("steps", [])
            yield from _plan_steps(nested)


GITHUB_URI_PREFIXES = (
    "https://github.com/",
    "git@github.com:",
    "ssh://git@github.com/",
)


def _resource_github_repo(resource: dict[str, Any]) -> str | None:
    """Return the lowercased ``owner/repo`` a git or github-release resource fetches."""
    source = resource.get("source") or {}
    if resource.get("type") == "github-release":
        owner, repo = source.get("owner"), source.get("repository")
        return f"{owner}/{repo}".lower() if owner and repo else None
    if resource.get("type") == "git":
        uri = str(source.get("uri", "")).removesuffix("/").removesuffix(".git")
        for prefix in GITHUB_URI_PREFIXES:
            if uri.startswith(prefix):
                return uri.removeprefix(prefix).lower()
    return None


def _routes_from_config(
    pipeline: str, config: dict[str, Any], instance_query: str = ""
) -> list[SecretsRoute]:
    """Read Pulumi project/stack/input identities from actual pipeline config."""
    resources = {r["name"]: r for r in config.get("resources", [])}
    updates: list[SecretsRoute] = []
    previews: set[str] = set()
    dependencies: dict[str, set[str]] = {}
    for job in config.get("jobs", []):
        steps = list(_plan_steps(job.get("plan", [])))
        gets = {s["get"]: s for s in steps if "get" in s}
        dependencies[job["name"]] = {
            name for step in gets.values() for name in step.get("passed", [])
        }
        for step in steps:
            if "put" not in step:
                continue
            resource = resources.get(step.get("resource", step["put"]), {})
            if resource.get("type") != "pulumi-provisioner":
                continue
            params = {**resource.get("source", {}), **step.get("params", {})}
            # The resource's source_dir points to an input *alias*, not
            # necessarily the resource name (get: checkout, resource: infra).
            checkout, separator, project = str(params.get("source_dir", "")).partition(
                "/src/ol_infrastructure/"
            )
            project = project.rstrip("/") + "/"
            stack = params.get("stack_name")
            if (
                not separator
                or project not in PROJECT_SECRETS
                or not isinstance(stack, str)
            ):
                continue
            git_get = gets.get(checkout.removeprefix("./"), {})
            git_resource = resources.get(
                git_get.get("resource", git_get.get("get")), {}
            )
            if (
                git_resource.get("type") != "git"
                or _resource_github_repo(git_resource) != OL_INFRA_REPO
            ):
                continue
            if params.get("preview") is True or params.get("action") == "preview":
                previews.add(job["name"])
            elif (
                params.get("action") == "update"
                and params.get("preview", False) is False
            ):
                updates.append(
                    SecretsRoute(
                        pipeline=pipeline,
                        project=project,
                        stack=stack,
                        job=job["name"],
                        resource=git_resource["name"],
                        input_name=git_get["get"],
                        instance_query=instance_query,
                    )
                )
    return [
        replace(route, previews=tuple(sorted(dependencies[route.job] & previews)))
        for route in updates
    ]


@dataclass
class PipelineConfig:
    """A live pipeline's config plus the instance selector needed to address it."""

    name: str
    instance_query: str
    config: dict[str, Any]


def _read_pipeline_config(
    pipeline: dict[str, Any],
) -> tuple[PipelineConfig | None, str | None]:
    """Fetch one pipeline's config, or return its name as a failure."""
    query = urlencode(
        {
            f"vars.{key}": json.dumps(value)
            for key, value in sorted((pipeline.get("instance_vars") or {}).items())
        }
    )
    query = f"?{query}" if query else ""
    path = _pipeline_path(pipeline["name"], "/config")
    data = _fly_curl(f"/api/v1{path}{query}")
    if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
        # The selector is needed for the request, but not for diagnostics.
        # Do not echo arbitrary instance-variable values on an error path.
        return None, str(pipeline["name"])
    return PipelineConfig(pipeline["name"], query, data["config"]), None


def _read_pipeline_routes(
    pipeline: dict[str, Any],
) -> tuple[list[SecretsRoute], str | None]:
    """Fetch one pipeline, retaining only non-secret routing metadata."""
    found, failure = _read_pipeline_config(pipeline)
    if found is None:
        return [], failure
    return _routes_from_config(found.name, found.config, found.instance_query), None


@cache
def _pipeline_configs() -> tuple[list[PipelineConfig], list[str]]:
    """Fetch every team pipeline's config once per run, with bounded API reads."""
    pipelines = _fly_curl(f"/api/v1/teams/{CONCOURSE_TEAM}/pipelines")
    if not isinstance(pipelines, list):
        return [], ["pipeline list unavailable"]
    # Archived pipelines have no config to serve and deploy nothing.
    active = [p for p in pipelines if not p.get("archived")]
    configs: list[PipelineConfig] = []
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for found, failure in pool.map(_read_pipeline_config, active):
            if found is not None:
                configs.append(found)
            if failure:
                failures.append(failure)
    return configs, failures


def _discover_pulumi_routes() -> tuple[list[SecretsRoute], list[str]]:
    """Discover Pulumi routing metadata, not secret values, with bounded API reads."""
    configs, failures = _pipeline_configs()
    routes = [
        route
        for found in configs
        for route in _routes_from_config(found.name, found.config, found.instance_query)
    ]
    return routes, failures


@cache
def _pulumi_routes() -> tuple[list[SecretsRoute], list[str]]:
    """Discover once per run; SOPS and Pulumi-code reporting share the result."""
    return _discover_pulumi_routes()


def _print_fly_login_hint(action: str, target: Target | None = None) -> None:
    summary = _fly_access().summary or f"no access to Concourse '{CONCOURSE_TEAM}'"
    _add_unknown(f"Can't {action}: {summary}.", target)
    print("       See 'Concourse access' above for how to fix this.")


def _routes_for_secret(path: str, routes: list[SecretsRoute]) -> list[SecretsRoute]:
    """Narrow candidate consumers by environment and known stack-group tokens."""
    projects = _secret_projects(path)
    env = SECRETS_ENV_RE.search(path)
    candidates = [
        r
        for r in routes
        if r.project in projects
        and (not env or r.stack.rsplit(".", 1)[-1].lower() == env[1])
    ]
    selected: list[SecretsRoute] = []
    for project in sorted(projects):
        project_routes = [r for r in candidates if r.project == project]
        # Only infer a group if an existing stack prefix occurs in the path.
        # Longest wins: mitx-staging must not accidentally also select mitx.
        # Include groups with no deploy in the requested environment, rather
        # than falling back to a shorter group which happens to have one.
        groups = {
            r.stack.rpartition(".")[0].lower() for r in routes if r.project == project
        } - {""}
        matches = [
            g
            for g in groups
            if re.search(rf"(?:^|[/.-]){re.escape(g)}(?=[/.-]|$)", path)
        ]
        group = max(matches, key=len) if matches else None
        selected.extend(
            r
            for r in project_routes
            if group is None or r.stack.rpartition(".")[0].lower() == group
        )
    return selected


def _report_pulumi_deploy(
    pr: PullRequest, route: SecretsRoute, heading: str, paths: list[str]
) -> None:
    """Report one discovered Pulumi deploy once, even when several files feed it."""
    name = f"{route.project} {route.stack}"
    target = _add_target(
        name,
        route.pipeline,
        f"{CONCOURSE_URL}{_pipeline_path(route.pipeline)}{route.instance_query}",
        f"{heading}: {name} ({route.pipeline})",
        paths,
    )
    for path in paths:
        print(f"    {path}")
    print(f"    -> Pulumi {PULUMI_ROOT}/{route.project} (stack {route.stack})")
    inputs = list(dict.fromkeys((route.input_name, route.resource)))
    for preview in route.previews:
        print(f"    Preview: {route.job_url(preview)}")
        _report_route_job(pr, route, preview, "Preview", inputs)
    if route.previews:
        target.gated_on_preview = True
        print(
            "    Deploy is gated on preview; check its approval inputs. Preview does not apply changes."
        )
    print(f"    Deploy: {route.job_url(route.job)}")
    _report_route_job(pr, route, route.job, "Deploy", inputs)


def _report_route_job(
    pr: PullRequest, route: SecretsRoute, job: str, label: str, inputs: list[str]
) -> None:
    live = _live_stage(pr, route.pipeline, job, inputs, route.instance_query)
    if live is None:
        detail = f"Could not verify a successful {label.lower()} build/input (API unavailable or no usable build in the last 10)."
        print(f"    ?  {detail}")
        _record_stage(label, None, detail, route.job_url(job))
        return
    build_url = route.job_url(job, live.build_name)
    _add_stage(
        label,
        live.reached,
        f"build #{live.build_name} used ol-infra {live.deployed_commit[:8]}",
        build_url,
    )
    print(f"    Build: {build_url}")


def _report_sops_secrets(pr: PullRequest, paths: list[str]) -> None:
    """Explain every SOPS path, including credentials and missing deployment routes."""
    print(
        "\nSOPS routing uses PROJECT_SECRETS candidate consumers (directory-level watches)."
    )
    caveat = "Successful deploy ancestry is pipeline evidence, not proof a key was written to Vault."
    print(caveat)
    _report.notes.append(caveat)
    consumers = {path: _secret_projects(path) for path in paths}
    for path, projects in consumers.items():
        print(f"    {path}")
        if projects:
            candidates = ", ".join(sorted(projects))
            print(f"      Candidate projects: {candidates}")
            _report.notes.append(f"{path}: candidate projects {candidates}")
        else:
            relative = path.removeprefix(f"{SECRETS_ROOT}/")
            credential_only = any(
                _secret_entry_matches(relative, pattern)
                for pattern in DEPLOY_CREDENTIAL_SECRETS
            )
            if credential_only:
                print("      Provider credentials only; no content deploy expected.")
                _report.notes.append(
                    f"{path}: provider credentials only, no content deploy expected"
                )
            else:
                print(
                    "      ?  No registered Pulumi consumer; deployment route unknown."
                )
                _report.unknowns.append(f"{path}: no registered Pulumi consumer")
    if not any(consumers.values()):
        return
    if not _fly_ready():
        _print_fly_login_hint("discover pipelines or verify builds")
        return
    routes, failures = _pulumi_routes()
    for failure in failures:
        _add_unknown(f"Could not inspect {failure}; discovery is incomplete.")
    grouped: dict[SecretsRoute, list[str]] = {}
    for path, projects in consumers.items():
        matches = _routes_for_secret(path, routes)
        for project in sorted(projects - {r.project for r in matches}):
            _add_unknown(
                f"{path}: no matching deploy discovered for {project} in this file's scope."
            )
        for route in set(matches):
            grouped.setdefault(route, []).append(path)
    for route in sorted(grouped, key=_route_order):
        _report_pulumi_deploy(pr, route, "SOPS consumer", grouped[route])


def _report_pulumi_projects(pr: PullRequest, projects: dict[str, list[str]]) -> None:
    """Trace Pulumi code changes for projects that aren't in the app registry."""
    _add_note(
        "Pulumi projects changed outside the app registry: "
        f"{', '.join(sorted(projects))}"
    )
    if not _fly_ready():
        _print_fly_login_hint("discover their pipelines or verify builds")
        return
    routes, failures = _pulumi_routes()
    for failure in failures:
        _add_unknown(f"Could not inspect {failure}; discovery is incomplete.")
    for project, paths in sorted(projects.items()):
        matches = sorted((r for r in routes if r.project == project), key=_route_order)
        if not matches:
            _add_unknown(f"{project}: no Concourse deploy job discovered.")
            for path in paths:
                print(f"        {path}")
            _report.unmapped_files.extend(paths)
        for route in matches:
            _report_pulumi_deploy(pr, route, "Pulumi project", paths)


def _report_ol_infrastructure_pr(pr: PullRequest) -> None:
    paths = _changed_files(pr.owner, pr.repo, pr.number)
    secret_paths = [path for path in paths if _is_secrets_file(path)]
    direct, shared_hit, projects, other = _impacted_apps(
        [path for path in paths if path not in secret_paths]
    )
    impacted = direct | (set(APPS) if shared_hit else set())

    if direct:
        _add_note(f"Directly modified app dirs: {', '.join(sorted(direct))}")
    if shared_hit:
        _add_note(
            "Shared infrastructure code changed (one of "
            f"{', '.join(PULUMI_WATCHED_PATHS)}) -- every app pipeline's "
            "ol-infra-{app} resource picks this up."
        )
    if secret_paths:
        _report_sops_secrets(pr, secret_paths)
    if projects:
        _report_pulumi_projects(pr, projects)

    if not impacted and not secret_paths and not projects:
        _add_note("No changed files map to a known deployment pipeline.")

    for app_name in sorted(impacted):
        _report_ol_infra_app(pr, app_name)

    if other:
        _report.unmapped_files.extend(other)
        print("\nOther changed files (no known deployment pipeline mapping):")
        for path in other:
            print(f"    {path}")


def _format_stage(label: str, reached: bool | None, detail: str) -> str:
    if reached is None:
        return f"    ?  {label:<12} {detail}"
    marker = "\u2713" if reached else "\u2717"
    verb = "reached" if reached else "not yet reached"
    return f"    {marker}  {label:<12} {verb} ({detail})"


def _report_app(pr: PullRequest, app_name: str) -> None:
    pipeline = f"{app_name}-pipeline"
    url = f"{CONCOURSE_URL}{_pipeline_path(pipeline)}"
    _add_target(app_name, pipeline, url, f"{app_name} ({pipeline})")
    print(f"    {url}")

    stages = (
        (
            "CI",
            repo_main_branch(app_name),
            f"build-{app_name}-image-from-{repo_main_branch(app_name)}",
            [
                f"{app_name}-{repo_main_branch(app_name)}",
            ],
        ),
        (
            "RC / QA",
            RC_BRANCH,
            f"deploy-ol-application-{app_name}-qa",
            [
                f"{app_name}-release-candidate",
                f"{app_name}-release",
            ],
        ),
        (
            "Production",
            RELEASE_BRANCH,
            f"deploy-ol-application-{app_name}-production",
            [
                f"{app_name}-release",
            ],
        ),
    )
    for label, branch, job, candidate_resources in stages:
        live = (
            _live_stage(pr, pipeline, job, candidate_resources)
            if _fly_ready()
            else None
        )
        if live is not None:
            _add_stage(
                label,
                live.reached,
                f"build #{live.build_name} deployed {live.deployed_commit[:8]}",
                _app_job_url(app_name, job, live.build_name),
            )
            continue
        reached = _is_ancestor(_compare_status(pr.owner, pr.repo, pr.commit, branch))
        detail = (
            f"branch {branch!r} not used by this pipeline"
            if reached is None
            else branch
        )
        _add_stage(label, reached, detail, _app_job_url(app_name, job))

    for deployment in sorted(
        _matching_deployments(pr.owner, pr.repo, pr.commit),
        key=lambda d: d["created_at"],
    ):
        environment = deployment["environment"]
        detail = f"deployment {deployment['ref']} @ {deployment['created_at']}"
        print(f"    \u2713  {environment:<12} {detail}")
        _record_stage(environment, True, detail)


# Hops from a deploy build back to the build that fetched the PR's repo
# (e.g. deploy -> image build -> release), bounding the API reads per stage.
UPSTREAM_TRACE_DEPTH = 3


@dataclass
class UpstreamSource:
    """A live pipeline resource fetching the PR's repo, and the jobs fed by it.

    ``consumers`` is every job that gets the resource directly (``direct``) or
    gets anything ``passed`` through an existing consumer -- e.g. a Pulumi
    deploy taking an image built from a release of the PR's repo.
    """

    pipeline: PipelineConfig
    resource: str
    resource_type: str
    direct: set[str]
    consumers: set[str]
    # job -> input alias -> (resource name, upstream jobs it must have passed)
    inputs: dict[str, dict[str, tuple[str, set[str]]]]
    # Resources that consumer jobs put, i.e. artifacts derived from the source.
    produced: set[str]

    def url(self, tail: str = "", params: list[tuple[str, str]] | None = None) -> str:
        """Return a Concourse path within this pipeline, with its instance selector."""
        query = self.pipeline.instance_query
        if params:
            query += ("&" if query else "?") + urlencode(params)
        return f"{_pipeline_path(self.pipeline.name, tail)}{query}"

    def versions_api(
        self, resource: str, tail: str = "", params: list[tuple[str, str]] | None = None
    ) -> str:
        """Return the API path for a resource's versions (or one version's ``tail``)."""
        return "/api/v1" + self.url(
            f"/resources/{quote(resource, safe='')}/versions{tail}", params
        )


def _upstream_sources(pr: PullRequest, found: PipelineConfig) -> list[UpstreamSource]:
    """Find resources in one pipeline that fetch the PR's repo, and their consumers."""
    config = found.config
    target = f"{pr.owner}/{pr.repo}".lower()
    inputs: dict[str, dict[str, tuple[str, set[str]]]] = {}
    puts: dict[str, set[str]] = {}
    for job in config.get("jobs", []):
        steps = list(_plan_steps(job.get("plan", [])))
        inputs[job["name"]] = {
            s["get"]: (s.get("resource", s["get"]), set(s.get("passed", [])))
            for s in steps
            if "get" in s
        }
        puts[job["name"]] = {s.get("resource", s["put"]) for s in steps if "put" in s}
    sources = []
    for resource in config.get("resources", []):
        if _resource_github_repo(resource) != target:
            continue
        name = resource["name"]
        direct = {
            job
            for job, gets in inputs.items()
            if any(res == name for res, _ in gets.values())
        }
        consumers = set(direct)
        while True:
            more = {
                job
                for job, gets in inputs.items()
                if job not in consumers
                and any(passed & consumers for _, passed in gets.values())
            }
            if not more:
                break
            consumers |= more
        sources.append(
            UpstreamSource(
                pipeline=found,
                resource=name,
                resource_type=resource["type"],
                direct=direct,
                consumers=consumers,
                inputs=inputs,
                produced={r for job in consumers for r in puts.get(job, set())},
            )
        )
    return sources


def _resource_version(
    source: UpstreamSource, resource: str, version: dict[str, Any]
) -> dict[str, Any] | None:
    """Look up a resource version's Concourse id and metadata by its exact fields."""
    filters = [("filter", f"{k}:{v}") for k, v in sorted(version.items())]
    data = _fly_curl(source.versions_api(resource, params=filters))
    if not isinstance(data, list):
        return None
    return next((v for v in data if v.get("version") == version), None)


def _passed_ancestry(
    source: UpstreamSource, resource: str, passed: set[str]
) -> set[str]:
    """Return every job a ``resource`` version must have passed to reach a get.

    Follows the ``passed`` constraints of each upstream job's own get of the
    same resource, so pass-through jobs (e.g. a preview that only gets the
    image) lead back to the job that put it.
    """
    ancestry: set[str] = set()
    frontier = list(passed)
    while frontier:
        job = frontier.pop()
        if job in ancestry:
            continue
        ancestry.add(job)
        for upstream_resource, upstream in source.inputs.get(job, {}).values():
            if upstream_resource == resource:
                frontier.extend(upstream)
    return ancestry


def _traced_version(
    source: UpstreamSource, build_id: int, job: str, depth: int = UPSTREAM_TRACE_DEPTH
) -> dict[str, Any] | None:
    """Return the source resource version a build used, directly or via artifacts.

    When the build didn't fetch the source itself, follow each input that was
    ``passed`` through a consumer job back to the build that output it (e.g. a
    deploy's image -> the image build), and look there instead.
    """
    data = _fly_curl(f"/api/v1/builds/{build_id}/resources")
    if not isinstance(data, dict):
        return None
    gets = source.inputs.get(job, {})
    build_inputs = data.get("inputs", [])
    for build_input in build_inputs:
        resource, _ = gets.get(build_input["name"], (build_input["name"], set()))
        if resource == source.resource:
            return build_input["version"]
    if depth <= 0:
        return None
    candidates = [
        (gets[i["name"]][0], i["version"], gets[i["name"]][1])
        for i in build_inputs
        if i["name"] in gets and gets[i["name"]][1] & source.consumers
    ]
    # Derived artifacts (e.g. an image built from the source) first: they
    # usually resolve in one hop, unlike inputs merely passed alongside them.
    candidates.sort(key=lambda candidate: candidate[0] not in source.produced)
    for resource, version, passed in candidates:
        entry = _resource_version(source, resource, version)
        if entry is None:
            continue
        # Another branch may have output the same version (e.g. an identical
        # image digest); only producers this input passed through count.
        producers = _passed_ancestry(source, resource, passed) & source.consumers
        builds = _fly_curl(source.versions_api(resource, f"/{entry['id']}/output_of"))
        for build in builds if isinstance(builds, list) else []:
            if build.get("status") != "succeeded":
                continue
            if build.get("job_name") not in producers:
                continue
            found = _traced_version(source, build["id"], build["job_name"], depth - 1)
            if found is not None:
                return found
    return None


def _version_commit(
    source: UpstreamSource, version: dict[str, Any]
) -> tuple[str, str] | None:
    """Resolve a source version to (commit sha, human-readable description).

    Release tags are resolved from the commit recorded by Concourse when it
    checked the release, never by asking GitHub what a tag points at now: a
    moving tag (such as ``latest``) would then claim a deploy it never had.
    """
    ref = version.get("ref") or version.get("commit")
    if ref and COMMIT_SHA_RE.match(ref):
        return ref, ref[:8]
    tag = version.get("tag")
    entry = _resource_version(source, source.resource, version) if tag else None
    if entry is None:
        return None
    metadata = {m.get("name"): m.get("value") for m in entry.get("metadata") or []}
    sha = metadata.get("commit_sha")
    if not sha or not COMMIT_SHA_RE.match(sha):
        return None
    return sha, f"{tag} @ {sha[:8]}"


def _report_upstream_stage(
    pr: PullRequest, source: UpstreamSource, label: str, job: str
) -> None:
    """Report which version of the PR's repo a job's last successful build used."""
    build = _latest_successful_build(
        source.pipeline.name, job, source.pipeline.instance_query
    )
    query = source.pipeline.instance_query
    if build is None:
        _add_stage(
            label,
            None,
            f"no successful {job} build found",
            _job_url(source.pipeline.name, job, instance_query=query),
        )
        return
    build_url = _job_url(source.pipeline.name, job, build["name"], query)
    version = _traced_version(source, build["id"], job)
    resolved = _version_commit(source, version) if version else None
    if resolved is None:
        _add_stage(
            label,
            None,
            f"could not trace {job} #{build['name']} to a {source.resource} version",
            build_url,
        )
        print(f"       {build_url}")
        return
    commit, description = resolved
    reached = _is_ancestor(_compare_status(pr.owner, pr.repo, pr.commit, commit))
    _add_stage(
        label,
        reached,
        f"{job} #{build['name']} used {pr.repo} {description}",
        build_url,
    )
    print(f"       {build_url}")


def _report_upstream_source(pr: PullRequest, source: UpstreamSource) -> None:
    """Report a pipeline that consumes the PR's repo as an upstream input."""
    pipeline = source.pipeline
    url = f"{CONCOURSE_URL}{source.url()}"
    target = _add_target(
        f"{pr.owner}/{pr.repo}",
        pipeline.name,
        url,
        f"{pipeline.name} ({source.resource_type} resource {source.resource})",
    )
    print(f"    {url}")

    if source.resource_type == "github-release":
        latest = _fly_curl(
            source.versions_api(source.resource, params=[("limit", "1")])
        )
        resolved = (
            _version_commit(source, latest[0]["version"])
            if isinstance(latest, list) and latest
            else None
        )
        if resolved is None:
            _add_stage("Release", None, "could not resolve the latest release")
        else:
            commit, description = resolved
            reached = _is_ancestor(
                _compare_status(pr.owner, pr.repo, pr.commit, commit)
            )
            _add_stage("Release", reached, f"latest is {description}")

    routes = sorted(
        (
            r
            for r in _routes_from_config(
                pipeline.name, pipeline.config, pipeline.instance_query
            )
            if r.job in source.consumers
        ),
        key=_route_order,
    )
    deploy_jobs = {r.job for r in routes}
    previews = {p for r in routes for p in r.previews}
    target.gated_on_preview = bool(previews)
    for job in sorted(source.direct - deploy_jobs - previews):
        _report_upstream_stage(pr, source, "Build", job)
    for route in routes:
        label = route.stack.rpartition(".")[2] or route.stack
        _report_upstream_stage(pr, source, label, route.job)
    if not routes:
        _add_unknown("No Pulumi deploy job consumes this resource.", target)


def _report_upstream_pipelines(pr: PullRequest) -> bool:
    """Trace a repo with no app pipeline through live pipelines that consume it.

    Returns whether any consuming pipeline was found.
    """
    configs, failures = _pipeline_configs()
    for failure in failures:
        _add_unknown(f"Could not inspect {failure}; discovery is incomplete.")
    sources = [
        source
        for found in sorted(configs, key=lambda c: (c.name, c.instance_query))
        for source in _upstream_sources(pr, found)
    ]
    for source in sources:
        _report_upstream_source(pr, source)
    return bool(sources)


def _fail(summary: str, fix: tuple[str, ...]) -> NoReturn:
    """Stop with a problem statement and numbered steps to fix it."""
    print(f"Can't check this PR: {summary}.", file=sys.stderr)
    print("To fix this:", file=sys.stderr)
    for number, step in enumerate(fix, start=1):
        print(f"  {number}. {step}", file=sys.stderr)
    sys.exit(USAGE_ERROR)


def _fetch_pr_or_explain(url: str) -> PullRequest:
    """Fetch the PR, turning a missing or logged-out gh into steps to fix it."""
    try:
        _parse_pr_url(url)
    except ValueError:
        _fail(
            f"{url!r} isn't a GitHub pull request URL",
            ("Pass a URL like https://github.com/mitodl/mitxonline/pull/3801",),
        )
    if shutil.which("gh") is None:
        _fail(
            "the GitHub CLI `gh` isn't installed (or isn't on your PATH)",
            ("Install it: https://cli.github.com", "Log in: gh auth login"),
        )
    try:
        return _fetch_pr(url)
    except (GhNotFoundError, RuntimeError) as error:
        # Keep GitHub's reason, not the gh command line _gh_json prefixes.
        reason = str(error).rpartition(" failed: ")[2]
        # Only auth failures mean "log in"; network or outage errors fall
        # through so the user sees gh's real reason.
        if any(marker in reason for marker in GH_AUTH_ERRORS):
            _fail(
                "gh isn't logged in to GitHub, or its token has expired",
                ("Log in: gh auth login", "Check it worked: gh auth status"),
            )
        detail = next((line for line in reason.splitlines() if line), "")
        _fail(
            f"GitHub wouldn't return that PR ({detail})",
            (
                "Check the URL.",
                "If the repo is private, check that the GitHub account gh uses "
                "(see: gh auth status) can open the PR in a browser.",
            ),
        )


def _trace(pr: PullRequest) -> None:
    """Print the readable report for a PR, recording the findings as it goes."""
    print(f"PR #{pr.number} - {pr.owner}/{pr.repo}: {pr.title}")
    if pr.merged:
        print(f"Merged {pr.merged_at} (commit {pr.commit[:8]})")
    else:
        print(f"State: {pr.state} (not merged; checking head commit {pr.commit[:8]})")
    _print_access_report()

    if f"{pr.owner}/{pr.repo}".lower() == OL_INFRA_REPO:
        _report_ol_infrastructure_pr(pr)
        return

    matching = _matching_apps(pr.owner, pr.repo)
    if not matching:
        print(
            f"\n{pr.owner}/{pr.repo} has no app pipeline; looking for Concourse "
            "pipelines that consume it."
        )
        if not _fly_ready():
            _print_fly_login_hint("discover pipelines that consume this repo")
            return
        if _report_upstream_pipelines(pr):
            return
        known = ", ".join(f"{name} ({github_repo(name)})" for name in sorted(APPS))
        _add_note(f"No known deployment pipeline maps to {pr.owner}/{pr.repo}.")
        print(f"Known app repos: {known}")
        return

    for app_name in matching:
        _report_app(pr, app_name)


@app.default
def pr_where(
    pr_url: str,
    *,
    json_output: Annotated[bool, cyclopts.Parameter("--json", negative=())] = False,
) -> None:
    """Show which ol-infrastructure deployment pipeline stages a GitHub PR has reached.

    Parameters
    ----------
    pr_url:
        A GitHub pull request URL, e.g. https://github.com/mitodl/mitxonline/pull/3801
    json_output:
        Print one JSON object on stdout, and the readable report on stderr.
    """
    pr = _fetch_pr_or_explain(pr_url)
    _report.clear()
    try:
        with redirect_stdout(sys.stderr if json_output else sys.stdout):
            _trace(pr)
    except (GhNotFoundError, RuntimeError) as error:
        _fail(
            f"a GitHub request failed partway through ({error})",
            ("Try again. If it keeps failing, check: gh auth status",),
        )
    if not json_output:
        return
    access = _fly_access()
    print(
        json.dumps(
            {
                "pr": asdict(pr),
                "concourse": {
                    "available": access.ok,
                    "problem": access.summary or None,
                },
                **asdict(_report),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    app()
