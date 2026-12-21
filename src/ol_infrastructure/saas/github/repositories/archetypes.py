"""Load the fleet data and resolve each repo against its archetype.

This is the Pulumi-side reader for the same files `bin/github-org-inventory` writes.
Both use the identical resolution rules, which is what makes the empty-diff gate
reachable -- if they disagreed, the code would declare something the crawl never
recorded.
"""

import re
from pathlib import Path
from typing import Any

import yaml

from ol_infrastructure.saas.github.tiers import SECURITY_PILOT_REPO_NAMES, TIER_ONE

DATA_DIR = Path(__file__).parent / "data"
REPOS_DIR = DATA_DIR / "repos"

#: Team slug -> numeric id, written by `bin/github-org-inventory crawl`. Required
#: because `TeamRepository` state records the numeric id. See repository.py.
TEAM_IDS: dict[str, int] = yaml.safe_load((DATA_DIR / "teams.yaml").read_text())


def _resolve(archetypes: dict[str, Any], name: str) -> dict[str, Any]:
    """Flatten an archetype's `extends` chain.

    A key set to `null` in a child means EXPLICITLY NOT ENFORCED and is dropped
    rather than inherited -- `fork` uses this to opt out of `default_branch`.
    See plan section 3.4.
    """
    spec = dict(archetypes[name])
    parent = spec.pop("extends", None)
    if not parent:
        return {k: v for k, v in spec.items() if v is not None}
    merged = _resolve(archetypes, parent)
    merged.update(spec)
    return {k: v for k, v in merged.items() if v is not None}


#: What `github.TeamRepository(permission=...)` accepts. NOT the same vocabulary the
#: collaborator API uses -- GitHub says `pull`/`push` for teams and `read`/`write` for
#: collaborators, for the same two rungs. Writing `read` in a `teams:` block is
#: therefore wrong even though it reads as valid English, and the provider rejects it
#: at apply time, several hundred resources into a run.
TEAM_PERMISSIONS = frozenset({"pull", "triage", "push", "maintain", "admin"})
#: What `GET /repos/{owner}/{repo}/collaborators` reports as `role_name`, and so what
#: `_direct_collaborators` holds. The audit ranks these against team grants.
COLLABORATOR_ROLES = frozenset({"read", "triage", "write", "maintain", "admin"})


def _check_permission_values(fleet: list[dict[str, Any]]) -> None:
    """Fail if any grant carries a permission outside its field's vocabulary.

    Two consumers index these values unguarded, and both should. `repository.py`
    passes `permission` straight to `TeamRepository`, and `audit.classify_direct_grants`
    indexes `PERMISSION_RANK[...]` for both fields.

    THE `.get()` FIX WOULD BE WORSE THAN THE CRASH, and specifically worse here. A role
    that silently ranks as `None` or 0 makes the audit classify a direct grant as
    `redundant` -- the bucket whose whole meaning is "safe to delete, the person keeps
    team access". Acting on that revokes someone's access on the strength of a typo.
    Misclassifying access is the one outcome worse than failing to classify it.

    So this keeps the loud failure and adds what a bare KeyError lacks: which repo,
    which field, which value, and every offender in one run rather than the first one
    encountered several hundred repos into a preview. Same reasoning as
    `_check_team_references` above.
    """
    bad = sorted(
        {
            f"{repo['name']}: teams.{slug} = {perm!r}"
            for repo in fleet
            for slug, perm in (repo.get("teams") or {}).items()
            if perm not in TEAM_PERMISSIONS
        }
        | {
            f"{repo['name']}: _direct_collaborators.{login} = {role!r}"
            for repo in fleet
            for login, role in (repo.get("_direct_collaborators") or {}).items()
            if role not in COLLABORATOR_ROLES
        }
    )
    if bad:
        message = (
            "fleet data carries permission values outside the allowed vocabulary:\n  "
            + "\n  ".join(bad)
            + f"\nTeam grants must be one of {sorted(TEAM_PERMISSIONS)}; "
            f"direct collaborator roles one of {sorted(COLLABORATOR_ROLES)}. "
            "Note `pull`/`push` for teams vs `read`/`write` for collaborators -- "
            "GitHub uses different words for the same two rungs."
        )
        raise ValueError(message)


#: Every PUBLIC repo grants these, per policy 2026-08-10. Enforced rather than
#: documented, because the failure is silent and expensive: `teams` REPLACES an
#: archetype's grants wholesale, so a repo file that declares its own block and omits
#: these revokes the whole engineering organisation with no error anywhere.
REQUIRED_PUBLIC_TEAMS = frozenset({"odl-engineering", "odl-engineering-owners"})


def _check_public_repo_teams(fleet: list[dict[str, Any]]) -> None:
    """Fail if an active public repo does not grant the two required teams.

    Scoped to ACTIVE PUBLIC repos, matching the policy exactly:

      archived  repository.py emits no TeamRepository for them, so there is nothing
                to enforce and a failure here would be unfixable.
      private   deliberately exempt. `access-forge` and `gwarek` are devops-only
                because that is the intent, not an oversight.

    VISIBILITY IS REQUIRED, NOT ASSUMED. A repo with no visibility signal cannot be
    checked, and silently skipping it is the failure mode this project keeps hitting --
    unmeasured and compliant look identical. `_visibility` is written on every repo by
    the crawl and `visibility` comes from the archetype, so an active repo missing both
    is hand-authored data that has to say which it is.
    """
    unknown: list[str] = []
    missing: list[str] = []
    for repo in fleet:
        if repo.get("archived"):
            continue
        visibility = repo.get("_visibility") or repo.get("visibility")
        if not visibility:
            unknown.append(repo["name"])
            continue
        if visibility != "public":
            continue
        absent = REQUIRED_PUBLIC_TEAMS - set(repo.get("teams") or {})
        if absent:
            missing.append(f"{repo['name']}: missing {sorted(absent)}")
    if unknown:
        message = (
            "active repos with no visibility recorded, so the public-team policy "
            "cannot be checked:\n  "
            + "\n  ".join(sorted(unknown))
            + "\nAdd `_visibility` (or `visibility`), or re-run "
            "`bin/github-org-inventory crawl --refresh`."
        )
        raise ValueError(message)
    if missing:
        message = (
            "public repos must grant "
            f"{sorted(REQUIRED_PUBLIC_TEAMS)} (policy 2026-08-10):\n  "
            + "\n  ".join(sorted(missing))
            + "\n`teams` REPLACES the archetype's grants rather than merging into "
            "them, so a repo declaring its own block must restate both."
        )
        raise ValueError(message)


def _check_dependabot_requires_alerts(fleet: list[dict[str, Any]]) -> None:
    """Fail if a repo asks for Dependabot security updates with alerts off.

    GitHub refuses that combination outright -- `/automated-security-fixes` answers 422
    unless vulnerability alerts are enabled -- so it is unsatisfiable data, not a
    preference Pulumi could honour.

    This exists because `repository.py` now SKIPS `RepositoryDependabotSecurityUpdates`
    entirely on an alerts-off repo (see the comment there for why declaring the OFF
    state broke the 2026-08-17 deploy). That skip is correct for every combination the
    fleet actually holds, but it would swallow this one: a repo asking for updates it
    cannot have would simply get no resource and no complaint. Failing here keeps the
    skip from turning an impossible request into a silent one.
    """
    conflicting = sorted(
        repo["name"]
        for repo in fleet
        if not repo.get("archived")
        and repo.get("dependabot_security_updates")
        and not repo.get("vulnerability_alerts")
    )
    if conflicting:
        message = (
            "repos request dependabot_security_updates with vulnerability_alerts "
            "disabled, which GitHub rejects (422):\n  "
            + "\n  ".join(conflicting)
            + "\nEnable vulnerability_alerts on these repos, or drop the "
            "dependabot_security_updates request."
        )
        raise ValueError(message)


#: A check name ending in `(...)` is one cell of a job matrix -- see rulesets.py.
_MATRIX_SHARD = re.compile(r"\(.+\)$")

#: Per-repo opt-in for requiring matrix shard names.
#: See `_check_required_status_checks`.
MATRIX_OPT_IN = "_allow_matrix_shard_checks"


def _check_required_status_checks(fleet: list[dict[str, Any]]) -> None:
    """Fail on required-check data that would block every PR on a repo.

    Unlike the other checks here, this one is not guarding against a crash further down.
    `rulesets.py` will happily build a ruleset from any list of strings, and GitHub will
    accept it. The failure is silent and total: a context nothing produces leaves every
    PR permanently pending, and because `enforcement: evaluate` does not exist on this
    plan there is no state between "not enforced" and "enforced on the org's busiest
    repos". Data that is wrong in an obvious way should not reach that point.

    Three things are refused:

    archived repos  GitHub rejects ruleset writes on them, so it is unsatisfiable data.
    empty strings   an empty context blocks the branch and names nothing in the UI.
    matrix shards   `python-tests (1)` is a valid context and requiring it works
                    today.
                    What it does not survive is somebody editing that matrix in a
                    DIFFERENT repository: drop to three shards and `python-tests (4)` is
                    still required, never produced again, and every PR on that repo
                    blocks forever with the cause two repos away. Requiring one is
                    allowed, but only from a repo file that sets
                    `_allow_matrix_shard_checks: true`, so it is a decision somebody
                    made rather than a name copied out of a
                    `bin/github-required-checks sample` run.
    """
    problems: list[str] = []
    for repo in fleet:
        contexts = repo.get("required_status_checks")
        if not contexts:
            continue
        name = repo["name"]
        if repo.get("archived"):
            problems.append(f"{name}: archived repos cannot carry rulesets")
            continue
        if not isinstance(contexts, list) or any(
            not isinstance(c, str) or not c.strip() for c in contexts
        ):
            problems.append(
                f"{name}: required_status_checks must be a list of non-empty strings"
            )
            continue
        if not repo.get(MATRIX_OPT_IN):
            shards = sorted(c for c in contexts if _MATRIX_SHARD.search(c))
            if shards:
                problems.append(
                    f"{name}: {shards} look like job-matrix shard names; set "
                    f"`{MATRIX_OPT_IN}: true` to require them anyway"
                )
    if problems:
        message = (
            "required_status_checks data would block merges:\n  "
            + "\n  ".join(problems)
            + "\nVerify every context against real check runs first: "
            "`uv run bin/github-required-checks sample <repo>`, and that no open PR is "
            "left unable to produce it: `uv run bin/github-required-checks blocked`. "
            "Only a name that tool marks SAFE may be required -- there is no dry-run "
            "enforcement mode on this plan."
        )
        raise ValueError(message)


#: Per-repo opt-in for "require branches to be up to date before merging" on the
#: required-status-checks ruleset. See `build()` in rulesets.py.
STRICT_REQUIRED_CHECKS_KEY = "required_status_checks_strict"

#: The key a repo declares Copilot code review under, and the only parameters it may
#: carry. See `build_copilot_review()` in rulesets.py.
COPILOT_REVIEW_KEY = "copilot_code_review"
COPILOT_REVIEW_PARAMETERS = frozenset({"review_draft_pull_requests", "review_on_push"})

#: Temporary per-repo lock on the default branch, for a repo created ahead of a
#: cutover (a mirror nobody should merge into yet). See `build_pre_cutover_freeze()`
#: in rulesets.py.
PRE_CUTOVER_FREEZE_KEY = "pre_cutover_freeze"

#: The key a repo declares per-path required reviewers under, and the fields each
#: entry carries. See `build_path_reviewers()` in rulesets.py.
PATH_REVIEWERS_KEY = "path_reviewers"
PATH_REVIEWER_FIELDS = frozenset({"team", "minimum_approvals", "file_patterns"})
#: GitHub's limits on the required-reviewers rule: at most 15 teams, and 0-10
#: approvals per team.
MAX_PATH_REVIEWER_TEAMS = 15
MAX_PATH_REVIEWER_APPROVALS = 10
#: Team permissions whose members' approvals GitHub counts toward a required
#: reviewer: write access or higher.
PATH_REVIEWER_PERMISSIONS = frozenset({"push", "maintain", "admin"})


def _strict_problems(repo: dict[str, Any]) -> list[str]:
    if STRICT_REQUIRED_CHECKS_KEY not in repo:
        return []
    name = repo["name"]
    strict = repo[STRICT_REQUIRED_CHECKS_KEY]
    if not isinstance(strict, bool):
        return [f"{name}: {STRICT_REQUIRED_CHECKS_KEY} must be a bool"]
    if strict and not repo.get("required_status_checks"):
        return [
            f"{name}: {STRICT_REQUIRED_CHECKS_KEY} needs required_status_checks "
            "to apply to"
        ]
    return []


def _copilot_review_problems(repo: dict[str, Any]) -> list[str]:
    if COPILOT_REVIEW_KEY not in repo:
        return []
    name = repo["name"]
    parameters = repo[COPILOT_REVIEW_KEY]
    if repo.get("archived"):
        return [f"{name}: archived repos cannot carry rulesets"]
    if not isinstance(parameters, dict) or not parameters:
        return [
            f"{name}: {COPILOT_REVIEW_KEY} must be a non-empty mapping of "
            f"{sorted(COPILOT_REVIEW_PARAMETERS)} to bools"
        ]
    problems: list[str] = []
    unknown = sorted(set(parameters) - COPILOT_REVIEW_PARAMETERS)
    if unknown:
        problems.append(f"{name}: {COPILOT_REVIEW_KEY} has unknown keys {unknown}")
    not_bool = sorted(k for k, v in parameters.items() if not isinstance(v, bool))
    if not_bool:
        problems.append(
            f"{name}: {COPILOT_REVIEW_KEY} values must be bools: {not_bool}"
        )
    return problems


def _freeze_problems(repo: dict[str, Any]) -> list[str]:
    if PRE_CUTOVER_FREEZE_KEY not in repo:
        return []
    name = repo["name"]
    if not isinstance(repo[PRE_CUTOVER_FREEZE_KEY], bool):
        return [f"{name}: {PRE_CUTOVER_FREEZE_KEY} must be a bool"]
    if repo[PRE_CUTOVER_FREEZE_KEY] and repo.get("archived"):
        return [f"{name}: archived repos cannot carry rulesets"]
    return []


def _path_reviewer_entry_problems(
    repo: dict[str, Any], index: int, entry: Any
) -> list[str]:
    name = repo["name"]
    where = f"{name}: {PATH_REVIEWERS_KEY}[{index}]"
    if not isinstance(entry, dict):
        return [f"{where} must be a mapping of {sorted(PATH_REVIEWER_FIELDS)}"]
    problems: list[str] = []
    unknown = sorted(set(entry) - PATH_REVIEWER_FIELDS)
    if unknown:
        problems.append(f"{where} has unknown keys {unknown}")
    missing = sorted(PATH_REVIEWER_FIELDS - set(entry))
    if missing:
        problems.append(f"{where} is missing {missing}")
    team = entry.get("team")
    if "team" in entry and team not in TEAM_IDS:
        problems.append(f"{where} names unknown team {team!r}")
    elif (
        "team" in entry
        and (repo.get("teams") or {}).get(team) not in PATH_REVIEWER_PERMISSIONS
    ):
        # Without write access the team's approvals never count, so every matching
        # PR stays blocked until an owner bypasses.
        problems.append(
            f"{where} team {team!r} needs push, maintain or admin on the repo for "
            "its approvals to count"
        )
    approvals = entry.get("minimum_approvals")
    # bool is a subclass of int, and `minimum_approvals: true` would mean 1.
    if "minimum_approvals" in entry and (
        isinstance(approvals, bool)
        or not isinstance(approvals, int)
        or not 1 <= approvals <= MAX_PATH_REVIEWER_APPROVALS
    ):
        problems.append(
            f"{where} minimum_approvals must be an int from 1 to "
            f"{MAX_PATH_REVIEWER_APPROVALS}"
        )
    patterns = entry.get("file_patterns")
    if "file_patterns" in entry and (
        not isinstance(patterns, list)
        or not patterns
        or not all(isinstance(p, str) and p.strip() for p in patterns)
    ):
        problems.append(f"{where} file_patterns must be a non-empty list of strings")
    return problems


def _path_reviewers_problems(repo: dict[str, Any]) -> list[str]:
    """Check one repo's `path_reviewers`, the data behind the path-reviewers ruleset.

    Zero approvals is refused even though GitHub accepts it: it adds the team for
    visibility and requires nothing, which reads as a review gate that is not one.
    """
    if PATH_REVIEWERS_KEY not in repo:
        return []
    name = repo["name"]
    entries = repo[PATH_REVIEWERS_KEY]
    if repo.get("archived"):
        return [f"{name}: archived repos cannot carry rulesets"]
    if not isinstance(entries, list) or not entries:
        return [f"{name}: {PATH_REVIEWERS_KEY} must be a non-empty list"]
    problems: list[str] = []
    for index, entry in enumerate(entries):
        problems.extend(_path_reviewer_entry_problems(repo, index, entry))
    teams: list[str] = [
        e["team"]
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("team"), str)
    ]
    duplicates = sorted({t for t in teams if teams.count(t) > 1})
    if duplicates:
        problems.append(
            f"{name}: {PATH_REVIEWERS_KEY} lists {duplicates} more than once; "
            "give each team one entry with all of its file_patterns"
        )
    if len(entries) > MAX_PATH_REVIEWER_TEAMS:
        problems.append(
            f"{name}: {PATH_REVIEWERS_KEY} names {len(entries)} teams; GitHub "
            f"allows at most {MAX_PATH_REVIEWER_TEAMS}"
        )
    return problems


def _check_ruleset_options(fleet: list[dict[str, Any]]) -> None:
    """Fail on `required_status_checks_strict`, `copilot_code_review`,
    `path_reviewers` or `pre_cutover_freeze` data that lies.

    The first two are read with `bool()` in rulesets.py, so a typo there does not
    crash. It gives the wrong answer quietly instead. `review_on_pusj: true` would be
    dropped and `review_on_push` would default to false, and
    `required_status_checks_strict: "false"` is a non-empty string that `bool()`
    turns into true. Checking here makes both fail loudly.

    The strict flag also needs `required_status_checks`, because it is a setting on
    that ruleset. Without the checks there is no ruleset to apply it to, and it would
    be silently ignored.

    `path_reviewers` is checked here too so that a misspelled team or a
    `minimum_approvals: "2"` fails before preview rather than as a provider error
    partway through the fleet.
    """
    problems: list[str] = []
    for repo in fleet:
        problems.extend(_strict_problems(repo))
        problems.extend(_copilot_review_problems(repo))
        problems.extend(_freeze_problems(repo))
        problems.extend(_path_reviewers_problems(repo))
    if problems:
        message = "fleet data carries invalid ruleset options:\n  " + "\n  ".join(
            problems
        )
        raise ValueError(message)


def _check_protected_release_branches(fleet: list[dict[str, Any]]) -> None:
    """Fail on `protected_release_branches` data GitHub would reject or that lies.

    Same shape of check as `_check_required_status_checks`: archived repos can't
    carry rulesets, and a non-string/empty entry would build a ruleset that
    matches nothing while still claiming (via `_ruleset_count`-style tooling) that
    the branch is protected.
    """
    problems: list[str] = []
    for repo in fleet:
        branches = repo.get("protected_release_branches")
        if not branches:
            continue
        name = repo["name"]
        if repo.get("archived"):
            problems.append(f"{name}: archived repos cannot carry rulesets")
            continue
        if not isinstance(branches, list) or any(
            not isinstance(b, str) or not b.strip() for b in branches
        ):
            problems.append(
                f"{name}: protected_release_branches must be a list of "
                "non-empty strings"
            )
    if problems:
        message = (
            "fleet data carries invalid protected_release_branches:\n  "
            + "\n  ".join(problems)
        )
        raise ValueError(message)


def _check_team_references(fleet: list[dict[str, Any]]) -> None:
    """Fail if any repo grants to a team slug absent from teams.yaml.

    repository.py looks up `TEAM_IDS[team_slug]` unguarded, and must: the numeric id
    is required for a non-destructive TeamRepository, so an unknown slug is data we
    cannot act on. The defensive-looking `.get()` would be a REGRESSION -- it yields
    `team_id="None"` and Pulumi then plans a grant against a nonexistent team.

    What a bare KeyError lacks is provenance. It names the slug but not the repo that
    referenced it, and surfaces mid-preview several hundred repos in. Checking here
    reports every offender in one run, before any resource is constructed.

    Grants come from the merged dict because archetypes carry `teams` too, so a bad
    slug in archetypes.yaml would fan out across every repo that extends it.
    """
    unknown = sorted(
        {
            f"{repo['name']}: {slug!r}"
            for repo in fleet
            for slug in (repo.get("teams") or {})
            if slug not in TEAM_IDS
        }
    )
    if unknown:
        message = (
            "fleet data grants to teams that are not in teams.yaml:\n  "
            + "\n  ".join(unknown)
            + "\nIf a team was renamed or created, re-run "
            "`bin/github-org-inventory crawl` to refresh teams.yaml."
        )
        raise ValueError(message)


def _check_security_pilot_tiers(fleet: list[dict[str, Any]]) -> None:
    """Fail if any Secure SDLC pilot repo is missing, archived, or below `tier-1`.

    Lowering a tier is a one-line archetype or YAML edit whose effect, which org
    rulesets stop applying, is invisible in preview: the property diff reads the same
    for any repo. A pilot repo with no recent pushes looks like a routine archive
    candidate, so this check stops that change before it reaches a preview. Archiving
    counts as lowering, because archived repos resolve to `unmanaged`.

    A pilot repo absent from the fleet also fails. It is either a typo in
    SECURITY_PILOT_REPOS or a repo the crawl has not picked up yet, and either way it
    carries GitHub's `standard` default rather than `tier-1`.
    """
    by_name = {repo["name"]: repo for repo in fleet}
    problems: list[str] = []
    for name in sorted(SECURITY_PILOT_REPO_NAMES):
        repo = by_name.get(name)
        if repo is None:
            problems.append(
                f"{name}: no data/repos/{name}.yaml; run "
                "`bin/github-org-inventory crawl`, or fix the name"
            )
        elif repo.get("archived"):
            problems.append(f"{name}: archived (archetype {repo.get('archetype')!r})")
        elif repo.get("tier") != TIER_ONE:
            problems.append(
                f"{name}: tier {repo.get('tier')!r} "
                f"(archetype {repo.get('archetype')!r}), expected {TIER_ONE!r}"
            )
    if problems:
        message = (
            "Secure SDLC pilot repos must stay tier-1 and unarchived, however long "
            "they go without a push (SECURITY_PILOT_REPOS in "
            "bridge/settings/security_fix_owners.py):\n  " + "\n  ".join(problems)
        )
        raise ValueError(message)


def apply_batch(fleet: list[dict[str, Any]], batch: str) -> list[dict[str, Any]]:
    """Narrow the fleet to the comma-separated repo names in the `batch` config.

    Refuses a batch that leaves out a Secure SDLC pilot repo. A repo missing from the
    program is deleted from the stack, and `mitodl-repo-tier-<repo>` has no
    `retain_on_delete`, so the delete clears its value and GitHub falls back to the
    `standard` default. That is the same downgrade `_check_security_pilot_tiers`
    blocks, reached by a different route.
    """
    wanted = {name.strip() for name in batch.split(",") if name.strip()}
    unknown = sorted(wanted - {repo["name"] for repo in fleet})
    if unknown:
        message = f"batch names not present in the fleet: {unknown}"
        raise ValueError(message)
    omitted_pilot = sorted(SECURITY_PILOT_REPO_NAMES - wanted)
    if omitted_pilot:
        message = (
            "batch leaves out Secure SDLC pilot repos, which would delete their "
            f"tier and drop them to the `standard` default: {omitted_pilot}"
        )
        raise ValueError(message)
    return [repo for repo in fleet if repo["name"] in wanted]


def load_fleet() -> list[dict[str, Any]]:
    """Return one merged dict per repo: archetype defaults under its own values.

    MUST use pathlib rather than glob.glob or a shell glob. The org's `.github`
    repo lands at `repos/.github.yaml`, a dotfile, which `glob.glob("*.yaml")`
    silently skips -- 314 instead of 315. A repo missing from the fleet looks
    exactly like one nobody has gotten to yet. See data/README.md.
    """
    raw = yaml.safe_load((DATA_DIR / "archetypes.yaml").read_text())
    archetypes = raw["archetypes"]
    effective = {name: _resolve(archetypes, name) for name in archetypes}

    fleet: list[dict[str, Any]] = []
    for path in sorted(REPOS_DIR.glob("*.yaml")):
        declared = yaml.safe_load(path.read_text())
        archetype = declared["archetype"]
        if archetype not in effective:
            message = f"{path.name} names archetype {archetype!r}, which is not defined"
            raise ValueError(message)
        merged = {**effective[archetype], **declared}
        fleet.append(merged)

    # First, so archiving a pilot repo reports why it is refused rather than a
    # side effect such as its required checks no longer being allowed.
    _check_security_pilot_tiers(fleet)
    _check_team_references(fleet)
    _check_permission_values(fleet)
    _check_public_repo_teams(fleet)
    _check_dependabot_requires_alerts(fleet)
    _check_required_status_checks(fleet)
    _check_protected_release_branches(fleet)
    _check_ruleset_options(fleet)

    # The dotfile trap is silent by construction, so assert rather than trust.
    assignments = yaml.safe_load((DATA_DIR / "archetypes-proposed.yaml").read_text())
    expected = sum(len(names) for names in assignments.values())
    if len(fleet) != expected:
        found = {repo["name"] for repo in fleet}
        wanted = {n for names in assignments.values() for n in names}
        message = (
            f"loaded {len(fleet)} repo files but the assignment file lists "
            f"{expected}. Missing: {sorted(wanted - found)}. A dotfile-unsafe "
            f"glob is the usual cause -- see data/README.md."
        )
        raise ValueError(message)
    return fleet
