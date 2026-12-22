"""Per-repo rulesets: required status checks, and release-branch protection.

SEC-03 -- every repo in the org runs CI and none of it can block a merge. Closing that
needs the one rule the §5.4 org-ruleset design deliberately left per-repo, because check
names are per-repo facts and no org-wide ruleset can name them all.

A second, unrelated ruleset also lives here: `build_release_branches()` blocks deletion
and force-push on the `release`/`release-candidate` branches of repos still driven by
the release-script bot ("Doof"). See that function's docstring -- it exists because the
fleet-wide `delete_branch_on_merge` default silently deletes those branches on the PR
merge that promotes one to the other, and the classic branch protection that used to
prevent that is invisible to this stack and was dropped once already.

THERE IS NO DRY RUN. `enforcement: evaluate` does not exist on the Team plan -- the API
accepts the PUT and then does nothing at all (see organization/org_rulesets.py, which
spent a week inert believing otherwise). So a ruleset built here goes straight to
`active`, and a `context` string that does not exactly match a real check-run name
permanently blocks every PR on that repo with no signal other than a stuck PR. That is
the DX-02 failure mode, caused by the fix for SEC-03.

The only defence is that the names are checked against reality before they land:

    uv run bin/github-required-checks sample mit-learn --prs 20

scores each check name against the merged PRs where it COULD have reported -- the ones
whose head commit defines the job and whose workflow actually ran -- and only a name it
marks SAFE belongs in `required_status_checks`. A name missing from a PR that defined it
and ran its workflow is not a flake to round up: it is a check that some PR did not
produce, and requiring it blocks that kind of PR forever.

That scope is what makes the aggregate gates below requirable at all. A raw
"appeared on N of the last 40" reads a job added last week (`ci-gate`, 31/40 on
ol-infrastructure, every miss a branch cut before it existed) identically to a
path-filtered one (`Run zizmor`, 1/40, and permanently unrequirable). Only the first is
safe, and no percentage separates them.

WHAT MAKES A NAME UNSAFE TO REQUIRE, all observed live in this org on 2026-08-21:

  path-filtered workflows   `ol-infrastructure`'s `Run zizmor` only runs on PRs
                            touching `.github/workflows/**` (1 of the last 40). A
                            workflow that does not trigger produces no check run at
                            all, so the ruleset waits forever rather than passing.
                            The `on:` block states this outright, so
                            `bin/github-required-checks` reads it there and refuses
                            the name rather than inferring it from a count.
  unreliable reviewers      `Seer Code Review` (22/40) and
                            `copilot-pull-request-reviewer` (11/40) attach only
                            sometimes. They are advisory by design.
  matrix shard names        `mitxonline`'s `python-tests (1)`..`(4)`. See below: this is
                            not a hypothetical, the rename already happened.
  checks that fail on       A check that reports reliably can still fail on purpose.
  purpose                   `openapi-diff` is the case, and requiring it needed an
                            allowlist in the repo that produces it before it was
                            reasonable -- see the note on mit-learn below. Reporting
                            reliably and passing reliably are different properties;
                            only the first is a sampling question.

SAMPLE SIZE IS PART OF THE ANSWER. On 2026-08-21 `CodeQL` and `Analyze (*)` looked
perfectly stable at 20 PRs on ol-infrastructure and dropped to 38/40 at forty. (They
read 40/40 again on 2026-08-28, which is the point rather than a correction: a name
can look clean at any single window.) Twenty is not enough to clear a name.

THE MATRIX RENAME IS NOT A THOUGHT EXPERIMENT. In February 2026 mitxonline produced one
check named `python-tests`. Commit 63ded115 on 2026-07-23 ("Shard CI pytest run across a
4-way matrix") replaced it with `python-tests (1)`..`(4)`. Had this file required
`python-tests` before that date: the sharding PR blocks itself, somebody bypasses it
because the tests plainly pass, and from then on EVERY mitxonline PR blocks forever --
cause in one repo, symptom in a second, fix in a third. mitxonline also already
carries the shard count twice in its own ci.yml (`matrix: group: [1, 2, 3, 4]` and
`--splits 4`); a third copy over here is the wrong direction. Hence: no shard names
are required today, and `_allow_matrix_shard_checks` exists so that changing that
has to be deliberate.

WHAT IS ACTUALLY REQUIRED IS AN AGGREGATE GATE JOB, one per repo, and not the list of
job names an earlier draft of this file carried. A `ci-gate` job with `needs:` every
other job in its workflow, required as a single static context, puts the list of what
must pass in the file that owns the jobs -- so resizing a matrix and updating the gate
are one edit by one person in one repo, and the failure modes above stop being reachable
from here at all. `lehrer` had already done this for itself (`gate`, `fast-checks`)
before this work started.

Those jobs have since landed: ol-infrastructure #5567 (2026-08-24), mitxonline #3876
(2026-08-25), mit-learn #3825. Each `needs:` every job in its workflow and runs under
`if: always()`, without which a failed dependency skips the gate and GitHub reads a
skipped required check as satisfied.

`mit-learn` requires `openapi-diff` as well, by its own job name, and that is not the
list creeping back. `needs:` only reaches jobs in the same workflow file: mit-learn's
oasdiff check lives in `openapi-diff.yml` on a `pull_request` trigger while `ci-gate`
sits in `ci.yml` on `push`, so no gate can absorb it.

Giving that workflow a gate of its own was tried and reverted (mit-learn #3856). It buys
only protection against somebody renaming a single job, since the workflow has one job
and no matrix -- and it pays for that with a required context carrying no history, an
extra job on every PR, and a second repo that has to merge before this stack can be
applied. `openapi-diff` has reported on 40 of the last 40 mit-learn PRs. A rename would
be caught by `drift` as a loud CI failure rather than a wedged repo, which is the risk
the gate was supposed to cover.

Requiring it at all is safe only because mit-learn #3825 gave it an `--err-ignore`
allowlist (`openapi/oasdiff-err-ignore.txt`): before that it went red on INTENTIONAL
breaking API changes -- red at merge on 8 of the last 40 mit-learn PRs, release PRs
included -- and requiring it would have forced a bypass on every deliberate API change,
which trains people to bypass. Now such a change adds a line to a reviewed file in the
repo that made it. If that allowlist turns out to be unusable in practice, drop
`openapi-diff` from mit-learn's YAML; `ci-gate` is unaffected.

WHAT THE GATE DOES NOT FIX is a branch older than the gate itself. A PR cut before
`ci-gate` existed does not define the job, so it produces no such check and hangs with
nothing to re-run -- and unlike a wrong name this resolves itself on a rebase. On
2026-08-28 that was 45 of 46 open mit-learn PRs, 37 of 45 on mitxonline and 19 of 44 on
ol-infrastructure. `bin/github-required-checks blocked` lists them by name and exits
non-zero, and is the check to run immediately before `pulumi up` rather than after.

BYPASS MIRRORS THE ORG RULESETS, AND THAT IS A NARROWER CHOICE THAN IT LOOKS.
`_BYPASS` copies the team entries of `_ADMIN_BYPASS` from
organization/org_rulesets.py: owners `always`,
`odl-engineering` and `arbisoft-contractors` at `pull_request`. So a human on either
team can still merge a red build, and for humans this rule is advisory.

That is deliberate, and it still fixes the failure that prompted the work, because
every bypass actor here is a TEAM and the actor that caused the harm is an App.

  AMENDED 2026-09-01. That is no longer literally true: `ol-release-bot` is an App
  and holds `always` on the required-status-checks rulesets of the repos it
  releases. The argument below is unaffected -- it turns on `renovate[bot]` in
  particular having no bypass entry, not on Apps being categorically excluded. The
  test to apply to any future App entry is whether that App merges PRs, which
  ol-release-bot does not and cannot: its installation holds `pull_requests: read`.

On 2026-08-21
Renovate merged mit-learn #3812-#3816 in 71 seconds, two of them with `python-tests`
already red on their own branch, breaking `main` and costing a revert (#3822) three
hours later. The same thing had been running quietly on ol-infrastructure: 12 of the
last 40 merges landed with `test` red, and every single one was a Renovate PR
(#5529-#5537, #5553-#5555). `renovate[bot]` is in no team, so no bypass here applies to
it, and GitHub's auto-merge honours required checks regardless of who is bypass-listed.

The chain that produced those merges: the shared Renovate config extends
`:automergeMinor`, `platformAutomerge` defaults to `true`, so Renovate hands the merge
to GitHub auto-merge, which waits for "all required reviews and status checks". Required
checks were zero, so the wait was instant and the approval from the `renovate-approve`
App was the only gate. Auto-merge is not the bug; the empty list was.

TEAM IDS COME FROM `archetypes.TEAM_IDS`, not from the `organization` project's
`teams.py`. They are two separate Pulumi projects; importing across them would
re-declare every `Team` resource inside this stack. Same reasoning as
`repository.py`'s `TeamRepository`.
"""

import re
from typing import Any

import pulumi_github as github
from pulumi import ResourceOptions

from bridge.settings.apps import (
    PRODUCTION_TAG_PREFIX,
    RELEASE_BOT_APP_ID,
    release_workflow_repos,
)
from ol_infrastructure.saas.github.repositories import archetypes

#: Mirrors the THREE TEAM ENTRIES of `_ADMIN_BYPASS` in organization/org_rulesets.py
#: (decision: Tobias, 2026-08-21). See the module docstring for what that does and
#: does not buy.
#:
#: No longer a character-for-character mirror: `_ADMIN_BYPASS` also carries
#: ol-release-bot, which applies to every tier-1 default branch org-wide, whereas
#: here the App belongs only on the repos it actually releases. That split is
#: `_RELEASE_BOT_BYPASS` and `_required_checks_bypass()` below.
_BYPASS = [
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["odl-engineering-owners"],
        bypass_mode="always",
    ),
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["arbisoft-contractors"],
        bypass_mode="pull_request",
    ),
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["odl-engineering"],
        bypass_mode="pull_request",
    ),
]

#: ol-release-bot, added by hand on 2026-09-01 and registered here so an apply does
#: not revert it. See the matching entry in organization/org_rulesets.py for the full
#: reasoning; the short version is that `action: finish` pushes a merge commit
#: straight at the default branch, and a freshly pushed commit carries no check runs,
#: so `required_status_checks` rejects it before any check can report.
#:
#: NOT FOLDED INTO `_BYPASS`, deliberately. That list is shared with
#: `build_release_branches()`, and the App has no business bypassing deletion and
#: force-push on `release`/`release-candidate` -- see that function.
_RELEASE_BOT_BYPASS = github.RepositoryRulesetBypassActorArgs(
    actor_type="Integration",
    actor_id=RELEASE_BOT_APP_ID,
    bypass_mode="always",
)

#: "owner/repo" slugs from `bridge.settings.apps.APPS`, the registry the Concourse
#: pipeline generator and the release bot already share. Read once at import.
_RELEASE_WORKFLOW_REPOS = release_workflow_repos()


def _required_checks_bypass(
    name: str,
) -> list[github.RepositoryRulesetBypassActorArgs]:
    """Bypass actors for one repo's required-status-checks ruleset.

    The App is added ONLY to repos registered in `bridge.settings.apps.APPS`.
    `ol-infrastructure` also requires `ci-gate` and correctly gets no entry: it is
    released by hand, so a bypass there would be privilege granted to an actor that
    never pushes to it.

    THAT SET IS WIDER THAN THE REPOS ACTUALLY ON THE NEW WORKFLOW, deliberately.
    `AppRegistration.release_resource_workflow` is the real opt-in and only the
    apps already migrated set it, so a legacy app registered in `APPS` gets a
    bypass here before the App releases it. Since mit-learn flipped, no
    registered app is still legacy.
    `release_workflow_repos()` carries the reasoning and the conditions for narrowing
    it later; the short version is that pre-granting keeps a pipeline flip from
    needing a privileged GitHub edit alongside it, which is the step that stranded a
    shipped release once already.

    Membership is derived rather than listed so the two cannot drift -- registering an
    app in `APPS` is what grants it the bypass, and a repo that declares no
    `required_status_checks` builds no ruleset here and needs nothing either way.
    """
    if f"mitodl/{name}" not in _RELEASE_WORKFLOW_REPOS:
        return _BYPASS
    return [*_BYPASS, _RELEASE_BOT_BYPASS]


#: GitHub's alias for whatever the repo's default branch is, so this does not have to
#: know which of `main` or `master` a repo is on. Same device as the org rulesets.
_DEFAULT_BRANCH_ONLY = github.RepositoryRulesetConditionsArgs(
    ref_name=github.RepositoryRulesetConditionsRefNameArgs(
        includes=["~DEFAULT_BRANCH"],
        excludes=[],
    ),
)

#: The name GitHub shows for the ruleset this module creates. Shared with
#: `bin/github-org-inventory`, which uses it to tell the checks WE require from the
#: ones a repo required for itself before Pulumi got there -- the two round-trip into
#: different YAML keys. A literal in both places would drift.
REQUIRED_CHECKS_RULESET_NAME = "required-status-checks"

#: A check name ending in `(...)`: GitHub's rendering of one cell of a job matrix.
#: Matching it is not a correctness check -- these names are perfectly valid contexts
#: and requiring them works today. It exists so that requiring one is a decision
#: somebody made in the repo's YAML rather than a name that got copied out of a sample.
_MATRIX_SHARD = re.compile(r"\(.+\)$")


def _check(
    context: str,
) -> github.RepositoryRulesetRulesRequiredStatusChecksRequiredCheckArgs:
    """One required context.

    `integration_id` is left unset. Pinning a context to the app that produces it would
    stop a different app satisfying `test` with a green check of its own, but the ids
    are per-app facts the crawl does not record, and an id that is merely *wrong*
    produces the same permanent block a wrong name does. Worth adding once the crawl
    records them; not worth guessing.
    """
    return github.RepositoryRulesetRulesRequiredStatusChecksRequiredCheckArgs(
        context=context,
    )


#: The name GitHub shows for the release-branch ruleset this module creates.
RELEASE_BRANCHES_RULESET_NAME = "protected-release-branches"

#: The name GitHub shows for the Copilot review ruleset this module creates. Shared
#: with `bin/github-org-inventory` for the same reason as
#: `REQUIRED_CHECKS_RULESET_NAME`.
COPILOT_REVIEW_RULESET_NAME = "copilot-code-review"


def _release_branch_conditions(
    branches: list[str],
) -> github.RepositoryRulesetConditionsArgs:
    return github.RepositoryRulesetConditionsArgs(
        ref_name=github.RepositoryRulesetConditionsRefNameArgs(
            includes=[f"refs/heads/{branch}" for branch in branches],
            excludes=[],
        ),
    )


def build_release_branches(repo: dict[str, Any], repository: github.Repository) -> None:
    """Protect a repo's release branches from deletion and force-push.

    Targets `release`/`release-candidate`-style branches on repos still driven by
    the release-script bot ("Doof"): a persistent `release-candidate` branch gets
    promoted to `release` by merging a PR whose head is `release-candidate`, and the
    fleet-wide `delete_branch_on_merge` default (converged in #5468) deletes a PR's
    head branch on merge -- so without an explicit rule here, promoting a release
    deletes the branch the next release cycle needs to exist.

    This happened to `micromasters`: its `release-candidate` branch was deleted and
    never recreated, and its `release` branch carried no protection at all (2026-08-31
    audit). It is exactly the class of "invisible drift" org_rulesets.py warns
    about -- classic per-branch protection is not visible to this stack and isn't
    swept along with the rest of the org-ruleset migration, so restoring it here
    (rather than by hand through the UI) is what keeps a future sweep from silently
    dropping it again.

    Deliberately narrower than `build()`'s default-branch ruleset: only `deletion`
    and `non_fast_forward` are required. Nothing here asserts review counts or
    status checks on these branches -- they receive fast-forward promotions from a
    bot, not reviewed PRs from contributors, and `baseline-default-branch` /
    `tier-1-hardening` already don't apply here since both scope to
    `~DEFAULT_BRANCH` only.

    KEEPS PLAIN `_BYPASS`: ol-release-bot gets no entry, and that is not an
    oversight. `release` and `release-candidate` are the LEGACY Doof branch names,
    matched here as exact refs with no wildcard; the Concourse release resource
    works on `releases/<version>`, which these conditions cannot match, so the App
    never touches a ref this ruleset governs. Granting it deletion and force-push
    here would be privilege for a push that cannot happen. These rulesets become
    dead config once the last repo leaves the release-script workflow.
    """
    branches = repo.get("protected_release_branches")
    if not branches:
        return

    name = repo["name"]
    github.RepositoryRuleset(
        f"mitodl-repo-protected-release-branches-{name}",
        name=RELEASE_BRANCHES_RULESET_NAME,
        repository=name,
        target="branch",
        enforcement="active",
        bypass_actors=_BYPASS,
        conditions=_release_branch_conditions(sorted(branches)),
        rules=github.RepositoryRulesetRulesArgs(
            non_fast_forward=True,
            deletion=True,
        ),
        opts=ResourceOptions(protect=True, depends_on=[repository]),
    )


def build_copilot_review(repo: dict[str, Any], repository: github.Repository) -> None:
    """Request a Copilot code review on every PR to the repo's default branch.

    Opt-in per repo, by declaring `copilot_code_review` in its YAML. No repo does:
    automatic Copilot review was turned off org-wide on 2026-11-30. Per repo rather
    than an org ruleset targeting `tier` (decision 2026-10-26, closing the Copilot
    governance task in plan section 4.6), because Copilot reviews draw on the org's
    premium-request budget and add a reviewer to every PR, so which repos get it is a
    team decision.

    THE `deletion` AND `non_fast_forward` RULES AND THE EMPTY BYPASS LIST were carried
    over from the hand-made "Copilot review for default branch" rulesets this replaced,
    so a repo that opts in also gets a default branch nobody, org owners included, can
    delete or force-push. Without it, `baseline-default-branch` covers both rules but
    lets `odl-engineering-owners`, ol-release-bot and ol-data-platform bypass `always`.
    Turning Copilot review off on the original six repos (agent-kit, lehrer, mit-learn,
    ol-data-platform, ol-infrastructure, open-edx-plugins) accepted that fallback
    rather than keeping a separate lock for them.
    """
    parameters = repo.get(archetypes.COPILOT_REVIEW_KEY)
    if not parameters:
        return

    name = repo["name"]
    github.RepositoryRuleset(
        f"mitodl-repo-copilot-code-review-{name}",
        name=COPILOT_REVIEW_RULESET_NAME,
        repository=name,
        target="branch",
        enforcement="active",
        bypass_actors=[],
        conditions=_DEFAULT_BRANCH_ONLY,
        rules=github.RepositoryRulesetRulesArgs(
            deletion=True,
            non_fast_forward=True,
            copilot_code_review=github.RepositoryRulesetRulesCopilotCodeReviewArgs(
                review_draft_pull_requests=bool(
                    parameters.get("review_draft_pull_requests")
                ),
                review_on_push=bool(parameters.get("review_on_push")),
            ),
        ),
        opts=ResourceOptions(protect=True, depends_on=[repository]),
    )


#: The name GitHub shows for the pre-cutover freeze ruleset this module creates.
#: Shared with `bin/github-org-inventory`, which reads it back into the data.
PRE_CUTOVER_FREEZE_RULESET_NAME = "pre-cutover-freeze"

#: Only org owners get through the freeze. NOT `_BYPASS`: the two `pull_request`
#: teams in it are exactly who the freeze exists to stop, because their bypass on the
#: org rulesets and on `required-status-checks` lets them merge a PR with no review
#: and no CI while the repo's Actions are off.
_FREEZE_BYPASS = [
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["odl-engineering-owners"],
        bypass_mode="always",
    ),
]


def build_pre_cutover_freeze(
    repo: dict[str, Any], repository: github.Repository
) -> None:
    """Block every update to the default branch except by odl-engineering-owners.

    For a repo stood up ahead of a cutover as a mirror of another one (first use:
    `learn-frontend`, mirrored from `mit-learn`). Until cutover its `main` must change
    only through an owner's mirror push. The org rulesets do not hold that on their
    own: `odl-engineering` and `arbisoft-contractors` bypass them at `pull_request`,
    so either team can merge a PR into `main` with no review, and with Actions off no
    check ever reports to stop it.

    The `update` rule covers PR merges as well as pushes, since a merge is an update
    to the branch. Opt-in with `pre_cutover_freeze: true`; the cutover PR deletes the
    key, and Pulumi deletes the ruleset with it, so it is not `protect`ed.
    """
    if not repo.get(archetypes.PRE_CUTOVER_FREEZE_KEY):
        return

    name = repo["name"]
    github.RepositoryRuleset(
        f"mitodl-repo-pre-cutover-freeze-{name}",
        name=PRE_CUTOVER_FREEZE_RULESET_NAME,
        repository=name,
        target="branch",
        enforcement="active",
        bypass_actors=_FREEZE_BYPASS,
        conditions=_DEFAULT_BRANCH_ONLY,
        rules=github.RepositoryRulesetRulesArgs(update=True),
        opts=ResourceOptions(depends_on=[repository]),
    )


#: The name GitHub shows for the per-path required-reviewers ruleset this module
#: creates. Shared with `bin/github-org-inventory` for the same reason as
#: `REQUIRED_CHECKS_RULESET_NAME`.
PATH_REVIEWERS_RULESET_NAME = "path-reviewers"

#: Only org owners may merge past a path-reviewers rule (decision: cpatti,
#: 2026-12-14). NOT `_BYPASS`: that lets every odl-engineering member bypass at
#: `pull_request`, and the team being asked for two approvals is odl-engineering,
#: so any member could merge on one review and the rule would only be advisory.
_PATH_REVIEWERS_BYPASS = [
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["odl-engineering-owners"],
        bypass_mode="always",
    ),
]


def build_path_reviewers(repo: dict[str, Any], repository: github.Repository) -> None:
    """Require approvals from named teams on PRs that change named paths.

    Opt-in per repo, by declaring `path_reviewers` in its YAML: a list of
    `{team, minimum_approvals, file_patterns}`. ol-infrastructure is the first, and
    requires two odl-engineering approvals on anything under the Keycloak
    application and substructure projects, where one review was judged too thin for
    changes to the identity provider the apps log in through.

    THE PATTERN SYNTAX IS DOCUMENTED TWO WAYS. GitHub's ruleset docs say `.gitignore`
    format, where `src/foo/**` matches everything under `src/foo/`; the provider's
    schema says fnmatch, where with `FNM_PATHNAME` a trailing `**` may stop at the
    first `/`. So each directory is declared as both `<dir>/**` and `<dir>/**/*`,
    which between them match every nested file under either reading. A pattern that
    matches nothing fails silently: GitHub never asks for the team.

    The team needs write access or higher to the repo for its approvals to count;
    `load_fleet()` checks that against the repo's team grants.

    `required_approving_review_count` IS 0 ON PURPOSE. The org's
    `baseline-default-branch` ruleset already requires one approval on every PR;
    this ruleset only adds the per-team count for the matching paths, and GitHub
    enforces every matching ruleset together. The author cannot approve their own
    PR, so two approvals means two people other than the author.

    Every entry is required: GitHub wants approvals from EACH listed team, not from
    any one of them. Adding a second team makes the rule stricter, so to let more
    people count toward the same approvals, add them to the existing team.

    Like the other rulesets here, a ruleset is only built when the key is present,
    so the fleet stays untouched until a repo opts in.
    """
    entries = repo.get(archetypes.PATH_REVIEWERS_KEY)
    if not entries:
        return

    name = repo["name"]
    github.RepositoryRuleset(
        f"mitodl-repo-path-reviewers-{name}",
        name=PATH_REVIEWERS_RULESET_NAME,
        repository=name,
        target="branch",
        enforcement="active",
        bypass_actors=_PATH_REVIEWERS_BYPASS,
        conditions=_DEFAULT_BRANCH_ONLY,
        rules=github.RepositoryRulesetRulesArgs(
            pull_request=github.RepositoryRulesetRulesPullRequestArgs(
                required_approving_review_count=0,
                dismiss_stale_reviews_on_push=False,
                require_code_owner_review=False,
                require_last_push_approval=False,
                required_review_thread_resolution=False,
                required_reviewers=[
                    github.RepositoryRulesetRulesPullRequestRequiredReviewerArgs(
                        file_patterns=list(entry["file_patterns"]),
                        minimum_approvals=entry["minimum_approvals"],
                        reviewer=github.RepositoryRulesetRulesPullRequestRequiredReviewerReviewerArgs(
                            id=archetypes.TEAM_IDS[entry["team"]],
                            type="Team",
                        ),
                    )
                    for entry in entries
                ],
            ),
        ),
        opts=ResourceOptions(protect=True, depends_on=[repository]),
    )


#: The name GitHub shows for the Production-tag ruleset this module creates.
PRODUCTION_TAGS_RULESET_NAME = "production-tags"

#: Who may create, move or delete a Production tag. ol-release-bot writes them, from
#: a release's Production job (k8s_apps/scripts/promote_tag.py).
#: odl-engineering-owners keeps `always`, as in `_BYPASS`, so an owner can still
#: create one by hand when that job's tag step fails. Not the `pull_request`
#: teams: a tag is never pushed through a pull request.
_PRODUCTION_TAGS_BYPASS = [
    github.RepositoryRulesetBypassActorArgs(
        actor_type="Team",
        actor_id=archetypes.TEAM_IDS["odl-engineering-owners"],
        bypass_mode="always",
    ),
    _RELEASE_BOT_BYPASS,
]


def build_production_tags(repo: dict[str, Any], repository: github.Repository) -> None:
    """Let only ol-release-bot (and odl-engineering-owners) write Production tags.

    A `production/<version>` tag records that a release reached Production, and
    consumers act on it: a tag-only app's consumers track the newest one, and the
    mitxonline and ol-analytics-api API-client pipelines are moving to publish a
    stable npm client for every such tag
    (https://github.com/mitodl/ol-infrastructure/pull/7036). Without this, anyone
    with push access could push `production/2099.12.31.1`: a client would be
    published under that version, and promote_tag.py would treat every real
    release after it as older than the newest Production tag.

    Built for every repo in `bridge.settings.apps.APPS`, not only those already
    on the release-resource workflow, for the reason `_required_checks_bypass()`
    gives: a pipeline flip then needs no ruleset edit alongside it. On a repo with
    no Production tags yet, the ruleset blocks nothing anyone does. Not on an
    archived repo, where GitHub refuses ruleset writes.
    """
    name = repo["name"]
    if f"mitodl/{name}" not in _RELEASE_WORKFLOW_REPOS or repo.get("archived"):
        return

    github.RepositoryRuleset(
        f"mitodl-repo-production-tags-{name}",
        name=PRODUCTION_TAGS_RULESET_NAME,
        repository=name,
        target="tag",
        enforcement="active",
        bypass_actors=_PRODUCTION_TAGS_BYPASS,
        conditions=github.RepositoryRulesetConditionsArgs(
            ref_name=github.RepositoryRulesetConditionsRefNameArgs(
                # The bare tag too: git cannot hold both refs/tags/production and
                # refs/tags/production/<version>, so an unprotected `production`
                # tag would block every Production tag. `**/` matches zero or
                # more directories (File.fnmatch with FNM_PATHNAME), so the second
                # entry covers production/<version> and anything nested under it.
                includes=[
                    f"refs/tags/{PRODUCTION_TAG_PREFIX.rstrip('/')}",
                    f"refs/tags/{PRODUCTION_TAG_PREFIX}**/*",
                ],
                excludes=[],
            ),
        ),
        rules=github.RepositoryRulesetRulesArgs(
            creation=True,
            update=True,
            deletion=True,
        ),
        opts=ResourceOptions(protect=True, depends_on=[repository]),
    )


def build(repo: dict[str, Any], repository: github.Repository) -> None:
    """Emit the required-status-checks ruleset for one repo, if it declares any.

    Absent `required_status_checks` means no resource at all rather than an empty
    ruleset. An empty `required_checks` list is a ruleset that requires nothing, which
    reads in the GitHub UI as protection that exists and enforces nothing -- the same
    confusion SEC-03 is about.

    `repository` IS REQUIRED EVEN THOUGH THE RULESET TAKES A NAME STRING. `repository=`
    is a plain `str`, not an `Output`, so Pulumi infers no dependency from it and is
    free to create the ruleset before the repo exists. Every one of the three repos in
    the first wave is already in state, so the ordering is invisible today and would
    first fail on whichever new repo declared checks next. Same reasoning, and the same
    fix, as `BranchDefault` and `TeamRepository` in repository.py.
    """
    contexts = repo.get("required_status_checks")
    if not contexts:
        return

    name = repo["name"]
    github.RepositoryRuleset(
        f"mitodl-repo-required-status-checks-{name}",
        name=REQUIRED_CHECKS_RULESET_NAME,
        repository=name,
        target="branch",
        enforcement="active",
        bypass_actors=_required_checks_bypass(name),
        conditions=_DEFAULT_BRANCH_ONLY,
        rules=github.RepositoryRulesetRulesArgs(
            required_status_checks=github.RepositoryRulesetRulesRequiredStatusChecksArgs(
                required_checks=[_check(context) for context in sorted(contexts)],
                # "Require branches to be up to date before merging". OFF unless the
                # repo opts in: on a repo merging several PRs an hour it serialises
                # every merge behind a re-run of the full suite, and the org's busiest
                # repos are exactly the ones this rule targets first. It buys protection
                # against semantic conflicts between concurrently-merged PRs, which is a
                # real but much rarer failure than the throughput it costs.
                #
                # `ol-analytics-api` opts in because its hand-made "main protection"
                # ruleset enforced it before being retired. Retiring that ruleset did
                # bring the repo in line with the fleet's bypass policy (decision
                # 2026-10-26), but the up-to-date requirement is kept here.
                strict_required_status_checks_policy=bool(
                    repo.get(archetypes.STRICT_REQUIRED_CHECKS_KEY)
                ),
            ),
        ),
        opts=ResourceOptions(protect=True, depends_on=[repository]),
    )
