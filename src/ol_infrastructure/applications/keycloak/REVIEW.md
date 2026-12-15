# Review instructions: Keycloak application (server deployment)

This directory deploys the Keycloak server that MIT Open Learning's apps log in
through. A bad rollout here takes login down for all of them at once. Review it more
strictly than the rest of the repo: report lower-confidence findings in this
directory instead of dropping them. A GitHub ruleset also requires two human approvals from
odl-engineering for these paths. Your review does not replace either of those
approvals.

## Testing (review this first)

The PR template's **How can this be tested?** section is part of the change. Label
a finding as a blocker, and the PR as needing changes, when any of these hold:

- The section is empty, says only "N/A" or "CI", or repeats the description.
- It doesn't name the stacks it previewed (CI, QA, Production) and say what
  `pulumi preview` planned for each, e.g. "QA: 3 to update, 0 to replace".
- The preview, or the code, replaces the `Keycloak` custom resource, its RDS
  database, its Vault policy or database role, or the gateway and route in front of
  it, and the PR doesn't say so and explain why.
- It says "tested in QA" or "verified" without evidence a reviewer can check: the
  preview output, a run link, or what was checked after the rollout (pods ready,
  a login through a named app, the admin console).
- It gives no rollback for a Keycloak version, image, operator or database change,
  including whether the database schema migrates forward and can't be rolled back.
- The change is a refactor and the PR doesn't show `bin/pulumi-preview-diff`
  reporting IDENTICAL for the affected stacks.

Automated tests: flag new or changed logic in this project with no test in
`tests/ol_infrastructure/`, and tests that would pass without the change (tests
that assert only that a resource exists, or that mock out the code being changed).
If the code branches on the stack name, each branch needs a case, Production
especially.

## Keycloak-specific checks

- Keycloak version or operator changes: the PR needs the upstream release notes
  checked for database migrations, removed features and changed defaults, and
  should say what was found.
- Availability: `instances`, the PodDisruptionBudget, resource requests and
  limits, and probes. Flag anything that lets a node drain or a rollout take every
  pod down at once.
- Clustering and cache options: a change can split sessions between pods and log
  users out, so ask how it was tested with more than one replica.
- Vault policy (`keycloak_server_policy.hcl`): least privilege. Flag new paths,
  wildcards or capabilities the code doesn't use.
- Hostname, gateway and proxy headers: a wrong `hostname` or `proxy` setting
  breaks issuer URLs and every app's token validation.
- Environment drift: Production must differ from QA only where the code says so
  on purpose.
- Secrets: database credentials and admin credentials come from Vault or SOPS and
  are wrapped as Pulumi secrets. Flag any literal or any value logged or exported
  in plaintext.
