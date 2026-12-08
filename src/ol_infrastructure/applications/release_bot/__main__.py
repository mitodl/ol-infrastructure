"""
Pulumi stack to deploy the release bot.

This stack:
1. Deploys the release bot to Kubernetes (image built and pushed to ECR
   by the Concourse simple_pulumi pipeline, including the ECR repository
   itself)
2. Creates necessary secrets

The bot uses Slack Socket Mode (outbound WebSocket) — no Service or Ingress required.
Single replica: Socket Mode connections are not multiplexed.
"""

import json
import re
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pulumi_aws as aws
import pulumi_kubernetes as kubernetes
from pulumi import Config, export, log, runtime

from bridge.secrets.sops import read_yaml_secrets
from bridge.settings.apps import APPS
from bridge.settings.apps import github_repo as app_github_repo
from bridge.settings.apps import release_job_names as app_release_job_names
from bridge.settings.apps import (
    release_resource_workflow as app_release_resource_workflow,
)
from bridge.settings.apps import repo_main_branch as app_repo_main_branch
from bridge.settings.apps import slack_channel as app_slack_channel
from bridge.settings.libraries import LIBRARIES, UNPUBLISHABLE_LIBRARIES
from bridge.settings.security_fix_owners import (
    FALLBACK_OWNER_TEAMS,
    NON_DEVELOPER_GITHUB_LOGINS,
    REPO_OWNERS,
    SECURITY_PILOT_REPOS,
)
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.aws.eks_helper import setup_k8s_provider
from ol_infrastructure.lib.ol_types import AWSBase, BusinessUnit, Environment
from ol_infrastructure.lib.pulumi_helper import (
    format_docker_image_ref,
    make_stack_reference,
    parse_stack,
)

stack_info = parse_stack()
log.info(f"{stack_info=}")

aws_config = AWSBase(
    tags={
        "OU": BusinessUnit.operations,
        "Environment": Environment.operations,
    },
)

# Singleton service (stack name "default") -- always deployed against the
# applications cluster's Production stage, so the target is hardcoded rather
# than derived from stack_info.
cluster_stack = make_stack_reference(projects.EKS, "applications.Production")
setup_k8s_provider(kubeconfig=cluster_stack.require_output("kube_config"))

bot_secrets = read_yaml_secrets(Path("release_bot/secrets.production.yaml"))
concourse_ops_secrets = read_yaml_secrets(Path("concourse/operations.production.yaml"))
# Same GitHub App installation Concourse's github-issues resource type can use
# via auth_method="app" (ol_concourse.lib.resources.github_issues) -- sharing
# one App instead of each consumer holding its own long-lived PAT. Backed by
# the "shared/github_app" entry, the same Vault-synced secret k8s_apps/
# pipeline.py references as ((github_app.release_bot_app_id)) etc. Named
# "github_app" rather than "github" because every Concourse team already has
# its own team-scoped "github" secret (e.g. secret-concourse/infrastructure/
# github) -- Concourse's Vault credential manager tries team-scoped paths
# before the shared fallback, so "github" alone would resolve to the wrong,
# fieldless secret for any pipeline in a team that already has one.
github_secrets = concourse_ops_secrets["pipelines"]["shared/github_app"]
github_app_id = github_secrets["release_bot_app_id"]
github_app_installation_id = github_secrets["release_bot_app_installation_id"]
github_app_private_key = github_secrets["release_bot_app_pem"]

bot_config = Config("release_bot")
concourse_url = bot_config.get("concourse_url") or "https://cicd.odl.mit.edu"
# Fallback Slack channel for "ready to promote" notifications when an app
# doesn't set its own `channel` in repos_config (e.g. ol-analytics-api,
# which has no dedicated product channel yet).
release_announce_channel = (
    bot_config.get("release_announce_channel") or "product-infrastructure"
)
# How long a release may sit cut-but-unfinished before the bot reports it in
# Slack. Left unset the bot uses 16h; see _DEFAULT_STUCK_AFTER_HOURS in bot.py.
release_stuck_after_hours = bot_config.get("release_stuck_after_hours")
# Weekdays (Monday is 0) on which no release is finished, without an override.
# Left unset the bot blocks Friday ("4"); "none" turns the automatic block off,
# e.g. while introducing it or during a multi-app push.
block_weekdays = bot_config.get("block_weekdays")

# Derived from bridge.settings.apps -- the shared app registry also used by
# the Concourse pipeline generator (k8s_apps/pipeline.py) -- so an app's repo,
# branch, and Slack channel are defined in exactly one place. The Pulumi
# config override below still lets a specific stack diverge if it ever needs
# to (e.g. testing against a fork).
default_repos_config = {
    app_name: {
        "pipeline": f"{app_name}-pipeline",
        "repo": app_github_repo(app_name),
        "branch": app_repo_main_branch(app_name),
        # Apps still on the legacy release-candidate/release pipeline are
        # published here too, and the bot refuses their release commands
        # rather than dropping them from its vocabulary: "still on the legacy
        # pipeline" is the answer someone typing `/doof release <app>` needs,
        # and it is also what makes the rollout a one-field change in
        # bridge.settings.apps.
        "release_workflow": app_release_resource_workflow(app_name),
        **{f"{role}_job": job for role, job in app_release_job_names(app_name).items()},
        **(
            {"channel": app_slack_channel(app_name)}
            if app_slack_channel(app_name)
            else {}
        ),
    }
    for app_name in APPS
}
repos_config = bot_config.get_object("repos_config") or default_repos_config
REPOS_CONFIG = json.dumps(repos_config)

# Publishable libraries, from the registry that is their single source of
# truth. Separate from repos_config because a library is published rather than
# released: no RC/Production split, no release issue, no checklist gate -- and
# critically, a different Concourse team (`main`, not the `infrastructure`
# team CONCOURSE_TEAM names below), which is why `/doof publish` could not have
# worked against an app-shaped config no matter what job it asked for.
LIBRARIES_CONFIG = json.dumps(
    {
        name: {
            "pipeline": lib.pipeline,
            "team": lib.team,
            "publish_job": lib.publish_job,
            "package_job_prefix": lib.package_job_prefix,
            "github_repo": lib.github_repo,
            "registry": lib.registry,
        }
        for name, lib in LIBRARIES.items()
    }
)
# Libraries Doof could publish that have no Concourse pipeline, mapped to why,
# so the bot answers a request for one instead of calling it unknown.
UNPUBLISHABLE_LIBRARIES_CONFIG = json.dumps(UNPUBLISHABLE_LIBRARIES)


# Cuts emails to their local part in the validation errors below: `pulumi up`
# can run in Concourse, whose build log is more widely readable than the secret.
def _redact(identity: str) -> str:
    return identity.split("@", 1)[0] or "(blank)"


# Commit identity -> Slack member id, for authors whose commit email isn't their
# Slack email (slack_users.py). In SOPS rather than bridge.settings because this
# repo is public, and one JSON string rather than a YAML mapping because SOPS
# leaves keys in plaintext. Optional, so a bot image newer than the secret boots.
slack_user_overrides = bot_secrets.get("slack-user-overrides") or ""
if slack_user_overrides:
    # Fail `pulumi up` on a bad entry instead of crash-looping the pod (bad JSON)
    # or dropping it at boot (bad member id). The regex matches
    # slack_users._SLACK_USER_ID_RE; keep them in step.
    _overrides = json.loads(slack_user_overrides)
    if not isinstance(_overrides, dict):
        msg = (
            "slack-user-overrides must be a JSON object of identity -> Slack "
            f"member id, got {type(_overrides).__name__}"
        )
        raise TypeError(msg)

    _bad = sorted(
        _redact(identity)
        for identity, user_id in _overrides.items()
        if not identity.strip()
        or not re.match(r"^[UW][A-Z0-9]{7,}$", str(user_id).strip().lstrip("@").upper())
    )
    if _bad:
        msg = (
            "slack-user-overrides entries must map an identity to a Slack member "
            f"id (U… or W…), not a display name, handle, or email: {', '.join(_bad)}"
        )
        raise ValueError(msg)
    # Keys are lowercased at load, so case-only duplicates would drop one.
    _collisions = sorted(
        {
            _redact(identity.strip().lower())
            for identity in _overrides
            if sum(
                other.strip().lower() == identity.strip().lower()
                for other in _overrides
            )
            > 1
        }
    )
    if _collisions:
        msg = (
            "slack-user-overrides has entries differing only by case, which "
            f"collapse into one at load: {', '.join(_collisions)}"
        )
        raise ValueError(msg)

# The security fix owners job's own GitHub App (security_fix_owners.py), deliberately
# not the shared ol-release-bot App above: that one can bypass branch protection
# on every repo it's installed on. Optional, so this stack applies before an org
# admin has created the App; the job stays off until all three are set.
security_app_secrets = {
    key: str(bot_secrets.get(f"security-fixes-github-app-{key}") or "")
    for key in ("id", "installation-id", "private-key")
}
if any(security_app_secrets.values()) and not all(security_app_secrets.values()):
    msg = (
        "security-fixes-github-app-id, -installation-id and -private-key must be set "
        "together, or none of them"
    )
    raise ValueError(msg)
security_app_configured = all(security_app_secrets.values())
# The security fix owners job's settings, from `release_bot:security_fix_owners_*`
# in Pulumi.default.yaml (see security_fix_owners.Settings for what each does).
# Unset keys fall back to the bot's own defaults. Checked here so a typo fails
# `pulumi up` instead of being logged and ignored at boot.
security_fix_owners_settings = {
    env_name: value
    for key, env_name in (
        ("security_fix_owners_assign", "SECURITY_FIX_OWNERS_ASSIGN"),
        ("security_fix_owners_run_at", "SECURITY_FIX_OWNERS_RUN_AT"),
        ("security_fix_owners_timezone", "SECURITY_FIX_OWNERS_TIMEZONE"),
        ("security_fix_owners_committer_days", "SECURITY_FIX_OWNERS_COMMITTER_DAYS"),
        ("security_fix_owners_post", "SECURITY_FIX_OWNERS_POST"),
        ("security_fix_owners_discussion_repo", "SECURITY_FIX_OWNERS_DISCUSSION_REPO"),
        (
            "security_fix_owners_discussion_category",
            "SECURITY_FIX_OWNERS_DISCUSSION_CATEGORY",
        ),
        ("security_fix_owners_follow_up_days", "SECURITY_FIX_OWNERS_FOLLOW_UP_DAYS"),
        (
            "security_fix_owners_critical_follow_up_days",
            "SECURITY_FIX_OWNERS_CRITICAL_FOLLOW_UP_DAYS",
        ),
        ("security_fix_owners_alert_days", "SECURITY_FIX_OWNERS_ALERT_DAYS"),
        ("security_fix_owners_health_weekday", "SECURITY_FIX_OWNERS_HEALTH_WEEKDAY"),
        ("security_fix_owners_stale_days", "SECURITY_FIX_OWNERS_STALE_DAYS"),
        ("security_fix_owners_health_post", "SECURITY_FIX_OWNERS_HEALTH_POST"),
        ("security_fix_owners_health_channel", "SECURITY_FIX_OWNERS_HEALTH_CHANNEL"),
    )
    if (value := bot_config.get(key))
}
for _switch in ("ASSIGN", "POST", "HEALTH_POST"):
    if security_fix_owners_settings.get(
        f"SECURITY_FIX_OWNERS_{_switch}", "false"
    ).lower() not in {"true", "false"}:
        msg = (
            f"release_bot:security_fix_owners_{_switch.lower()} must be "
            '"true" or "false"'
        )
        raise ValueError(msg)
if "SECURITY_FIX_OWNERS_RUN_AT" in security_fix_owners_settings:
    # Same rule as security_fix_owners.parse_run_at: HH:MM, before 23:00.
    _run_at = security_fix_owners_settings["SECURITY_FIX_OWNERS_RUN_AT"]
    if len(_run_at) != len("HH:MM") or time.fromisoformat(_run_at) >= time(23, 0):
        msg = "release_bot:security_fix_owners_run_at must be HH:MM, before 23:00"
        raise ValueError(msg)
# Same rule as security_fix_owners.parse_weekday: Monday to Friday. Repeated
# because the bot's image holds only release_bot/*.py and this runs outside it.
if security_fix_owners_settings.get(
    "SECURITY_FIX_OWNERS_HEALTH_WEEKDAY", "monday"
).lower() not in {"monday", "tuesday", "wednesday", "thursday", "friday"}:
    msg = "release_bot:security_fix_owners_health_weekday must be Monday to Friday"
    raise ValueError(msg)
if "SECURITY_FIX_OWNERS_TIMEZONE" in security_fix_owners_settings:
    ZoneInfo(security_fix_owners_settings["SECURITY_FIX_OWNERS_TIMEZONE"])
for _days in ("COMMITTER", "FOLLOW_UP", "CRITICAL_FOLLOW_UP", "ALERT", "STALE"):
    _value = security_fix_owners_settings.get(f"SECURITY_FIX_OWNERS_{_days}_DAYS", "1")
    if not _value.isdigit() or int(_value) < 1:
        msg = (
            f"release_bot:security_fix_owners_{_days.lower()}_days must be a whole "
            f"number of at least 1, not {_value!r}"
        )
        raise ValueError(msg)

resource_name = "release-bot-production"
namespace = "operations"

# The ECR repository itself is created (idempotently) by the Concourse
# simple_pulumi image-build job on push, not managed here. The image is
# pinned by digest (RELEASE_BOT_DOCKER_SHA, set by the build job) rather
# than the mutable "latest" tag, so a new push actually changes this
# Deployment's pod spec and triggers a rollout instead of silently leaving
# the running pod on a stale image.
aws_account = aws.get_caller_identity()
image_repository = (
    f"{aws_account.account_id}.dkr.ecr.{aws_config.region}.amazonaws.com"
    f"/{resource_name}"
)
bot_image_name = format_docker_image_ref(image_repository, "RELEASE_BOT")

secret_resource_name = "release-bot-secret-production"  # pragma: allowlist secret  # noqa: S105
bot_secret_data = {
    # The bot token needs "users:read.email" on top of the usual
    # chat/commands scopes: slack_users.py resolves each commit author's
    # email to a Slack id so release notifications @-mention real people
    # instead of pasting addresses. Without the scope the bot logs one
    # error and degrades to plain-text names. "users:read" is wanted on top
    # of that, for the boot-time check that every slack-user-overrides
    # entry still points at a live account.
    "slack-bot-token": bot_secrets["slack-bot-token"],
    "slack-app-token": bot_secrets["slack-app-token"],
    "slack-user-overrides": slack_user_overrides,
    "concourse-user": bot_secrets["concourse-username"],
    "concourse-password": bot_secrets["concourse-password"],
    "github-app-id": str(github_app_id),
    "github-app-installation-id": str(github_app_installation_id),
    "github-app-private-key": github_app_private_key,
    **(
        {
            f"security-fixes-github-app-{key}": value
            for key, value in security_app_secrets.items()
        }
        if security_app_configured
        else {}
    ),
}
bot_secret = kubernetes.core.v1.Secret(
    "release-bot-secret-production",  # pragma: allowlist secret
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=secret_resource_name,
        namespace=namespace,
    ),
    string_data=bot_secret_data,
)


# Adding a key replaces the Secret, so a preview reports `creation failed:
# secrets "release-bot-secret-production" already exists`. That's the dry-run
# create, not a blocked update; #5169 shipped the same way.
#
# Env vars are only read at container start, so the pod template carries the
# Secret's resourceVersion to roll the pod on any Secret change. Not a content
# checksum: that would put a hash of credentials on the Deployment (CodeQL
# py/weak-sensitive-data-hashing).
def _secret_resource_version(metadata) -> str:
    # "" only in a preview of a replace. After a real apply it would freeze the
    # annotation and stop rolling the pod, so fail instead.
    if metadata.resource_version:
        return metadata.resource_version
    if runtime.is_dry_run():
        return ""
    msg = (
        "release-bot Secret has no resourceVersion after apply, so the pod "
        "template cannot track it and Secret edits would not restart the bot"
    )
    raise RuntimeError(msg)


bot_secret_version_annotation = {
    "release-bot/secret-resource-version": bot_secret.metadata.apply(
        _secret_resource_version
    ),
}


def _secret_env(name: str, key: str) -> kubernetes.core.v1.EnvVarArgs:
    return kubernetes.core.v1.EnvVarArgs(
        name=name,
        value_from=kubernetes.core.v1.EnvVarSourceArgs(
            secret_key_ref=kubernetes.core.v1.SecretKeySelectorArgs(
                name=secret_resource_name,
                key=key,
            )
        ),
    )


bot_deployment = kubernetes.apps.v1.Deployment(
    "release-bot-deployment-production",
    metadata=kubernetes.meta.v1.ObjectMetaArgs(
        name=resource_name,
        namespace=namespace,
        labels={
            "app": resource_name,
            "ou": BusinessUnit.operations,
            "environment": "production",
        },
    ),
    spec=kubernetes.apps.v1.DeploymentSpecArgs(
        # Single replica is intentional, not an oversight: Slack Socket Mode maintains
        # one persistent WebSocket per app-level token. Running 2+ replicas (the
        # original design target in #4485) would have each replica open a competing
        # connection, and Slack distributes events non-deterministically across them,
        # silently dropping interactions (e.g. button clicks) on whichever replica
        # lacks the Bolt app state for that interaction. Scaling this out safely would
        # require either leader-election so only one replica holds the live socket, or
        # moving off Socket Mode to Slack's HTTP Events API (which needs a public
        # ingress). Neither is implemented; #4485's acceptance criteria have been
        # updated to reflect single-replica as the accepted tradeoff for this phase.
        replicas=1,
        selector=kubernetes.meta.v1.LabelSelectorArgs(
            match_labels={"app": resource_name},
        ),
        template=kubernetes.core.v1.PodTemplateSpecArgs(
            metadata=kubernetes.meta.v1.ObjectMetaArgs(
                labels={"app": resource_name},
                annotations=bot_secret_version_annotation,
            ),
            spec=kubernetes.core.v1.PodSpecArgs(
                containers=[
                    kubernetes.core.v1.ContainerArgs(
                        name="release-bot",
                        image=bot_image_name,
                        env=[
                            _secret_env("SLACK_BOT_TOKEN", "slack-bot-token"),
                            _secret_env("SLACK_APP_TOKEN", "slack-app-token"),
                            _secret_env("SLACK_USER_OVERRIDES", "slack-user-overrides"),
                            _secret_env("CONCOURSE_USER", "concourse-user"),
                            _secret_env("CONCOURSE_PASSWORD", "concourse-password"),
                            _secret_env("GITHUB_APP_ID", "github-app-id"),
                            _secret_env(
                                "GITHUB_APP_INSTALLATION_ID",
                                "github-app-installation-id",
                            ),
                            _secret_env(
                                "GITHUB_APP_PRIVATE_KEY", "github-app-private-key"
                            ),
                            *(
                                [
                                    _secret_env(
                                        env_name, f"security-fixes-github-app-{key}"
                                    )
                                    for key, env_name in (
                                        ("id", "SECURITY_FIXES_GITHUB_APP_ID"),
                                        (
                                            "installation-id",
                                            "SECURITY_FIXES_GITHUB_APP_INSTALLATION_ID",
                                        ),
                                        (
                                            "private-key",
                                            "SECURITY_FIXES_GITHUB_APP_PRIVATE_KEY",
                                        ),
                                    )
                                ]
                                if security_app_configured
                                else []
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="NON_DEVELOPER_GITHUB_LOGINS",
                                value=json.dumps(list(NON_DEVELOPER_GITHUB_LOGINS)),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="SECURITY_FIX_OWNER_TEAMS",
                                value=json.dumps(list(FALLBACK_OWNER_TEAMS)),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="SECURITY_FIX_REPO_OWNERS",
                                value=json.dumps(
                                    {r: list(o) for r, o in REPO_OWNERS.items()}
                                ),
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="SECURITY_FIXES_REPOS",
                                value=json.dumps(list(SECURITY_PILOT_REPOS)),
                            ),
                            *(
                                kubernetes.core.v1.EnvVarArgs(name=name, value=value)
                                for name, value in security_fix_owners_settings.items()
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="CONCOURSE_URL",
                                value=concourse_url,
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="CONCOURSE_TEAM",
                                value="infrastructure",
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="REPOS_CONFIG",
                                value=REPOS_CONFIG,
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="LIBRARIES_CONFIG",
                                value=LIBRARIES_CONFIG,
                            ),
                            kubernetes.core.v1.EnvVarArgs(
                                name="UNPUBLISHABLE_LIBRARIES",
                                value=UNPUBLISHABLE_LIBRARIES_CONFIG,
                            ),
                            *(
                                [
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="RELEASE_ANNOUNCE_CHANNEL",
                                        value=release_announce_channel,
                                    )
                                ]
                                if release_announce_channel
                                else []
                            ),
                            *(
                                [
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="BLOCK_WEEKDAYS",
                                        value=block_weekdays,
                                    )
                                ]
                                if block_weekdays is not None
                                else []
                            ),
                            *(
                                [
                                    kubernetes.core.v1.EnvVarArgs(
                                        name="RELEASE_STUCK_AFTER_HOURS",
                                        value=release_stuck_after_hours,
                                    )
                                ]
                                if release_stuck_after_hours
                                else []
                            ),
                        ],
                        resources=kubernetes.core.v1.ResourceRequirementsArgs(
                            requests={
                                "cpu": "10m",
                                "memory": "128Mi",
                            },
                            limits={
                                "memory": "256Mi",
                            },
                        ),
                    ),
                ],
            ),
        ),
    ),
)

export("bot_image", bot_image_name)
