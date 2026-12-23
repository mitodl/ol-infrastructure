"""Who and what the release bot's security fix owners job covers (hq#14414).

Consumed by the release bot's Pulumi stack, which passes these lists to the job
in security_fix_owners.py as env vars.
"""

from bridge.settings.github.team_members import DEVOPS

#: Repos covered by the Secure SDLC pilot (https://github.com/mitodl/hq/issues/14407):
#: the pilot apps plus the libraries they install. The job's GitHub App must be
#: installed on each, or the repo shows as unreadable in its logs.
SECURITY_PILOT_REPOS: tuple[str, ...] = (
    "mitodl/mitxonline",
    "mitodl/mit-learn",
    "mitodl/learn-frontend",
    "mitodl/learn-ai",
    "mitodl/ol-infrastructure",
    "mitodl/ol-django",
    "mitodl/ol-llm",
    "mitodl/open-learning-ai-tutor",
    "mitodl/ol-parliament",
    "mitodl/smoot-design",
    "mitodl/course-search-utils",
    "mitodl/hacksnack",
    "mitodl/mit-learn-api-clients",
    "mitodl/mitxonline-api-clients",
    "mitodl/ol-analytics-api-clients",
)

#: GitHub logins never picked as a security fix owner: people who commit to the
#: pilot repos but aren't developers. Platform Engineering (DEVOPS) follows up
#: from #devops-warnings instead. Add others here as needed.
NON_DEVELOPER_GITHUB_LOGINS: tuple[str, ...] = (
    *DEVOPS,
    "cachob",
    "Ferdi",
    "ichuang",
    "mbilalmughal",
    "pdpinch",
    "salihabekiroglu",
    "skurchak",
    "steven-hatch",
)

#: Repos whose fixes always go to a fixed set of people instead of the repo's
#: recent committers, taken in turn. Platform Engineering runs these repos, so
#: their fixes go to DEVOPS even though DEVOPS is never picked elsewhere.
REPO_OWNERS: dict[str, tuple[str, ...]] = {
    "mitodl/ol-infrastructure": tuple(DEVOPS),
    "mitodl/ol-parliament": tuple(DEVOPS),
}

#: Teams whose members fill in when a pilot repo has fewer than two developers
#: with recent commits (`org/team-slug`). Picked at random, minus
#: NON_DEVELOPER_GITHUB_LOGINS.
FALLBACK_OWNER_TEAMS: tuple[str, ...] = (
    "mitodl/odl-engineering",
    "mitodl/arbisoft-contractors",
)
