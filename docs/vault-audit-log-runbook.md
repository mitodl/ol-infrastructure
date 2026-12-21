# Vault audit log runbook

How to answer "who logged in to Vault, from where, and what did that token
read" from the audit log.

## Where the audit log goes

Each Vault cluster (`operations-ci`, `operations-qa`, `operations-production`)
has one audit device, `file/`, writing JSON to stdout
(`src/ol_infrastructure/substructure/vault/setup/__main__.py`). journald
captures it, and Vector on each node
(`src/bilder/images/vault/templates/vector/vault_logs.yaml`) ships it with
`application="vault"` and `environment="operations-<env>"`:

| | Grafana Cloud (`grafanacloud-logs`) | Telemetry archive (`archive-loki`) |
|---|---|---|
| CI | `mitolci` stack | none |
| QA | `mitolqa` stack | 30 days |
| Production | `mitolproduction` stack | 395 days |

Production audit events are in the archive from 2026-11-24 onward. The
archive leg is best effort (see `docs/telemetry-archive-runbook.md`): a stalled
archive drops events instead of blocking Vault, so a gap in the archive is not
proof that nothing happened. Check Grafana Cloud for the same window.

Vault HMACs secret values, tokens and token accessors in the audit log with a
key held by the audit device (`hmac-sha256:...`). Plaintext fields include
`request.path`, `request.operation`, `auth.display_name`, `auth.policies`,
`auth.metadata` (Kubernetes role, service account and namespace; OIDC
username), `request.headers.user-agent` and `request.headers.x-forwarded-for`.

## Which field holds the caller's address

Vault listens behind Traefik on the same node, so `request.remote_address` is
`::1` for every request that comes through the ALB
(`vault-<env>.odl.mit.edu`). Requests to a node's `:8200` directly (Consul
DNS, `active.vault.service.consul`) record the real peer in
`request.remote_address`.

For requests through the ALB, the caller is in
`request.headers.x-forwarded-for`, which the `X-Forwarded-For` audit request
header records unhashed. Events from before that header was configured and
the Vault AMI carrying Traefik's `forwardedHeaders.trustedIPs` rolled out have
no client address at all. The ALB appends the caller's address and Traefik appends the ALB's,
so the value reads `<anything the client sent>, <caller>, <ALB private IP>`.
The trustworthy entry is the last one that isn't a private address. Entries to
its left were sent by the client and can be forged. Traefik trusts every
private address, so a host inside our networks that connects to a node's
Traefik directly (not through the ALB) can forge the whole header.

## Logins by role, optionally from one address

Login events are `type="response"` on `auth/<mount>/login`. Swap the role, the
environment and the time range. Drop the `xff` filter to see every address.

```logql
{application="vault", environment="operations-production"} |= "/login"
  | json type="type", path="request.path", role="auth.metadata.role",
         ns="auth.metadata.service_account_namespace",
         sa="auth.metadata.service_account_name",
         accessor="auth.accessor", ra="request.remote_address",
         xff="request.headers[\"x-forwarded-for\"][0]"
  | type="response" | path=~"auth/.+/login.*"
  | role="dagster"
  | xff=~".*2\\.24\\.210\\.82.*"
  | line_format "{{.path}} role={{.role}} sa={{.ns}}/{{.sa}} ra={{.ra}} xff={{.xff}} accessor={{.accessor}}"
```

The Kubernetes auth mounts are `auth/k8s-<cluster>/login`; OIDC logins are
`auth/oidc/oidc/callback` with the username in `auth.display_name`. A failed
login's response line carries an `error` field and no `auth.accessor`.

## Paths read by a token accessor

The `accessor` in the query above is already HMAC'd, so it can be pasted
straight into this query. To start from a raw accessor (from
`vault token lookup`, `vault list auth/token/accessors` or a lease), hash it
with the audit device's key first:

```shell
vault write -field=hash sys/audit-hash/file input=<accessor>
```

```logql
{application="vault", environment="operations-production"} |= "hmac-sha256:<hash>"
  | json type="type", path="request.path", op="request.operation",
         accessor="auth.accessor", ra="request.remote_address",
         xff="request.headers[\"x-forwarded-for\"][0]"
  | type="request" | accessor="hmac-sha256:<hash>"
  | line_format "{{.op}} {{.path}} ra={{.ra}} xff={{.xff}}"
```

Child tokens a token created have their own accessors. Find them in the
parent's `auth/token/create` responses (`response.auth.accessor`) and repeat.

## Cost

Production writes about 25,000 audit lines an hour. Keep queries to the
window you need and always name `environment`; a 24-hour Production query
scans about 6 GB in the archive.
