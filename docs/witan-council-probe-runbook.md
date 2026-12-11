# `svc-witan-probe` — the council-health synthetic-monitoring account

The fourth of witan's non-human principals, alongside `svc-witan-ci` (the
code-graph pipeline), `svc-witan` (the MCP serving tier), and `svc-witan-admin`
(break-glass maintenance).

## What it is for

Two alert rules already cover a lost `council` graph, from opposite
directions, and a real window sits between them:

- `WitanToolCallErrorRate` (`metric_rules/witan.py`) needs live MCP traffic to
  say anything — with none in the window it is `0/0 = NaN` and never fires.
- `WitanGraphBlockedAtStartup` (`log_rules/witan.py`) needs a pod restart — it
  reads the `graph blocked during startup` line omnigraph-server logs at boot.

`council` lost during a quiet period with no restart is invisible to both
until someone tries to use the service, which for a shared agent memory graph
can be hours. Neither existing health check can be deepened to close that gap
without breaking what it is *for*: omnigraph's `/healthz` is flat and
unauthenticated by design, and witan's own probe deliberately answers from
process state alone (deepening it converts backend slowness into frontend
death — see `applications/witan/deployment.py`).

So this is a separate, out-of-band, **authenticated** caller:
`applications/omnigraph/council_probe.py` runs a CronJob
(`check_council_health.py`) on its own schedule, in its own pod, carrying its
own Cedar identity. It runs two trivial reads against `council` — an ordinary
`match` and a full-text `search()` — and exits non-zero if either did not come
back. Nothing more. See the script's own module docstring for the wire-level
detail.

The second read is not redundant. Ordinary and full-text reads fail
independently: omnigraph's full-text rebuild-required guard refuses
`search()`/`bm25()` while explicitly leaving ordinary reads working, so a
probe that only did the first would report healthy through a total BM25
outage — which is precisely what happened to CI on 2026-09-08, for a week,
at a passing run every 15 minutes. It deliberately does not assert on the
number of hits: an empty result is a legitimate answer, and the failure mode
here is a refusal, not a wrong result.

It also checks index state (omnigraph 0.18), and fails only on an index that
is `incompatible`, the one state in which searches are refused. Before the two
reads it reads `council`'s index status on `main`, naming each incompatible
index with omnigraph's own remedy. After them it reads `/readyz`'s
`index_counts` over every served graph, which covers code-bridge and the
per-repo code graphs without this identity holding anything on them. The other
states leave answers the same (reads of the uncovered rows scan) and fail
nothing. `missing` follows the first write to a type that was empty at the
last index build, until the next maintenance window's `optimize` builds it.
`lagging` follows every write to a full-text index until
`omnigraph index rebuild --kind full-text` runs. The OK line logs both sets of
counts (`graph_indexes=…`, `server_indexes=…`). Both read `unreported` on a
pre-0.18 server (the 0.17.1 image the fmt14 rollback serves has neither
report), and the probe still runs both reads there. `server_indexes=unreported`
means `/readyz` had no counts, which it drops while any served graph's index
read fails; if it persists across runs, an incompatible index on a code graph
would go unseen, so check the server log.

When it fails on an index, run the remedy the message names against that
graph, with the server stopped the way the maintenance window stops it
(`--claim` and `--as svc-witan-admin`, then force-unlock the lock id the
command prints). For a `/readyz` failure, find the graph with
`omnigraph index status --graph <id> --json` first.

**It needs no new alert rule.** A failing run *is* the signal:
`WitanScheduledJobNeverSucceeded` and `eks_general.py`'s `WorkloadJobFailed*`
already alert on a failing CronJob, and the CronJob's name is in
`eks_general.py`'s fast staleness bucket for the "stopped running entirely"
case those miss.

## Why a fourth identity, not one of the other three

`svc-witan-ci` is permanently excluded from the memory graph by design (it is
a code-graph data pipeline with no role on the work graph — see
`memory.policy.yaml`'s header). `svc-witan-admin` is break-glass and should
not authenticate on a schedule. `svc-witan` is the serving tier's own
credential, live in every real user request, not something a monitoring job
should hold or rotate in lockstep with. `svc-witan-probe` costs nothing on any
graph but `memory`, and there it holds `read` + `invoke_query` only — no
`export`, no `change`, no `schema_apply`. See agent-kit
`mcp/servers/witan/policy/README.md` § "Non-human actors".

## Why it is optional, like `svc-witan-admin`

Unlike `svc-witan` (required in every environment — see
`witan-service-account-runbook.md`), an environment whose SOPS file has no
`probe_token` simply has no council-health CronJob deployed. There is no
crash-loop and no denied-but-authenticated state to reason about, because
nothing authenticates as this identity at all until the token exists.

## Provisioning it (per environment)

1. **Mint a token and put it in SOPS.** Two keys, and they must match, and the
   value must differ from `ci_token`, `admin_token`, and `service_token` — the
   stack refuses the deploy otherwise, for the same reason as every other
   identity here: Cedar tells these principals apart by actor id alone, so a
   shared value collapses two principals into one holding the union of their
   grants.

   ```bash
   tok="$(openssl rand -hex 32)"
   f=src/bridge/secrets/omnigraph/secrets.<env>.yaml
   sops set "$f" '["probe_token"]' "\"${tok}\""
   sops set "$f" '["actor_tokens"]["svc-witan-probe"]' "\"${tok}\""
   unset tok
   ```

2. **Deploy the omnigraph stack.** This writes
   `secret-operations/witan/probe-token`, adds the actor to
   `secret-operations/witan/service-tokens`, syncs a Kubernetes Secret from
   the first path via the Vault Secrets Operator, and creates the
   `witan-council-probe` CronJob in the `omnigraph` namespace — all in this
   one stack; unlike `svc-witan`/`svc-witan-admin` there is no witan-stack
   half to deploy separately, since the probe talks to omnigraph-server
   directly rather than through the MCP tier.

   The entry has to reach `actor-tokens` and then omnigraph-server before it
   authenticates anywhere — the server hashes its token map once at boot and
   never re-reads it. With token sync on (every environment, as of
   2026-08-05), the stack's own bootstrap Job folds the service-tokens map
   into its re-run trigger, so this lands within the same `pulumi up`. If you
   want to confirm without waiting on the deploy log:

   ```bash
   kubectl -n omnigraph create job witan-token-sync-manual --from=cronjob/witan-token-sync
   kubectl -n omnigraph logs job/witan-token-sync-manual
   ```

## Verifying

```bash
# The group is populated
kubectl -n omnigraph logs deploy/omnigraph-server | grep render-policy-groups
#   ... memory.policy.yaml [witan-users=33, witan-admin=1, witan-probe=1]

# The CronJob exists and has succeeded at least once
kubectl -n omnigraph get cronjob witan-council-probe
kubectl -n omnigraph logs -l app.kubernetes.io/name=witan-council-probe --tail=20
```

Same caveat as every other identity here: the boot-log render line rotates
out of the retained log within about ten minutes on a busy server. Read the
token map instead once it has:

```bash
kubectl -n omnigraph get secret actor-tokens -o go-template='{{index .data "tokens.json"}}' \
  | base64 -d | jq 'keys | map(select(startswith("act-") | not))'
#   [ "svc-witan", "svc-witan-admin", "svc-witan-ci", "svc-witan-probe" ]
```

**End-to-end acceptance for this task specifically**: make the probe fail for
a reason other than `council` actually being down (e.g. temporarily point
`OMNIGRAPH_GRAPH_ID` at a graph id that does not exist), and confirm the
CronJob-failure alert path fires — not by reading the manifest.

## Rotating

Same as minting: change both keys to a new value and deploy the omnigraph
stack. Each CronJob run mounts the Secret fresh in a brand-new pod, so unlike
the always-running data-tier Deployment there is nothing to restart — the very
next scheduled run picks up the rotated token.

## Related

- `docs/witan-admin-break-glass-runbook.md` — `svc-witan-admin`, same
  opt-in shape.
- `docs/witan-service-account-runbook.md` — `svc-witan`, the required
  counterpart, and the fullest write-up of the render-groups verification
  trap that applies here too.
- agent-kit `mcp/servers/witan/policy/` — the Cedar bundles (`witan-probe`
  group in `memory.policy.yaml`) and the boot-time membership renderer.
