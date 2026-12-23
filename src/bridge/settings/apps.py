"""Canonical per-application registry: repo, default branch, and notification identity.

Consumed by both the Concourse pipeline generator
(``src/ol_concourse/pipelines/infrastructure/k8s_apps/pipeline.py``) and the
release bot (``src/ol_infrastructure/applications/release_bot/__main__.py``),
so an app's GitHub repo, default branch, and Slack channel are defined in
exactly one place instead of being hand-duplicated (and drifting) across
both control surfaces.

``APPS`` is the canonical enumeration of every app both control surfaces
know about -- the release bot iterates its keys directly
(``for app_name in APPS``) to build its config, so an app must have an entry
here to be picked up at all, even if every field is left at its default.
Only the *field values* default sparsely: leave ``github_repo``/
``repo_main_branch`` unset on an ``AppRegistration()`` when the app's repo is
``mitodl/{app_name}`` on branch ``"main"``; the accessor functions below fill
those in.
"""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class AppRegistration:
    """Canonical metadata for one deployable application.

    :param github_repo: "owner/repo" slug. Defaults to ``mitodl/{app_name}``
        when unset -- only set this when the repo name differs from the app
        name (e.g. app ``xpro`` lives in repo ``mitodl/mitxpro``).
    :param repo_main_branch: The repo's default branch.
    :param slack_channel: Slack channel for release-bot notifications (e.g.
        "ready to promote"), as either a channel id or a channel name. Slack's
        Web API only accepts ids, so a name is resolved through
        conversations.list at runtime (release_bot/slack_channels.py) -- which
        needs groups:read on the bot token and, for a private channel, the bot
        to have been invited to it. Unset means notifications are skipped for
        this app unless RELEASE_ANNOUNCE_CHANNEL provides a fallback.
    :param release_resource_workflow: Whether this app runs the modernized
        release-resource pipeline (calver tags, ``releases/<version>`` branch,
        release issue, GitHub Deployments) rather than the legacy
        release-candidate/release branch pattern Doof drives. THE ROLLOUT
        SWITCH: flipping this one field is what migrates an app, because both
        control surfaces read it. The pipeline generator emits
        ``_build_release_resource_app_pipeline`` instead of the legacy shape,
        and the release bot starts accepting commands for the app -- until
        then it refuses them, since every command it offers targets a job or
        an artifact only the modernized pipeline produces.
    :param release_changelog: Whether the release resource writes a generated
        ``CHANGELOG.md`` entry (version, date, one line per change) into each
        ``Release <version>`` commit. Only meaningful with
        ``release_resource_workflow``. Set it False for an app that already
        maintains its own ``CHANGELOG.md``: the resource inserts its entry
        ahead of the first ``## `` line, which in a file managed by another
        tool lands between that tool's anchor and its heading and duplicates
        the release. ``ol-analytics-api`` does this -- scriv collects
        hand-written fragments during the version bump. Two registered apps
        sharing one repo would also have to set it False, or both flows would
        write the one file; none does since mit-learn-nextjs moved to
        ``mitodl/learn-frontend``.
    :param release_kind: What a release of this app ships. ``"k8s"`` builds a
        container image and deploys it with the app's Pulumi stacks. ``"tag"``
        deploys nothing: its consumers check the repository out at a tag. RC
        consumers track the newest release tag and Production consumers the
        newest ``production/<version>`` tag, which closing the gate issue
        creates (ocw-hugo-themes and ocw-hugo-projects, read by ocw-studio's
        site pipelines). The two kinds have different pipelines and job names;
        the release bot reads the names from here.
    :param release_bot_name: The name the release bot uses for this app: in
        every Slack message and as the ``<app>`` of a ``/doof`` command. Only
        set it when the people releasing the app know it by another name than
        its registry key (``mit-learn-nextjs`` is the ``learn-frontend``
        repository). The registry key still names everything the pipeline
        creates -- the Concourse pipeline, its jobs and resources, and the
        release gate issue titles -- and Doof keeps accepting it in commands.
    """

    github_repo: str | None = None
    repo_main_branch: str = "main"
    slack_channel: str | None = None
    release_resource_workflow: bool = False
    release_changelog: bool = True
    release_kind: Literal["k8s", "tag"] = "k8s"
    release_bot_name: str | None = None


APPS: dict[str, AppRegistration] = {
    "learn-ai": AppRegistration(
        slack_channel="product-learn-ai", release_resource_workflow=True
    ),
    "micromasters": AppRegistration(
        repo_main_branch="master",
        slack_channel="product-micromasters",
        release_resource_workflow=True,
    ),
    "mit-learn": AppRegistration(
        slack_channel="product-mit-learn", release_resource_workflow=True
    ),
    # The MIT Learn frontend, split out of mit-learn into its own repository
    # (https://github.com/mitodl/hq/discussions/14733). It keeps mit-learn's
    # Slack channel; the release bot names the app in every message, by its
    # repository's name.
    "mit-learn-nextjs": AppRegistration(
        github_repo="mitodl/learn-frontend",
        slack_channel="product-mit-learn",
        release_resource_workflow=True,
        release_bot_name="learn-frontend",
    ),
    "mitxonline": AppRegistration(
        slack_channel="product-mitx-online", release_resource_workflow=True
    ),
    # Tag-only releases (release_kind="tag"): ocw-studio's site pipelines read
    # the release tags, so nothing advances the release and release-candidate
    # branches any more. One channel, which the OCW team reads, serves both:
    # ocw-hugo-projects is released rarely and never had a channel of its own.
    "ocw-hugo-projects": AppRegistration(
        slack_channel="doof-ocw-hugo-themes",
        release_resource_workflow=True,
        release_kind="tag",
    ),
    "ocw-hugo-themes": AppRegistration(
        slack_channel="doof-ocw-hugo-themes",
        release_resource_workflow=True,
        release_kind="tag",
    ),
    "ocw-studio": AppRegistration(
        repo_main_branch="master",
        slack_channel="product-ocw",
        release_resource_workflow=True,
    ),
    "odl-video-service": AppRegistration(
        repo_main_branch="master",
        slack_channel="product-ovs",
        release_resource_workflow=True,
    ),
    # No app-specific channel given -- falls back to RELEASE_ANNOUNCE_CHANNEL.
    # Keeps its own scriv-managed CHANGELOG.md (see bin/collect-changelog in
    # that repo), so the resource must not write one too.
    "ol-analytics-api": AppRegistration(
        release_resource_workflow=True, release_changelog=False
    ),
    "xpro": AppRegistration(
        github_repo="mitodl/mitxpro",
        repo_main_branch="master",
        slack_channel="product-xpro",
        release_resource_workflow=True,
    ),
}


def github_repo(app_name: str) -> str:
    """Return the "owner/repo" slug for the given app."""
    entry = APPS.get(app_name)
    if entry and entry.github_repo:
        return entry.github_repo
    return f"mitodl/{app_name}"


def repo_main_branch(app_name: str) -> str:
    """Return the default branch of the given app's repo."""
    entry = APPS.get(app_name)
    return entry.repo_main_branch if entry else "main"


def slack_channel(app_name: str) -> str | None:
    """Return the configured Slack channel for release notifications, if any."""
    entry = APPS.get(app_name)
    return entry.slack_channel if entry else None


def release_resource_workflow(app_name: str) -> bool:
    """Return whether the given app runs the modernized release-resource pipeline."""
    entry = APPS.get(app_name)
    return bool(entry and entry.release_resource_workflow)


def release_kind(app_name: str) -> Literal["k8s", "tag"]:
    """Return what a release of the given app ships; see AppRegistration."""
    entry = APPS.get(app_name)
    return entry.release_kind if entry else "k8s"


def release_bot_name(app_name: str) -> str:
    """Return the name the release bot uses for the given app; see AppRegistration."""
    entry = APPS.get(app_name)
    return entry.release_bot_name or app_name if entry else app_name


#: Production tags of a tag-only release are this prefix plus the version.
PRODUCTION_TAG_PREFIX = "production/"


def release_job_names(app_name: str) -> dict[str, str]:
    """Return the release jobs the release bot drives, by role.

    ``release`` cuts a release (and a hotfix), ``qa`` is the job that makes it
    deployable to Production (QA for a k8s app, the RC job for a tag-only one),
    ``production`` is the job the release gate triggers, and ``abandon`` tears
    an in-flight release down.
    """
    if release_kind(app_name) == "tag":
        return {
            "release": f"cut-{app_name}-release",
            "qa": f"deploy-{app_name}-rc",
            "production": f"promote-{app_name}-production",
            "abandon": f"abandon-{app_name}-release",
        }
    return {
        "release": f"build-{app_name}-release-image",
        "qa": f"deploy-ol-application-{app_name}-qa",
        "production": f"deploy-ol-application-{app_name}-production",
        "abandon": f"abandon-{app_name}-release",
    }


def release_changelog(app_name: str) -> bool:
    """Return whether the release resource writes a generated CHANGELOG.md entry."""
    entry = APPS.get(app_name)
    return entry.release_changelog if entry else True


#: GitHub App id for `ol-release-bot`, the identity the Concourse `release`,
#: `github-issues` and `github-deployments` resources authenticate as. This is the
#: APP id (`app_id`), not the installation id -- ruleset bypass actors key on the
#: former. Re-derive with:
#:
#:     gh api /orgs/mitodl/installations \
#:       --jq '.installations[] | select(.app_slug=="ol-release-bot") | .app_id'
#:
#: Lives here rather than in the GitHub Pulumi stacks because both of them need it
#: and neither owns it: it is a fact about the release workflow, which this module
#: is the registry for.
RELEASE_BOT_APP_ID = 4437866

#: GitHub App id for `ol-data-platform`, the identity Dagster authenticates as when
#: it writes to GitHub: committing the instructor user list to access-forge and
#: opening program unpublish-review issues on mit-learn. Its credentials live in
#: `src/bridge/secrets/ol_data/global.yaml` and reach Vault through the dagster
#: stack. Re-derive with:
#:
#:     gh api /orgs/mitodl/installations \
#:       --jq '.installations[] | select(.app_slug=="ol-data-platform") | .app_id'
DATA_PLATFORM_APP_ID = 5126620


def release_workflow_repos() -> frozenset[str]:
    """Return the "owner/repo" slugs of apps on the ol-release-bot release workflow.

    Only apps that set ``AppRegistration.release_resource_workflow``. The
    github-repositories stack grants the ol-release-bot App its bypass and builds
    the ``production/*`` tag ruleset on exactly these repos, so a registered app
    that has not opted in gets neither.

    Until every app had flipped (mit-learn, the last, on 2026-12-22), this returned
    every registered app instead: an over-grant on purpose (decision: Tobias,
    2026-09-01) so that a pipeline flip needed no privileged GitHub edit alongside
    it, the step that stranded ol-analytics-api's ``releases/2026.8.28.2`` in
    production unmerged when the bypass was missing. With nothing left to flip,
    the over-grant bought nothing.

    SO FLIPPING AN APP NOW CHANGES ITS RULESETS: the App's bypass and the
    ``production/*`` tag protection both follow the flag. The github-repositories
    stack watches this file and re-runs on the flip, behind its deploy gate.
    Approve that deploy before the app's first release finishes: the release's
    ``finish`` pushes the merge-back to the default branch as the App, which its
    required checks refuse without the bypass. Flipping an app back to False
    deletes its ``production-tags`` ruleset, which is created with
    ``protect=True``, so run ``pulumi state unprotect`` on it first or that deploy
    fails.

    Deduplicated, because two app entries could share one repo, as ``mit-learn``
    and ``mit-learn-nextjs`` did until the frontend moved to
    ``mitodl/learn-frontend``.
    """
    return frozenset(
        github_repo(app_name)
        for app_name in APPS
        if release_resource_workflow(app_name)
    )
