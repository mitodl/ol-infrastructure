"""The `tier` vocabulary, shared by both GitHub Pulumi projects.

`tier` is the only value that crosses between `organization` and `repositories`.
The organization project defines the custom property and the rulesets that target
it by name; the repositories project sets each repo's value. There is no
StackReference between them -- the coupling is this shared vocabulary, which is
exactly why it lives in one module.

Importing this in both places is what makes a typo fail at plan time. A misspelled
tier written as a bare string would otherwise be accepted by GitHub, match no
ruleset, and leave the repo silently unprotected -- indistinguishable from a repo
nobody labelled.
"""

from typing import Final

from bridge.settings.security_fix_owners import SECURITY_PILOT_REPOS

#: Repos that get the full baseline plus the tier-1 hardening ruleset.
TIER_ONE: Final = "tier-1"

#: The landing pad. No archetype assigns this -- it is the custom property's DEFAULT,
#: so a repo carries it from creation until someone classifies it.
#: `baseline-default-branch` targets it precisely so a new repo is protected at
#: creation rather than whenever a PR gets around to it (plan section 3.5). A
#: non-trivial number of repos sitting here means classification has fallen behind
#: repo creation.
TIER_STANDARD: Final = "standard"

#: Deliberately untargeted: upstream forks and archived repos. Distinct from
#: "unlabelled" -- this is a claim that no org ruleset should apply, which a reviewer
#: can disagree with. Without it, CON-09 could not tell an intentional exemption from
#: an oversight.
TIER_UNMANAGED: Final = "unmanaged"

#: Order matters only for readability; GitHub stores allowed_values as a set.
TIER_VALUES: Final = (TIER_ONE, TIER_STANDARD, TIER_UNMANAGED)

#: The custom property name, referenced by rulesets and by per-repo values alike.
TIER_PROPERTY_NAME: Final = "tier"

#: Repos in the Secure SDLC pilot (https://github.com/mitodl/hq/issues/14407), by bare
#: name. They must stay `tier-1` and unarchived however long they go without a push:
#: the pilot depends on the tier-1 rulesets, and a quiet repo is not a retired one
#: (hacksnack, a small library, is the case that prompted this).
#: `repositories/archetypes.load_fleet` and `apply_batch` enforce this, and the
#: audit never proposes archiving them. The list itself belongs to the
#: release bot's security fix owners job, so read it from there rather than copy it.
SECURITY_PILOT_REPO_NAMES: Final = frozenset(
    full_name.removeprefix("mitodl/") for full_name in SECURITY_PILOT_REPOS
)
