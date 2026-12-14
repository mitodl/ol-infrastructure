# Hindsight memory service harness

A local stack for testing the OL extensions to Hindsight
(`src/ol_infrastructure/applications/hindsight/ol_memory_ext`) before they
ship. It runs the deployed image with the deployed settings, a Postgres whose
login has only the privileges the Vault `app` role grants, a local embeddings
server in place of Bedrock, and a real Keycloak, then checks who can read, write and delete what.

What `test_isolation.py` covers:

- only a token exchanged for the service by a listed app is accepted, and the
  learner always comes from the token's `sub`;
- an app reaches the token's learner's bank alone, reads every app's notes
  there, and can delete only its own;
- every write is a note under the note contract: the app's own tag, a kind the
  registry lists for the app in that bank with the source the kind fixes, a
  course key exactly when the kind takes one, the document id
  `<app>.<kind>[.<subject>]` with a subject the kind allows, an explicit event time and the kind's length
  limit; retags and unit edits are refused;
- a note is replaced only by a later or equal event: an older one is dropped
  with a 204, and the store refuses one that races past that check;
- an app can exchange a token issued to the client it shares a login with,
  which is how learn-ai's routes work (they log in through mit-learn's client);
- general memory is written only with a client-credentials token carrying the
  `ol-memory-general` scope, is readable by every app, and the grant never
  reaches a learner's bank;
- server-side LLM features and bank-wide operations are refused;
- the admin client can only run the forget sequence, and a forget racing an
  async retain leaves no rows behind.

## Running it

From the repository root:

```shell
export HINDSIGHT_VERSION=$(< src/bridge/lib/version_pins/HINDSIGHT_VERSION)
export KEYCLOAK_VERSION=$(< src/bridge/lib/version_pins/KEYCLOAK_VERSION)
docker compose -f scripts/hindsight/compose.yaml up -d db keycloak embeddings
# Wait for Keycloak on 127.0.0.1:8098, then build the realm.
uv run --with httpx scripts/hindsight/keycloak.py
docker compose -f scripts/hindsight/compose.yaml up -d hindsight
# Wait for http://127.0.0.1:8888/health, then:
uv run --script scripts/hindsight/test_isolation.py
```

The forget-race cases take about two minutes; add `-k 'not in_flight'` to skip
them. `hindsight.env` mirrors `hindsight_settings` in the stack's
`__main__.py` except for the embeddings provider and the note kind registry, and `init.sql` mirrors the Vault role statements there, so a
change to either belongs in both places.

## The note kind registry

The deployed validator reads `ol_memory_ext/note_kinds.json`, a copy of ol-llm's
`kinds.toml`. The harness mounts `note_kinds.json` from this directory instead
(`HINDSIGHT_API_OPERATION_VALIDATOR_KINDS_FILE` in `hindsight.env`), which
`harness_kinds.py` builds from the same kinds plus two sets of test kinds:

- ol-llm's conformance kinds (`conformance_kinds` in
  `ol_llm/memory/conformance.py`) for `learn-ai` and `mit-learn`, with `learn-ai`
  writing the general one, so ol-llm's live conformance run can point at this
  harness with those as its apps and general writer;
- the `harness-*` kinds `test_isolation.py` writes, with open subjects, so its
  checks of the contract do not depend on the subjects the released kinds list.

When `kinds.toml` changes, regenerate both from an ol-llm checkout at the version
that ships it, then restart the `hindsight` service:

```shell
OL_INFRA=/path/to/ol-infrastructure
uv run python -c "from ol_llm.memory import load_note_kinds; print(load_note_kinds().to_json())" \
  > $OL_INFRA/src/ol_infrastructure/applications/hindsight/ol_memory_ext/note_kinds.json
uv run python $OL_INFRA/scripts/hindsight/harness_kinds.py > $OL_INFRA/scripts/hindsight/note_kinds.json
```

## Unit tests for the embedding meter

`test_model_calls.py` checks `ol_memory_ext.model_calls.EmbeddingMeter` against
the Hindsight package (pinned to the deployed version in its script header),
with no containers: the counters and labels as `/metrics` renders them, that no
text or id reaches them, and that a failure never raises.

```shell
uv run --script scripts/hindsight/test_model_calls.py
```

## Checking a deployed environment

`qa_check.py` runs the learner path against the deployed QA service with a real
login: it logs a learner in through `ol-mitlearn-client`, exchanges that token as
`ol-learn-ai-client` and `ol-mitlearn-memory-client`, and checks retain, recall,
cross-app read, and that one app cannot overwrite or delete another's note. With
`--forget` it also runs the forget sequence and checks the fence. That erases the
learner's whole QA bank, every app's notes, so use a test learner. The fence then
holds that bank for an hour (`FENCE_SECONDS`), so another run with the same learner
inside the hour stops at the first retain with a 409.

```shell
kubectl -n hindsight port-forward svc/hindsight 18888:8888   # applications-qa

export VAULT_ADDR=https://vault-qa.odl.mit.edu
vault login -method=oidc
export MITLEARN_CLIENT_SECRET=$(vault read -field=client_secret secret-operations/sso/mitlearn)
export LEARN_AI_CLIENT_SECRET=$(vault read -field=client_secret secret-operations/sso/learn-ai)
export MITLEARN_MEMORY_CLIENT_SECRET=$(vault read -field=client_secret secret-operations/sso/mitlearn-memory)
export MEMORY_ADMIN_CLIENT_SECRET=$(vault read -field=client_secret secret-operations/sso/ol-memory-admin)

uv run --script scripts/hindsight/qa_check.py [--forget]
```

It prints a Keycloak login URL whose redirect is an unused path on
`rc.learn.mit.edu`, so the browser ends on mit-learn's 404 page with the code in
the address bar. Paste that URL back within five minutes, the olapps realm's
login code lifespan.
