# Review instructions: Keycloak substructure (realms, clients, flows, IdPs)

This directory configures the Keycloak realms that MIT Open Learning's apps log in
through. A mistake here can lock learners out, leak identity claims, or open a
login redirect. Review it more strictly than the rest of the repo: report
lower-confidence findings in this directory instead of dropping them. A GitHub ruleset also requires two human
approvals from odl-engineering for these paths. Your review does not replace either
of those approvals.

## Testing (review this first)

The PR template's **How can this be tested?** section is part of the change. Label
a finding as a blocker, and the PR as needing changes, when any of these hold:

- The section is empty, says only "N/A" or "CI", or repeats the description.
- It doesn't name the stacks it previewed (CI, QA, Production) and say what
  `pulumi preview` planned for each, e.g. "QA: 2 to update, 0 to replace".
- The preview, or the code, replaces or deletes a realm, client, identity
  provider, authentication flow, flow binding, client scope or protocol mapper,
  and the PR doesn't say so and explain why. Replacing a client can give it a new
  secret, which breaks the app that uses it until that app gets the new one.
  Replacing a flow or binding can block every login in the realm.
- It says "tested in QA" or "verified" without evidence a reviewer can check: the
  preview output, a run link, or the exact login steps (app, IdP, test account
  type) and what they showed.
- It gives no rollback for a change to a flow, binding, IdP or client policy.
- The change is a refactor and the PR doesn't show `bin/pulumi-preview-diff`
  reporting IDENTICAL for the affected stacks.

Automated tests live in `tests/ol_infrastructure/substructure/keycloak/`. Flag:

- New or changed logic in a helper module (`*_helpers.py`, `client_policies.py`,
  `*_flow.py`, `learner_records.py`, `ol_memory.py`, and the like) with no test
  change.
- Tests that would pass without the change: tests that assert only that the
  function ran or that a resource exists, tests that mock out the code being
  changed, or tests whose expected values were copied from the new output without
  a stated reason.
- Tests that check one environment when the code branches on the stack name. Each
  branch needs a case, Production especially.

## Keycloak-specific checks

- Redirect URIs and web origins: no wildcards wider than the app needs, no
  `http://` outside local dev, no new `*` web origin.
- Clients: public versus confidential is deliberate; PKCE (S256) stays required
  where a client policy requires it; service accounts and direct access grants are
  only enabled with a stated reason.
- Protocol mappers and client scopes: a new claim must be needed by its consumer.
  Flag email, name or group claims added to tokens for clients that don't need them.
- Identity providers: changes to trust email, first-broker-login flow, sync mode
  or account linking can merge accounts that belong to different people. Ask how
  the change was tested against an existing linked account.
- Flows and bindings: a changed browser, first-broker-login or registration flow
  applies to everyone in the realm. Confirm the PR covers the existing-user path,
  not only new sign-ups.
- Environment drift: Production must differ from QA only where the code says so
  on purpose. Flag a value hardcoded for one stack that silently applies to another.
- Secrets: client secrets, IdP secrets and signing material come from Vault or
  SOPS and are wrapped as Pulumi secrets. Flag any literal or any value logged or
  exported in plaintext.
