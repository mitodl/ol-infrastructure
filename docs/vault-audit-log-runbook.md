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

Production audit events are in the archive from late November 2026 onward. The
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
no client address at all. The ALB appends the caller's address and Traefik
appends the ALB's, so the value reads
`<anything the client sent>, <caller>, <ALB private IP>`.

Which entry to trust depends on `request.remote_address`:

- `::1` or `127.0.0.1` (came through Traefik): the caller is the second entry
  from the right, the one the ALB appended. Everything to its left was sent by
  the client and can be forged.
- anything else (a direct call to `:8200`): the caller is
  `request.remote_address`. The `x-forwarded-for` on these events is whatever
  the client sent, so ignore it.

The queries below derive a `caller` label with that rule. Traefik trusts
`X-Forwarded-For` from any sender in 10.0.0.0/8 or 172.16.0.0/12. The node
security group admits 443 only from the Vault ALB's security group, so only the
ALB can reach Traefik and the second entry from the right is the caller it saw.
That holds for a node only once it no longer carries the VPC's `public-web`
group, which nodes launched before that change keep until they are replaced or
it is detached. While a node still has `public-web`, a host in those ranges
that connects to its Traefik directly could forge the header, so for events
from such a node treat the caller as a lead, not proof. Check a node's groups
with `aws ec2 describe-instances --instance-ids <id> --query
'Reservations[].Instances[].SecurityGroups'`.

## Logins by role, optionally from one address

Login events are `type="response"` on `auth/<mount>/login`. Swap the role, the
environment and the time range. Drop the `caller` filter to see every address.

```logql
{application="vault", environment="operations-production"} |= "/login"
  | json type="type", path="request.path", role="auth.metadata.role",
         ns="auth.metadata.service_account_namespace",
         sa="auth.metadata.service_account_name",
         accessor="auth.accessor", ra="request.remote_address",
         xff="request.headers[\"x-forwarded-for\"][0]"
  | type="response" | path=~"auth/.+/login.*"
  | label_format caller=`{{ if or (eq .ra "::1") (eq .ra "127.0.0.1") }}{{ regexReplaceAll "^(?:.*,)? *([^, ]+), *[^, ]+$" .xff "${1}" }}{{ else }}{{ .ra }}{{ end }}`
  | role="dagster"
  | caller="2.24.210.82"
  | line_format "{{.path}} role={{.role}} sa={{.ns}}/{{.sa}} caller={{.caller}} accessor={{.accessor}}"
```

The Kubernetes auth mounts are `auth/k8s-<cluster>/login`. OIDC logins are
`auth/oidc/oidc/callback`, which the `/login` filters above skip: swap them for
`|= "oidc/callback"` and filter on `auth.display_name` (`oidc-<username>`)
instead of the role. A failed login's response line carries an `error` field
and no `auth.accessor`.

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
  | label_format caller=`{{ if or (eq .ra "::1") (eq .ra "127.0.0.1") }}{{ regexReplaceAll "^(?:.*,)? *([^, ]+), *[^, ]+$" .xff "${1}" }}{{ else }}{{ .ra }}{{ end }}`
  | line_format "{{.op}} {{.path}} caller={{.caller}}"
```

Child tokens a token created have their own accessors. Find them in the
parent's `auth/token/create` responses (`response.auth.accessor`) and repeat.

## Cost

Production writes about 25,000 audit lines an hour. Keep queries to the
window you need and always name `environment`; a 24-hour Production query
scans about 6 GB in the archive.
