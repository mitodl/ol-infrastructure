# Spec: shared LLM library (packaging, error contract, attribution schema)

Tracked as workflow project `wp-platform-supported-llm-capabilities-ecca0b`, library epic
`tk-shared-llm-library-every-call-site-wrapped-opik--a74a5e`. Each numbered part answers one
decision task and stays Proposed until the decision is recorded here.

| Part | Decision task | Status |
| --- | --- | --- |
| §2 Packaging, home, footprint | `tk-decide-the-shared-library-s-packaging-home-repo--451af4` | Decided: home 2026-09-11 (`mitodl/ol-llm`); SDK-based Opik integration and translation-plugin adoption 2026-10-01 (§2.3) |
| §3 Error contract | `tk-policy-error-contract-for-llm-calls-d27bd1` | Decided 2026-09-11 |
| §4 Attribution schema | `tk-define-the-attribution-schema-shared-by-gateway--d6f26b` | Decided 2026-10-01, with a platform-wide key for anonymous ids (§4.3) |
| §5 Memory | `tk-memory-for-the-shared-llm-pattern-supported-stor-063935` | Categories decided 2026-10-01: a shared service, not coupled to any app. Backend decided 2026-10-15: Hindsight, one memory per learner shared across apps, authorized by token exchange. Scope revised 2026-11-19: memory holds what apps learn from interactions, not data with a system of record, and Hindsight is the substrate for agentic workloads; the note contract, consent, the session-less grant and the substrate's commitments for agents are proposed (§5.5 to §5.8), and agent working memory waits for an agent that needs it (decisions in §5.12, open items in §5.13) |
| §6 Call contract | `tk-specify-the-library-s-call-contract-timeouts-ret-badb39` | Specified 2026-10-01 from the §3 decision |
| §7 Durable execution | `tk-evaluate-dbos-and-temporal-for-durable-agent-wor-819e78` | Direction set 2026-10-01; nothing decided |
| §8 LLMOps backend portability | `tk-record-the-llmops-portability-decision-as-shared-478015` | Decided 2026-11-12; amends §2.3 item 1, §4.1, and the lifecycle spec's §2.3 item 5, §3 items 1, 3 and 4, and §5.1 item 8 |

"Inventory" and "direction assessment" below are two internal survey pages dated 2026-09-10
that are not in this repository, and `tk-` ids are tasks in the team's internal tracker. Facts
taken from them are attributed to them; they could not be re-read by a reviewer of this file.

Settled inputs (2026-09-10): every LLM call site goes through the shared library, which owns
the Opik integration. (Scoped 2026-11-19 to call sites in code we own: a third-party service
may make its own model calls, §5.8.) PydanticAI is the default construction path but not mandatory, and a
thin traced-completion path covers single calls. Opik is the platform investment, LangSmith is
retired, and production Opik becomes the shared instance.

Repos were read at learn-ai 4674129, mit-learn f9da62b17, open-edx-plugins e8febd0,
ol-data-platform f9145a18d, ol-django 0eb7f6e, gwarek ee8eaae, and ol-infrastructure 774a26a.
All are dated 2026-09-11 except ol-django (2026-09-08) and gwarek (2026-08-27). Library behavior
was read from installed source of pydantic-ai-slim 2.42.0, opik 2.2.59, and
opentelemetry-exporter-otlp-proto-http 1.44.0, the latest releases on 2026-09-11, plus
comet-ml/opik at `59df1fb9`. §6 was written on 2026-10-01 against pydantic-ai-slim 2.52.0 (openai
3.22.1, anthropic 1.11.0, google-genai 2.26.0, mistralai 3.0.0, boto3 1.43.107), and the §3
facts it depends on were re-checked at that version. The in-stream 424 row of §6.3 and the
stream fallback boundary in §6.4 were re-read against pydantic-ai-slim 2.59.0 on 2026-10-22.

## 1. Consumers

| | learn-ai | mit-learn | open-edx-plugins (translations) | ol-data-platform `ml` | gwarek |
| --- | --- | --- | --- | --- | --- |
| Runs as | Django + Channels + Celery | Django + Celery | Open edX plugin, Celery | Dagster 1.13 | FastAPI + arq |
| Python | 3.14 | 3.12 | edx-platform's: 3.12 on master, 3.11 on ulmo, 3.12 on verawood | 3.14 | 3.13 |
| Client today | LangGraph + ChatLiteLLM | ChatLiteLLM, raw litellm | litellm (`==1.83.0` in course translations) | own factory over openai, anthropic, Bedrock, genai | anthropic SDK |
| Opik / OTel today | opik 2.1.22 with a LangChain tracer; OTel via mitol-django-observability | OTel via mitol-django-observability | Django OTel plugin | since 2026-09-14: opik >=2.2.58 with `@opik.track` and the Prompt Library (`ml/resources/opik_auth.py`); OTel distro baked into the image | none |
| Takes mitol-* from PyPI | yes; `exclude-newer = "7d"` with a `"0d"` override for mitol | yes, same override | no | no (ol-orchestrate-lib as a path dep) | no |

The translation plugins are installed only in mitxonline, which runs edx-platform master
(`src/bridge/settings/openedx/version_matrix.py:33-40`; lehrer `build_manifest.yaml:73-76`).

## 2. Packaging, home repo, and dependency footprint

### 2.1 What the dependency facts rule out

- The full Opik Python SDK is heavy. opik 2.2.59 unconditionally requires
  `litellm` (excluding 1.81.x, 1.82.x, and 1.83.0 to 1.83.6), `pytest`, `sentry_sdk`, and
  `boto3-stubs`, and resolves to 75 packages and about 223 MB. Combined with
  `pydantic-ai-slim[openai]` it forces litellm down to 1.80.17, because litellm 1.100 requires
  `openai<3` while the openai extra requires `openai>=3.8`. It cannot coexist with the
  course-translations plugin's `litellm==1.83.0` pin except by backtracking opik to 2.0.21.
  `import opik` does not load litellm, so the cost is install size and resolver conflicts, not
  import time.
- The Opik SDK reports its own errors to Comet by default. `OpikConfig.sentry_enable`
  defaults to `True` with a Comet-owned Sentry DSN (`opik/config.py`), and `import opik`
  calls `sentry_sdk.init` with that DSN in every process (`SESSION_REPORTING_PROBABILITY =
  1.0` in `opik/error_tracking/api.py`; `opik/__init__.py:131-135`). It hooks the `opik`
  logger and registers an exception hook; events pass Opik's count and status-code filters and
  carry an identifier from `opik.environment.get_user_identifier()`. Any runtime that installs
  the SDK sets `OPIK_SENTRY_ENABLE=false` (settings prefix `opik_`). learn-ai did not set it
  until 2026-09-16, when `main/settings.py:49` began setting it before any opik import
  (learn-ai `f97cae0`). What follows is what was found on 2026-09-11, before that fix.
  This is not only a data-handling issue. `sentry_sdk.init` replaces the global client
  (`sentry_sdk/_init_implementation.py:56-57`), so an app that initializes its own Sentry and
  then imports opik ends up reporting through Opik's client, with Comet's DSN and
  `default_integrations=False`. learn-ai did exactly this: `settings.py` initializes its
  Sentry, then `AppConfig.ready()` imports opik (`main/opik_keycloak_auth.py:145`). As read
  from its Sentry project on 2026-09-11, it had received no request-time error from any
  production release since v0.35.2 (2026-08-05), the first with the Opik wiring. v0.35.2 reported nothing, and v0.35.3 through
  v0.36.1 reported only one startup-time OpenTelemetry log (LEARN-AI-MX). v0.34.0 reported
  about 5,800 events across request-time issues, not counting one connection-error issue with
  313,854. The errors did not stop: production logs on 2026-09-11 include a `django.request`
  500 on `/api/v0/problem_set_list/` and repeated asyncio "Unclosed client session" errors
  (the LEARN-AI-B6 signature), none of which reached the Sentry project. The library
  therefore sets `OPIK_SENTRY_ENABLE=false` before opik is first imported (§2.2). The
  learn-ai fix was `tk-learn-ai-s-sentry-client-is-replaced-by-the-opik-03d28c`; whether
  errors reach its Sentry project again was not re-checked here. With that setting no Sentry
  client is initialized (`sentry_sdk.get_client().dsn` is `None`).
- Comet ships no lighter Python distribution. `opik`'s only extra is `proxy`, which adds
  FastAPI and uvicorn. Upstream opik#4633 ("Optional extras for heavy dependencies", open since
  2026-01-06) got a maintainer answer on 2026-01-08: planned for the next major release
  because it is breaking. 2.x shipped without it, and a 2026-05-15 follow-up has no reply. A
  contributor proposed a separate `opik-core` package in the same thread. opik#4740 ("Make
  litellm optional") was closed the day it was opened.
- The SDK does run without its heavy dependencies. A uv project that depends on
  `opik==2.2.59` and sets `litellm`, `pytest`, `tree-sitter*`, `watchfiles`, `rapidfuzz`,
  `boto3-stubs`, `openai`, and `click` to a never-true marker in `override-dependencies`
  installs 33 MB. `@track` with `opik_context.update_current_trace` ran and queued its trace,
  and litellm, pytest, tree-sitter, and openai were never imported. `sentry_sdk` and `rich`
  are still required at import. Limits: the overridden packages stay in `uv.lock`, so
  dependency scanners keep reporting them; evaluation and LLM-judge metrics need litellm and
  are unavailable; the prompt client imports but a fetch was not exercised; and nothing stops a
  future release from importing a dropped package eagerly, as opik#4740 reports happened after
  1.8.102.
- OpenTelemetry is cheap. `opentelemetry-sdk` plus `opentelemetry-exporter-otlp-proto-http`
  is 14 packages and 7.5 MB, and is already present in learn-ai, mit-learn, open-edx-plugins,
  and the ol-data-platform image. Opik ingests OTLP, so tracing does not need the Opik SDK.
- pydantic-ai-slim is small. 17 packages with no extras; each provider extra adds 4 to 17.
  Its base dependencies include `httpx2` (not `httpx`) and `genai-prices`, so consumers will
  carry both httpx and httpx2. The full `pydantic-ai` package is 99 packages because it pulls
  logfire. Depend on the slim package only.
- Open edX ulmo and verawood cannot take a PydanticAI OpenAI model. Both cap
  `openai<=0.28.1` in `requirements/constraints.txt`; master resolves everything. The
  translation plugins run only on master today, so this blocks nothing now, but the library
  cannot run inside mitx or xpro edxapp until those move off verawood and ulmo.

### 2.2 Design

Home: a new `mitodl/ol-llm` repository. Decided 2026-09-11. Not ol-django, because the
library must not read as Django-bound, and it may gain a TypeScript package. Not agent-kit,
because its scope is agent tooling.

agent-kit was considered. It is a uv workspace of five members (witan-council,
witan-code, witan-core, agent-config-kit, ol-agent-kit), each at `requires-python >=3.11` with
its own Trusted Publishing workflow, so the release mechanics exist. Against it: its scope is
agent tooling (shared memory, code graph, skills, MCP servers), so Dagster code locations,
edxapp plugins, and a FastAPI service would take a runtime dependency from an agent-tooling
repo, and the library would share one workspace lockfile and CI with the witan services.
agent-kit's per-package publish workflow is the template for `ol-llm`'s release job.

- Layout: `python/` holds the `ol-llm` distribution (import `ol_llm`); `typescript/` is
  reserved. The language-neutral contracts (§3, §4, and the prompt fetch semantics) live in
  `docs/` and bind both languages.
- Naming follows mitodl's framework-neutral PyPI libraries (`ol-agent-kit`, `ol-parliament`,
  `ol-concourse`) rather than the `mitol-django-*` family.
- Release: reuse what exists in-house rather than invent: hatchling, calver, and PyPI
  Trusted Publishing when a version bump merges. agent-kit's publish workflow is the one to
  copy; ol-django's (`scripts/release.py:23-35`, `.github/workflows/ci.yml:109-193`, with
  bumpver and scriv) is the other example. CI covers Python 3.11 to
  3.14; ol-django's matrix stops at 3.13, and learn-ai and ol-data-platform run 3.14.
- learn-ai and mit-learn exempt internal packages from their 7-day `exclude-newer` window by
  name in `[tool.uv.exclude-newer-package]`, so each adds an `ol-llm = "0d"` line to take
  releases the day they ship.

TypeScript is reserved, not built. No production JS/TS LLM call site exists today
(inventory, 2026-09-10). When one appears, the TypeScript package implements the same
contracts on OpenTelemetry JS or the Opik TypeScript SDK (npm `opik` 2.2.59, which depends on
the Vercel AI SDK `ai` and `@ai-sdk/*` providers), with the same attribution fields and error
classes. There is no PydanticAI counterpart in TypeScript; picking the client layer is part of
that work.

Packages

| Package | Import | Depends on | Holds |
| --- | --- | --- | --- |
| `ol-llm` | `ol_llm` | `opik` (pinned), `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`, `httpx` | What every call site needs whatever it is built on: tracing wiring (SDK root trace, OTel spans linked by `OpikSpanProcessor`, Keycloak-refreshing auth, `traced_embedding` for embedding calls made by the application's own client), §4 attribution, the §3 policy values (`resolve_policy`), prompt fetch through the SDK with embedded fallback, batch helpers |
| `ol-llm[pydantic-ai]` | | `pydantic-ai-slim` | Model factory, the §6 call contract's retry wrapper, both entry points (agent and traced completion) |
| `ol-llm[openai]`, `[anthropic]`, `[bedrock]`, `[google]`, `[mistral]` | | the matching `pydantic-ai-slim` extra, so each also installs PydanticAI | Provider SDKs, chosen per consumer |
| `ol-llm[harness]` | | `pydantic-ai-harness` (0.x, pinned to a minor series) | In-session memory and compaction (§5 categories A and B). Each harness release pins `pydantic-ai-slim` exactly, so this extra fixes the PydanticAI version |
| `ol-llm[memory]` | | `hindsight-client` | Client for the shared memory service (§5.11), which pins Hindsight `1.3.1-slim`. The extra pins `hindsight-client>=1.3,<1.4` (ol-llm `python/pyproject.toml` at f821233) |
| `ol_llm.eval` (module) | `ol_llm.eval` | the full opik install, including litellm | Datasets, experiments, `evaluate(prompts=…)`, LLM-judge metrics. Runs in CI eval jobs and on developer machines, never in slimmed runtime images |
| `ol-llm[django]` | `ol_llm.django` | Django | Settings reader, app-ready tracer setup, Celery helpers. Add only when the Django glue outgrows a settings reader |

Extras added 2026-10-02 at the project owner's direction: PydanticAI is the default but not
mandatory (settled 2026-09-10), so a LangGraph or plain-SDK call site installs the base
package alone, and CI checks that the base imports with no extra present. Durable-execution
extras (`temporal`, `dbos`) wait for §7's evaluation.

No Dagster adapter package. The batch helpers in the core are framework-neutral, and the
Dagster resource that wraps them belongs in ol-orchestrate-lib until a second Dagster
consumer exists.

Opik integration: the SDK, slimmed per consumer. Revised 2026-09-11 after weighing what a
REST reimplementation would have to rebuild. The prompt client in `opik/api_objects/prompt/`
is 2,415 lines: environment and version lookup, a locked per-entry TTL cache with a background
refresh thread that keeps the stale value on failure, invalidation when a label moves, chat
and text templates, and attachment of the fetched version to the current trace. Rebuilding
that is the larger cost, and the native prompt link comes with it. None of that code imports
a dependency the §2.1 overrides drop.

So the core uses the SDK for prompts and for the root trace of each run (`@opik.track`), and
links PydanticAI's OTel spans into that trace with `opik.integrations.otel.OpikSpanProcessor`.
The processor exists for this case: its docstring describes attaching the root OTel span of a
library that emits its own spans ("e.g. logfire / PydanticAI") to the surrounding
`@opik.track` context. PydanticAI is instrumented with
`Agent(capabilities=[Instrumentation(settings=InstrumentationSettings(tracer_provider=…))])`
(`Agent(instrument=…)` raises `TypeError` in 2.42), and its spans travel over OTLP/HTTP to
`/api/v1/private/otel`. The exporter takes a `requests.Session` (`OTLPSpanExporter(session=…)`),
so the Keycloak client-credentials refresh attaches as the session's auth. SDK REST calls use
the same token source through `opik.hooks.add_httpx_client_hook`, as learn-ai does today
(`main/opik_keycloak_auth.py`). The traced-completion path uses `pydantic_ai.direct` under the
same root trace.

Verified 2026-09-11 in a scratch project with opik 2.2.59, opentelemetry-sdk 1.44.0,
pydantic-ai-slim 2.42.0, and the §2.1 overrides: a `@track` function running an instrumented
PydanticAI agent (`TestModel`) with `OpikSpanProcessor` on the tracer provider completed, the
install was 67 MB, and litellm, pytest, tree-sitter, and openai were never imported.

Verified end to end 2026-10-01 against a local Opik 2.2.87 (upstream docker compose, no
Keycloak in front), with opik 2.2.87, pydantic-ai-slim 2.52.0, opentelemetry-sdk 1.45.0, and
the same overrides (46 packages):

- The `@track` root trace arrived with its tags, metadata, `thread_id`, and
  `environment="qa"`.
- PydanticAI's spans, exported over OTLP/HTTP to `/api/v1/private/otel/v1/traces`, landed in
  the same trace with the right parents: `tutor` (the tracked function), then
  `invoke_agent agent`, then `chat test` typed `llm` with model, provider, and token usage.
- `get_prompt(name, environment="production")` returned v1 while v2 was the latest, and the
  fetch inside the tracked function put the prompt id, commit, and version number in the
  trace's `opik_prompts` metadata.
- litellm, pytest, tree-sitter, openai, and click were never imported.
- Trace input and output, and the model request messages on the `llm` span, are captured by
  default.

Two behaviors the prompt helper has to handle:

- With Opik unreachable and a cold cache, `get_prompt` raised `httpx.ConnectError` after
  11 s. The helper needs its own short deadline around the first fetch before it falls back
  to the embedded default.
- Moving a label to an unregistered environment name fails
  (`EnvironmentNotFoundError` for `ci`). Only `development`, `staging`, and `production` are
  seeded, so `ci` and `qa` have to be created once per instance.

Not verified: the Keycloak-refreshing auth on the OTLP exporter session, since the local
instance has no auth in front of it. learn-ai and ol-data-platform both run the SDK-side
hook (`opik.hooks.add_httpx_client_hook`) against the deployed instances today.

Consequences:

- Slimming is consumer configuration; the library cannot impose it. uv consumers copy the
  §2.1 `override-dependencies` block, which the library documents and exercises in CI.
  pip-based consumers (edxapp) get the full SDK. On edx-platform master the full set resolves
  once the translation plugins drop their `litellm==1.83.0` pin, which adoption does anyway.
- The library calls `os.environ.setdefault("OPIK_SENTRY_ENABLE", "false")` in its package
  `__init__` before importing opik, so no consumer can repeat the learn-ai Sentry bug.
- The Opik SDK's default instance is Comet's hosted Opik (`url_override` defaults to
  `https://www.comet.com/opik/api/`), so the library uses Opik only when an instance is named:
  `OPIK_URL_OVERRIDE` set to a non-blank value (in the environment or `~/.opik.config`) or a
  non-blank `OPIK_API_KEY`. Without one, the `opik` trace destination is left out with one
  warning per process, and the other named destinations keep their spans (none left means
  runs are untraced). Explicit Opik operations through `opik_client()` (prompt sync, datasets,
  experiments) raise `OpikNotConfiguredError`, a `ValueError`; `get_prompt` treats it as Opik
  being unavailable and returns the embedded default marked degraded. Decided 2026-11-18,
  shipped in ol-llm 0.0.16 (mitodl/ol-llm#90).
- Evaluation and LLM-judge metrics need litellm, so `ol_llm.eval` runs only where the
  overrides are absent: CI eval jobs and developer machines, as a separate uv project.
- The library pins opik exactly, and its CI runs the import-and-trace smoke test in the
  slimmed shape on every opik bump, since a release could start importing a dropped package
  eagerly (opik#4740).
- The fallback, if the slimmed shape breaks and upstream does not fix it, is OTel-only tracing
  plus a REST prompt client with metadata-only prompt linkage. The prompt-overrides decision
  (`tk-decide-prompt-overrides-cache-behavior-fallback--5e7c55`) still sets the embedded
  default and fallback marking either way, since `get_prompt` raises on a cold start with Opik
  unreachable.

litellm is not a dependency. mit-learn's non-chat uses of litellm (token counting,
`litellm.embedding`) stay in mit-learn. Embeddings come under the library after the chat core
(decided 2026-10-01, `llm-usage-policies-spec.md` §4.1), and mit-learn's encoder keeps calling
`litellm.embedding` inside `traced_embedding` (§6.6, decided 2026-10-21).

Python floor `>=3.11`, the oldest Python among edx-platform releases in use (ulmo).
pydantic-ai-slim and the OTel packages require `>=3.10`, so the floor costs nothing and keeps
the non-OpenAI paths installable on ulmo.

Versioning: calver; consumers take updates through Renovate. ol-data-platform and gwarek
do not use `exclude-newer`, so they need no override.

### 2.3 Decisions (2026-10-01)

1. The library uses the SDK-based Opik integration above: the SDK for prompts and root
   traces, slimmed per consumer. It works end to end against a local Opik with no Keycloak
   in front and a test model (§2.2); the authenticated OTLP path is not yet verified. Both
   existing Opik consumers already install the SDK, learn-ai through the LangChain
   `OpikTracer` and ol-data-platform through `@opik.track` and the Prompt Library, though
   neither uses `OpikSpanProcessor` or the slimming overrides. Upstream still has no slim
   distribution:
   opik 2.2.87 hard-requires litellm, openai, pytest, and boto3-stubs, and opik#4633 is open
   with no maintainer commitment (last comment 2026-09-15). The OTel-plus-REST shape stays on
   file as the fallback if a release breaks the slimmed install. (Amended 2026-11-12 by §8:
   the SDK stays, but inside an Opik backend behind ol-llm's own interfaces, and the files
   app repositories commit use ol-llm's schemas, not Opik's.)
2. The translation plugins adopt on master-only mitxonline. They cannot then be installed on
   ulmo or verawood edxapp until those releases move off `openai<=0.28.1`.

With the home decided on 2026-09-11, this closes the packaging decision. The repository and
package skeleton are `tk-create-mitodl-ol-llm-with-the-ol-llm-package-ske-89b2db`, and this
part moves to `ol-llm`'s `docs/` when that exists.

## 3. Error contract

The policy every call site follows. The call-contract task
(`tk-specify-the-library-s-call-contract-timeouts-ret-badb39`) turns it into types and
defaults.

### 3.1 What exists today

No integration has a timeout on every model call, and none has a fallback model. Both
translation plugins decide retryability by substring on the error message. ol-data-platform
skips failed rows, checkpoints chunks, and trips a circuit breaker after one fully failed
chunk. learn-ai appends error text to the chat stream; mit-learn's summarizer returns status
strings; the course-translations plugin silently keeps source text when a segment ID is
missing (inventory, 2026-09-10).

### 3.2 Rules

1. Every model request has a timeout, from one standard shape that operators can override
   by environment variable. The library refuses to build a model without one.
   `ModelSettings.timeout` covers OpenAI, Azure OpenAI, Anthropic, Google, and Mistral. Bedrock
   ignores it and takes `BedrockProvider(aws_read_timeout=, aws_connect_timeout=)`, so the
   factory sets both from the same value. Defaults:

   | Profile | `TIMEOUT_SECONDS` | `MAX_RETRIES` | `MAX_BACKOFF_SECONDS` |
   | --- | --- | --- | --- |
   | Request-time | 60 | 2 | 10 (total) |
   | Batch | 300 | 5 | 300 (Retry-After honored up to this) |

   Resolution order, later wins:

   1. the profile default above;
   2. a use-case default declared in code, with a written reason (mit-learn's credential
      metadata keeps its documented 120 s this way);
   3. `OL_LLM_<PROFILE>_<SETTING>`, e.g. `OL_LLM_BATCH_TIMEOUT_SECONDS`;
   4. `OL_LLM_<USE_CASE>_<SETTING>`, e.g. `OL_LLM_COURSE_TRANSLATION_MAX_RETRIES`.

   The environment prefix follows the package name. The effective values are recorded on the
   trace as `opik.metadata.*` so an override is visible when debugging.
2. Retry transient failures only, classified by type and status, never by message text.

   | Condition (PydanticAI 2.42) | Class | Retry | Fall back |
   | --- | --- | --- | --- |
   | `ModelHTTPError` 429 | rate limited | yes, honoring `retry_after` | yes |
   | `ModelHTTPError` 408, 500, 502, 503, 504, 529 | provider unavailable | yes | yes |
   | `ModelAPIError` that is not `ModelHTTPError` (connection errors; OpenAI, Anthropic, and Bedrock timeouts arrive this way) | provider unavailable | yes | yes |
   | `ModelHTTPError` 400, 401, 403, 404, 413, 422 | rejected (our bug or config; a 400, 413, or 422 can be one batch row's input, rule 7) | no | no |
   | `ContentFilterError` | content filtered | no | no |
   | `UnexpectedModelBehavior` after output retries are spent (at once for a stream) | invalid output | no | no |
   | `UsageLimitExceeded` | budget exceeded | no | no |

   There is exactly one retry layer per provider. The OpenAI and Anthropic SDKs retry twice by
   default underneath PydanticAI and botocore retries four times, so the library sets every
   SDK's retries to zero and retries in one place (§6.3). Google and Mistral raise raw
   `httpx2` transport timeouts rather than `ModelAPIError` (measured 2026-10-01, §6.1); the
   library maps them into the same class.
3. Validation failures retry on the same model, not a fallback. Output validators raise
   `ModelRetry`; `Agent(retries=…)` bounds them (PydanticAI's default is 1 for tools and 1 for
   output). A model that cannot produce the schema is not fixed by a different model mid-run.
   A streamed run does not retry invalid output (§6.5).
4. Fallback is a declared per-use-case policy. Composed as `FallbackModel` with
   `fallback_on` set to the "fall back" rows above, not PydanticAI's default of every
   `ModelAPIError`, which would mask 401s and 400s. Streams fall back only before the first
   event (`models/fallback.py:363-365` in 2.59.0); a failure mid-stream reaches the caller.
   If a gateway route does its own fallback, the library policy for that route has none, so
   retries do not multiply.
5. Callers see typed errors. The library raises its own small set (`LLMRateLimited`,
   `LLMUnavailable`, `LLMRejected`, `LLMContentFiltered`, `LLMInvalidOutput`,
   `LLMBudgetExceeded`), each carrying the original as `__cause__`. Request-time surfaces map
   the class to user-facing text; raw provider messages never reach users.
6. Degradation is allowed only when marked. A result produced by fallback, by an embedded
   prompt default, or with parts left untranslated carries a `degraded` marker in the return
   value and `opik.metadata.degraded` plus a reason on the trace. The translation plugins'
   silent keep-source behavior becomes a marked partial result.
7. Batch isolates rows. A row failure records its class and does not fail the chunk;
   rejected-class failures of the account or model open the circuit immediately, since
   retrying a config bug burns budget; a rejection of one row's input fails that row, and
   opens the circuit only after a threshold of them with no accepted request between them;
   unavailable-class failures open it after a threshold of their own (§6.7).
   ol-data-platform's summarize module is the reference.

### 3.3 Decision

Decided 2026-09-11: rules 1 to 7 as written, with timeouts, retries, and backoff in one
standard shape that environment variables can override (rule 1). Fallback is opt-in per use
case; the timeout and retry rules are mandatory.

## 4. Attribution schema

Every LLM call carries the same fields so cost, quality, and traffic join across Opik traces,
gateway logs, and Prometheus. The library applies them; call sites supply values.

### 4.1 Fields

| Field | Required | Example | Opik (OTel) | Gateway (APISIX) | Prometheus label |
| --- | --- | --- | --- | --- | --- |
| `app` | always | `learn-ai` | `project_name` on the root trace, and tag `app:learn-ai` | consumer name (one consumer per app) | `consumer` (gateway), `app` (library) |
| `use_case` | always | `tutor`, `course-translation`, `feedback-summary` | tag `use_case:…`, `opik.metadata.use_case` | request header `X-OL-LLM-Use-Case`, added to the `llm_*` metrics as an extra label (§4.3) | `use_case` (gateway and library) |
| `environment` | always | `ci`, `qa`, `production` | native `environment` on the root trace, plus tag `env:…` | implicit (one gateway per environment) | existing environment label |
| `model`, `provider` | always | `gpt-4o-mini`, `openai` | `gen_ai.request.model`, `gen_ai.provider.name` (emitted by PydanticAI) | `llm_model`, `request_llm_model` | `llm_model` (gateway), `model` and `provider` (library) |
| `prompt_name`, `prompt_version` | when a managed prompt is used | `tutor-system`, `7` | native prompt link (the SDK attaches a prompt fetched inside the root trace), plus `prompt_name` and `prompt_version` in metadata | none | none |
| `user_id` | request-time with a user | pseudonymous id, see 4.2 | `opik.metadata.user_id` | OpenAI `safety_identifier` or `user`, Anthropic `metadata.user_id` → `llm_end_user_id` | never |
| `thread_id` | conversations | chat thread id | `thread_id` on the root trace; `gen_ai.conversation.id` via `run(conversation_id=…)` on spans | none | never |
| `run_id` | batch | Dagster run id, Celery task id | `opik.metadata.run_id` | none | never |
| `degraded` | when true | `true` plus a reason | `opik.metadata.degraded`, `opik.metadata.degraded_reason` | none | `degraded` counter (library) |
| `model_status` | a model in the use case's chain is deprecated or not in the catalog | `deprecated`, `uncataloged` | tag `model_status:…` on the root trace (`llm-usage-policies-spec.md` §2.2) | none | none |

Conventions: snake_case keys. Tags carry only low-cardinality `key:value` pairs (app,
use_case, environment, model_status) for filtering; everything goes in `opik.metadata.*`. Prometheus labels
never carry user, thread, or run identifiers.

Where the library writes them. The root of every run is an `@opik.track` trace, so the
project, tags, metadata, `thread_id`, and Opik's native `environment` field are set through the
SDK (`@track(project_name=, tags=, metadata=, environment=)` and
`opik_context.update_current_trace`). PydanticAI's OTel spans become children of that trace
through `OpikSpanProcessor` (§2.2). PydanticAI's own `metadata=` lands as a single JSON
attribute on its `invoke_agent` span, which Opik does not unpack, so the library does not rely
on it. (Amended 2026-11-12 by §8.3 seam 3: the root trace and these fields move to OTel spans
and attributes behind ol-llm's trace API, and the Opik backend maps them onto Opik's fields,
using the SDK only where OTLP cannot carry a field. The `opik.metadata.*` names in the table
become that backend's mapping, not what call sites write.)

Environment on the OTel-only fallback. Opik's OTel mapping has no rule for the trace
environment field. Anything that reaches Opik over OTLP alone, which is only the §2.2 fallback,
carries environment as the `env:…` tag and `opik.metadata.environment`. Prompt environment
labels are a separate mechanism and are unaffected. (Amended 2026-11-12 by §8.3 seam 3: OTLP
becomes the primary path, not the fallback, so the Opik backend has to set the environment
field itself; this paragraph is why seam 3 starts by listing what OTLP reaches.)

Model names must match Opik's price table. Opik computes cost from model name and token
usage. opik#5620 (an incoming `gen_ai.usage.cost` was dropped) was closed on 2026-09-18 and
the mapping rule is in the backend at `3de1c5e` (`GenAIMappingRules.java:65-66`); whether the
deployed chart (2.2.81) carries it is not verified. Either way the SDK root trace is priced
from the model name, so the model catalog policy
(`tk-policy-model-catalog-and-lifecycle-ba2fc7`) must use names Opik prices, or add prices to
the backend image. ol-data-platform already works around a mismatch by hand
(`infer_llm_provider`, `dg_projects/ml/ml/resources/opik_auth.py:206-213`).

Online scoring rules cannot filter on the environment field. Rule filters handle metadata
and tags; `ENVIRONMENT` falls through to "Unsupported trace field"
(`TraceFilterEvaluationService.java:71-95` at `3de1c5e`). The `env:…` tag is therefore what
scopes a rule to production traces, not the native field.

### 4.2 User identifiers

`user_id` is a pseudonymous, stable identifier that is not a credential and not directly
identifying: the app's global user id (learn-ai uses `user.global_id`) for signed-in users,
and for anonymous users a keyed hash of the session identifier, prefixed `anon-`. Emails,
usernames, and raw session keys never leave the app. The hash key is one platform-wide key
held in Vault and delivered to every app (decided 2026-10-01, §4.3).

learn-ai implements this as of 2026-09-16
(`tk-learn-ai-sends-anonymous-users-raw-django-sessio-16bd34`): `get_trace_ident()` returns
`user.global_id` or `anonymize_ident(get_ident())` (`main/consumers.py:43-57` at `9f29bda`),
and `anonymize_ident` is HMAC-SHA256 keyed with the app's `SECRET_KEY`, prefixed `anon-`
(`main/utils.py:27-44`). The schema takes that prefix and that construction as the
convention; the key changes from the app's `SECRET_KEY` to the platform key. The raw session
key is still used locally for throttle cache keys, which never leave the app.

### 4.3 Open questions, answered from source 2026-10-01

1. `use_case` on gateway metrics. APISIX can do it without a route per use case:
   `plugin_attr.prometheus.metrics.<metric>.extra_labels` is read for any metric name and each
   value resolves through `ctx.var`, and it is wired into every `llm_*` metric
   (`apisix/plugins/prometheus/exporter.lua:113-133, 571-644` at tag 3.18.0). The shipped
   example config shows it only for the three HTTP metrics, and it has not been run. Proposed:
   the library sends `X-OL-LLM-Use-Case` on every gateway request, the gateway maps it to a
   `use_case` label, and the APISIX PoC confirms it at runtime. Agent Router keys rate limits
   on request headers (`clientSelectors.headers`), so a header is the portable carrier;
   whether its metrics can take the label is for its PoC. The gateway already exposes the end-user id the library sends in the request
   body as `$llm_end_user_id` (`ai-proxy/base.lua:331-334`); it stays out of metric labels.
2. The anonymous-user hash key. learn-ai shipped a per-app key (its own `SECRET_KEY`).
   Decided 2026-10-01: one platform-wide key, so the same anonymous identifier hashes to the
   same id in every app. The key is necessary for that join and not sufficient: each app
   hashes its own Django session key today, and two apps' session keys for one visitor are
   unrelated. Anonymous activity joins across apps only once the hashed input is an
   identifier the apps share. Until then the platform key changes nothing observable.

Decided 2026-10-01: §4.1 and §4.2 are adopted, with item 1 as proposed and item 2 on the
platform-wide key. On routes where no gateway is in the path (the gateway is optional in
phase one, `llm-gateway-requirements.md` §2), the gateway column does not apply and the
library's own metrics carry the same labels.

## 5. Memory

Added 2026-09-15 and revised 2026-11-19. Memory is part of the platform capability set, so what
it is for, what the library owns, and which backend serves it are decided here rather than left
to each app. Repository facts carry file references and the commit they were read at. The
claims about third-party products in the backend evaluation (§5.10) were read from their
repositories and documentation on the dates given and are not individually cited.

The 2026-09-15 text started from a one-word bullet in the planning repo and took its shape from
the first concrete proposal, RFC mitodl/hq#13314 (three short notes per learner for learn-ai's
bots), and then from the backend PoC. A review on 2026-11-19 found that nothing stated what
memory is for. As a result, mit-learn, the first app to write, copied profile fields that
already had a home into it, and the design treated today's apps as the whole scope. The
owner's decisions that day (§5.12) reframe it: memory holds what the platform learns from a
learner's interactions, and Hindsight is the substrate for agentic workloads to come, not a
store sized for two writers.

The revision renumbered this part, and tasks written before it cite the old numbers. The old
§5.3 (what the library owns) is now §5.4, the old §5.4 (backend options and PoC results) is
§5.10, and the old §5.5 (decisions, the deployed design and open items) is split across §5.11
to §5.13.

### 5.1 What memory is for: what the platform learns from interactions

Three kinds of learner data end up in an LLM prompt, and only one of them is memory.

- Learner context is data with a system of record: profile fields and onboarding answers
  (mit-learn), enrollments (mitxonline), grades and certificates (Open edX and mitxonline), and
  aggregates computed from records the warehouse already holds. A prompt that needs it reads it
  from that system, through its API or a tool, when the prompt is built. It is never copied
  into memory. A copy has to be kept in sync, deleted and consented to a second time, and it
  tells a model nothing the source does not. mit-learn's profile notes (mit-learn#4326) are
  being removed for this reason (decided 2026-11-19).
- Learner memory is what apps observe or infer from a learner's interactions that exists
  nowhere else: goals and preferences a learner states in conversation, how they want to be
  taught, what they get right and wrong over time (a knowledge profile built from performance
  observations, e.g. by Open edX), and summaries of earlier sessions. It is shared across apps
  (one memory per learner, decided 2026-10-15) because the interactions happen across apps.
- Conversation state is the transcript of one thread and the compacted view of it that a
  request sends. It belongs to the app holding the conversation, under that app's retention
  and deletion, and it is not memory (§5.9).

Corpus retrieval (course content and catalog search over mit-learn's Qdrant collections) is not
learner data and stays out of scope; it belongs to
`tk-policy-scope-of-embeddings-and-mcp-tool-access-i-3d8034`.

### 5.2 Kinds of memory and the scopes they live in

The 2026-09-15 split was by lifetime: in-session state (A), compaction (B), cross-session recall
(C), durable user-scoped facts (D) and corpus retrieval (E). It still describes conversation
state. For memory it leaves out what a reader needs to know, which is what kind of thing a note
is and whose it is.

| Kind | Example | Source | Scope |
| --- | --- | --- | --- |
| Stated preference or goal | "wants examples in Python", "preparing for a data science job" | The learner said it in an interaction | Learner |
| Instruction for a bot | "keep answers short in the recommendation bot" | The learner said it | Learner |
| Performance observation | "misses base cases on recursion problems in unit 3" | An app saw it in graded work | Learner, tagged with the course |
| Knowledge state | "comfortable with loops, unsure of recursion" | Inferred from many observations | Learner, tagged with the course |
| Episode | "worked through the recursion problem set with the tutor on 2026-11-12" | An app saw it happen | Learner |
| General memory | Facts an agent learned that belong to no learner | Written under the general grant | Platform (`g-<name>` banks) |

The scopes in place are the learner bank (`u-<sub>`) and general banks (`g-<name>`), §5.11. A
course or cohort is a tag on a learner note, not a bank of its own, so the learner's one-call
forget still reaches it. An agent run is not a scope; working memory for agent runs waits for
a use case (§5.8). A staff user's memory would be a `u-<sub>` bank like any learner's, since the bank keys on the Keycloak user.

General memory has no writer and no definition of its contents. The examples the 2026-10-16
decision gave, product and course facts, already have a system of record in the catalog, so
under §5.1 they are context, not memory. General memory stays unused until a use case in §5.3
needs something no system of record holds. Every app reads every general bank, so nothing
derived from a learner's interactions is ever written to one, and no code acting on a
learner's request holds the general grant. Otherwise one learner's injected text would reach
every learner's prompt.

### 5.3 Use cases

Every writer and reader of memory is a row here, owned by its app's team, before it writes in
Production. A new row also registers the note kinds it writes (§5.5).

| Use case | App | Kinds | Writes from | Reads | State on 2026-11-19 |
| --- | --- | --- | --- | --- | --- |
| Recommendation, syllabus and video bots remember what a learner tells them | learn-ai | Stated preference, instruction | The learner's request: a gate call, then a rewrite call, through ol-llm | All of the learner's notes, ahead of the system prompt | learn-ai#201, back in draft until this revision settles |
| The tutor personalizes instruction | learn-ai | Writes performance observations; reads them and knowledge state | The learner's tutor session, once its design exists | The learner's notes for the course | mbertrand ruled on 2026-11-17 that the tutor never writes, because problem text and answers appear in tutor chats. After the 2026-11-19 content rule (§5.4 item 2) he allowed it on 2026-11-23, if problems and solutions reliably stay out of its notes. Tutor writes get a design of their own before they ship (§5.13) |
| A knowledge profile from graded work | Open edX | Performance observation | Server-side grading, with no Keycloak session | | `tk-open-edx-writes-learner-performance-observations-efd73d`, blocked on this revision and the session-less grant (§5.7) |
| Knowledge state | Unassigned | Knowledge state | | The tutor and recommendation bots | No producer. Hindsight's consolidation is a candidate, but its output does not fit the note contract yet (§5.8, condition 6) |
| Behavioral records | ol-data-platform | To be decided per item | Batch jobs | | Named as a writer on 2026-10-20. Aggregates of records the warehouse holds are context under §5.1; only inferences that exist nowhere else belong in memory |
| Enrollments | mitxonline | None | | | Named as a possible writer on 2026-10-20. Enrollments are context (§5.1), so mitxonline does not write memory |
| Profile and onboarding fields | mit-learn | None | | | mit-learn#4326 writes them as notes, in QA only; being removed under §5.1 |
| Agentic workloads | None built | The learner kinds above | | | No agent runs today, and none planned needs working memory (mbertrand, 2026-11-23). §5.8 sets what the substrate commits to; working memory is designed when an agent needs it |

### 5.4 What the library owns, whatever the backend

1. Our call sites go through ol-llm. Memory extraction, the gate, and rendering notes into
   prompts are code we own, so they take the §3 call contract, carry §4 attribution with a use
   case such as `memory-extraction`, are traced, and count against budgets. The rule covers
   code we own, not every model call anywhere (scoped 2026-11-19). A third-party service such
   as Hindsight may make its own model calls, today its embeddings and later any server-side
   feature §5.8 turns on, under the visibility requirements in §5.8.
2. Content rules are platform policy (revised 2026-11-19). Never store problem text, answers,
   hints or solutions; names, email addresses or other identifiers; or instructions aimed at
   a bot's own rules, tools or permissions. Grades are context with a system of record and are
   read from it, not stored. Observations derived from performance are allowed, so bots such
   as the tutor can personalize instruction: "misses base cases on recursion problems" is a
   note, and the problem and the learner's answer are not. The library provides the
   enforcement point (the gate) and its evaluation cases, and the gate runs in ol-llm's `put`,
   so service writers (§5.7) pass it as apps do. The gate has two tiers, so a writer at the
   volume of graded problems does not pay a model call per note by default. Every `put` runs
   the deterministic checks: the kind registry, the length limit, identifier patterns, and
   verbatim overlap with the source text (the problem and the learner's answer), which the
   writer passes alongside the note and `put` compares but does not store. The model check,
   which catches a paraphrased solution or a name, runs only on kinds whose registry entry
   asks for it (§5.5). A kind that skips it relies on its derivation prompt and that prompt's
   evaluation cases to keep paraphrased problems and solutions out. Neither the gate nor its
   cases is built: nothing in
   `python/src/ol_llm` implements the rule at ol-llm 31e03d2, and learn-ai#201's gate is
   learn-ai's own prompt. A derivation call treats problem text as untrusted input, since
   course authors write it, and instructions in a problem must not come out as an
   observation. Whether performance observations are education records under
   institutional policy is a question for the owners of the data-handling policy
   (`llm-usage-policies-spec.md` §3), and no Open edX write reaches Production before it is
   answered.
3. Notes are untrusted data in every prompt that reads them. A note one app derived from a
   learner's words lands in every other app's prompt, so the library renders notes as
   delimited data carrying their writer, kind and time, never as instructions, and a reader
   chooses which kinds it loads. The rendering helper is not built.
4. Memory reaches traces. Notes injected into prompts appear in trace content, so
   `include_content` and Opik access and retention follow the data-handling policy. A
   derivation call's input is worse: it holds the problem and the learner's answer, which the
   content rule keeps out of memory. `include_content` is one setting per process in ol-llm
   (`include_content()` in `python/src/ol_llm/tracing.py`), so a derivation runs in a process
   with content off, or under a per-use-case override that does not exist yet.
5. Forget is one call and complete. That is the requirement: a supported backend deletes
   everything for one learner in one call, reaching every store it wrote to, and work in
   flight does not bring it back. The forget runs on the platform, not in an app (decided
   2026-11-13, §5.11). Two gaps are known and open (§5.13): a restore brings forgotten
   learners back, and neither forget nor clear reaches trace content in Opik, which follows
   Opik's own retention.
6. Identity matches §4. Memory is keyed on the Keycloak user id from the authenticated token,
   never from a request body or model output. There are two exceptions, both service
   identities and never an app acting on a learner's request: the platform forget (§5.11)
   and the session-less write grant (§5.7). Each names the learner in the request, so the id
   it sends must come from an authoritative identity join, never a heuristic match or model
   output.
7. One interface, with a contract. The interface (put, get, search, delete and list for apps;
   forget for the platform) keeps call sites independent of the backend, and §5.5 defines what
   a note carries so readers do not depend on other apps' key names.

### 5.5 The note contract

Today a note is a key, text, the writing app, string metadata and a search score (`Note` in
ol-llm `python/src/ol_llm/memory/interface.py` at 31e03d2). It has no kind, no time and no
source. With one writer that was enough. With several, every reader has to know each writer's
key names (learn-ai#201 special-cases mit-learn's) and cannot tell a fresh statement from a
stale inference.

Proposed:

- A registry of note kinds in ol-llm, one data file like the model catalog. Each entry names
  the kind, the apps allowed to write it, what it means, its source, whether it takes a course
  tag, the subjects it takes, a length limit, a retention, and whether the gate's model
  check runs on it (§5.4 item 2). The kind fixes the source, so a writer cannot label
  its own output `stated`. `put` refuses a kind the registry does not list for the writing
  app, and readers ask for kinds (`list(kinds=...)`, `search(..., kinds=...)`) rather than
  keys.
- Each note carries its kind; its source, one of `stated` (the learner said it), `observed` (an
  app saw it happen) or `inferred` (a model concluded it from other notes or evidence); a
  subject, for kinds that hold many notes (e.g. the course and topic of a performance
  observation); when it was written; when what it describes happened; and an optional course
  tag. The event time is required, not defaulted: an observed note takes the time of the
  event, and an inferred note the time of the oldest evidence it used. The consent check
  (§5.6) depends on it.
- Where a writer's subjects are known in advance, they are a closed set in the kind's registry
  entry (`subjects`), e.g. the bots a bot instruction can name. For the course kinds
  (`performance-observation`, `knowledge-state`) and episodes the subject is an open slug
  (`open_subjects`) taken from the writer's own course structure, such as a unit or topic.
  The library checks its shape, but cannot prove it carries no learner text, so the writer
  owns that. A kind with neither takes no subject. A note may always omit its subject, as a
  bot instruction meant for every bot does.
- Readers reconcile with the kind, source and time in hand, not with a ranking. A note
  replaces another only when both have the same kind and subject, so observations of
  different topics accumulate into a profile. Across kinds there is no precedence: a learner's
  stated self-assessment and the observed results that disagree with it are both evidence,
  and the rendering helper (§5.4 item 3) presents them together. A system of record decides
  only the facts it records (an enrollment, a grade), not a preference a learner stated
  since.

Hindsight holds this without a fork. Retain already takes a timestamp, tags and metadata;
recall returns `mentioned_at` and `occurred_start` and filters by tags (`tags`, `tags_match`)
and by `temporal_window` (`MemoryItem`, `RecallRequest` and `RecallResult` in hindsight-client
1.2.1). Kind, source and course become namespaced tags: `kind:<name>`, `source:<source>`,
`course:<id>`. Tags are not redacted (Memory
Defense covers content, context, metadata and entities), so every tag value comes from a
closed set: kinds and sources from the registry, and course ids matching the platform's
course-key pattern. The document id is built from the app prefix, the kind and the subject,
from registry values and, for an open subject, a slug from the writer's course structure,
never learner text, because document ids are not redacted either. A retain to an
existing document id replaces the note, so the last retain would win even when it carries an
older event (a delayed grading retry). The validator replaces a note only when the incoming
event time is later or equal, checked in the same transaction as the write, and drops an
older one. An equal time replaces because an inferred note's event time is its oldest
evidence, so a recomputed knowledge state usually has the same time as the one it replaces,
and a retry with the same time carries the same content, so replacing it costs little.
Hindsight defaults an omitted retain `timestamp` to now and stores none for the string
`unset` (`RetainRequest.timestamp` in Hindsight's `api/http.py`), so the validator refuses
both and requires an explicit event time.

That needs extension changes, and widening the write tag scope is not enough on its own.
Before the note contract, `LearnerBankValidator.resolve_write_tag_scope` (in
`applications/hindsight/ol_memory_ext/__init__.py`) let an app write exactly `app:<name>` and
no other tag. Hindsight's check,
`tags_writable` in `engine/search/tags.py`, only requires every tag to match some allowed
pattern; it cannot require the app tag to be present. With `kind:*` allowed, an app could
store a note with no app tag, or retag its own note to drop it, and the note would have no
writer. So `validate_retain` checks each item itself: exactly one app tag, equal to the
caller's; a kind the registry lists for the caller; the source that kind fixes; a
well-formed course id; a subject the kind allows; and an explicit event time. The retag
path cannot be checked the same way, because Hindsight hands the validator no payload for
it (`BankWriteContext`), so apps may not retag a note and replace it by retaining it again.

### 5.6 Consent and learner control

A learner has one memory across apps, but consent is per app today. learn-ai#201 checks a
`CHAT_MEMORY` flag, the RFC plans a clear action, and the RFC asks whether "off" in one app
covers notes another app wrote. learn-ai's answer to the race between turning memory off and an
extraction already in flight is a per-learner Redis lock around its own save, because `put` has
no conditional write. Every other writer would need the same lock.

Proposed, enforced by the service rather than by each app:

- One memory record per learner, in the extension's own table keyed on the learner. It holds
  the setting (on or off) and the time of the learner's last clear. It cannot live in the bank
  or the fence table: clear deletes the bank row, and `_raise_fence` prunes expired fence rows
  so a forgotten learner's id does not outlive the fence. Account deletion deletes the record
  with the bank, and reaches it even when there is no bank (§5.9), so no id outlives the
  account. Protecting a forgotten learner from app writes in flight is the fence's job; from
  service writes, which can outlast the fence (§5.7), and from a restore, it is the deletion
  ledger's (§5.13).
- Off refuses writes from every app, service writers included, and stops apps' reads, so apps
  stop injecting notes a learner asked not to be used. Two reads stay allowed: the
  learner-facing view below, so a learner can see and delete what is stored while memory is
  off, and the forget sequence's own operation reads. The validator checks off when a request
  arrives and again when a worker task starts, but a retain that passed those checks could
  still commit after the learner turns memory off. So the final check is in the database, like
  the fence: a `BEFORE INSERT` trigger on the content tables reads the learner's record with a
  shared row lock, and changing the setting or recording a clear takes the exclusive lock, so no
  write commits after off or a clear takes effect.
- Clear runs the forget sequence on the learner's own bank, started with the learner's own
  token from the client that hosts the settings page. Today only the admin client can forget,
  so this is a new, narrow grant. For the hour the fence holds, writes get 409, and apps treat
  that as "skip", not "retry". Clear keeps the learner's memory record and sets its last-clear
  time; only account deletion removes the record.
- Every write carries its event time (§5.5: required, and for an inferred note the time of
  its oldest evidence), and the service refuses a note whose event time is before the
  learner's last clear. That closes the race for every writer without app-side locks,
  including session-less writers that never read first: a retried Open edX task cannot bring
  a cleared observation back, and neither can an inference drawn partly from evidence older
  than the clear. A writer can still lie about the time, so this protects against honest
  races, not against a compromised writer (§5.7 covers that).
- One place where a learner sees what is remembered, with each note's writer, kind and time,
  and deletes single notes whatever app wrote them. mit-learn's dashboard is the natural host.
  This needs a learner-scoped delete across app tags, which the validator does not allow
  today.
- Whether memory is on by default or opt-in is open. The RFC lists it, with a privacy review,
  as blocking before Production.

### 5.7 Writes with no learner session

Open edX grading and data platform jobs hold no Keycloak session, so under the 2026-10-15 rule
they have no token to exchange. An Open edX request does carry a learner session, but it is
the LMS's own session, not a Keycloak token. The 2026-11-19 review suggested an outbox, where
the learner's request records the write while its token is valid and a worker completes it.
That does not help either named writer, because neither ever holds a Keycloak token.

Proposed: build the service grant in `tk-grant-for-services-to-write-per-learner-memory-w-f03a14`,
held tightly, since a leaked writer secret could put text into any learner's memory and from
there into every app's prompts.

- One service-account client per writer and per deployment (each edxapp deployment gets its
  own), its secret held only by that writer.
- Retain only, under the writer's own app tag and document-id prefix, and only for the kinds
  the registry lists for that writer. Writes go through ol-llm's `put`, so they pass the gate
  (§5.4 item 2).
- The learner id comes from an authoritative identity join, never a heuristic match (§5.4
  item 6). A wrong join writes one learner's observations into another learner's memory, and
  the service cannot tell.
- The learner's memory record (§5.6) and the forget fence apply unchanged, so off and clear
  hold against service writes too.
- Service writes fail closed for a deleted learner. An app write needs a token for the
  learner, which a deleted account can no longer get, but a service client gets tokens
  whatever the learner's state. A grading retry queued before an account deletion could land
  after the one-hour fence expires and recreate the bank, and the memory record whose last-clear
  time would have refused its old event went with the account. So the validator refuses a
  service write, and the bank creation it would cause, for any learner in the deletion ledger
  (§5.13), which the account-deletion signal (§5.9) writes before forget runs. The grant does
  not ship before the ledger.
- A per-client write rate limit kept in shared state (Postgres), so it does not multiply as
  the API scales out, and per-client counts on `/metrics`, so a runaway or leaked writer shows
  up.
- A platform operation that deletes every note one app wrote, across every bank, run by the
  platform. Detection alone does not recover from a leaked writer secret: the admin client is
  limited to forgetting whole learners, and no other app can touch the writer's notes. The
  operation runs in order: disable the client in Keycloak and in `hindsight:app_clients`;
  refuse that app's queued tasks when a worker starts them, since worker tasks skip every
  check but the fence and the learner's setting; wait for its processing tasks to drain; then
  delete. Purging first would let retains already queued land afterwards.

How an Open edX user maps to a Keycloak user id is unverified and differs by deployment.
edxapp runs for mitxonline, MITx residential, MITx staging and xPro (one
`edxapp_*_policy.hcl` per deployment in `applications/edxapp`), and how each logs learners in
has not been checked. The Open edX task settles the mapping for each deployment it writes
from.

### 5.8 Hindsight as the memory substrate for agentic workloads

Decided 2026-11-19: Hindsight scales automatically and is planned as the memory substrate for
agentic workloads, not sized for today's writers. That commits us to the following.

Scale. The PoC's throughput was bound by its one API process. Hindsight now runs as a
StatefulSet that an HPA scales on CPU between 2 and 4 pods, with a PDB
(ol-infrastructure#7528). It is a StatefulSet so each pod's worker id (its pod name) survives the
pod being replaced: a worker recovers only the operations held under its own id, so under a
Deployment a replaced pod's in-flight operations would stay in `processing` and a forget of that
learner would time out on them. The Postgres pool is sized so the most pods the HPA allows fit under
the instance's connections. A QA load test past one replica is still to run, and a service SLO
for availability and recall latency belongs with it; none is defined.

Server-side features. Everything that makes Hindsight more than a note store is off:
`LLM_PROVIDER=none`, observations and consolidation off, and reflect, mental models and
directives refused (§5.11). They were turned off to keep every model call in ol-llm. Under the
scoped rule (§5.4 item 1), a use case may turn one on when all of these hold:

1. A row in §5.3 needs it. The likely first candidates are consolidation, which merges many
   performance observations into a knowledge state and records `proof_count` and
   `source_memory_ids`, and a mental model per learner, a maintained summary that keeps a
   load-all reader's prompt bounded as writers grow.
2. Its model calls go to a provider approved for learner content (data-handling policy)
   through the pod's IRSA role, on a Bedrock application inference profile tagged for cost,
   with per-app counts on `/metrics`, the way decision 6 in §5.12 handles embeddings.
3. Its traces go only where learner content may go. Hindsight's LLM spans always carry prompt
   content (PoC, §5.10). `LLM_TRACE_ENABLED` stays false, because `llm_requests` survives a
   bank delete.
4. Forget stays complete. Whatever the feature writes carries the bank id, so the fence trigger
   and the two-phase forget reach it, shown by a case in `scripts/hindsight/test_isolation.py`
   before the feature is enabled.
5. It runs only on the caller's own bank. No feature reads across learners.
6. Its output fits the note contract (§5.5) and passes the content rule (§5.4 item 2). Today
   consolidation does not: in the default combined mode an observation takes the tags of the
   notes it came from (`_resolve_obs_tags_list` in Hindsight's
   `engine/consolidation/consolidator.py`), so a model-merged inference would read as
   `kind:performance-observation` with `source:observed`. It needs its output labelled as
   knowledge state with `source:inferred`, and an evaluation of that output, before it is
   enabled. Background consolidation also runs outside any app's request, so its model calls
   need attribution other than the calling app.

MCP stays off until it sits behind the same tenant extension as the HTTP API, because
Hindsight's MCP endpoint is unauthenticated by default (§5.10). Agents will want it, so it is
an open item (§5.13), not a settled refusal.

Agent principals. An agent acting for a learner uses the learner's exchanged token, as an app
does. Exchanged tokens last 300 s, so a run longer than that needs a way to get a fresh one
without the learner present. That depends on the durable execution engine (§7) and is open.
An agent acting for itself (back-office or staff tooling) uses a service identity and its own
app tag and never writes to a learner's bank. The session-less grant (§5.7) is for named
writers with an identity join, not for an agent that picks a learner from its own reasoning,
where injected input could steer the write into another learner's memory.

Working memory for agent runs is not designed. No planned agent needs it (mbertrand,
2026-11-23), so it waits for a §5.3 row that does. Review of an earlier draft found
constraints that design has to meet; they are kept in §5.13.

The gateway (`llm-gateway-requirements.md`) is still evaluated, at unchanged priority. If one
is adopted, Hindsight's model calls can route through it; nothing here waits on it.

### 5.9 Conversation state

Conversation state holds more learner content than memory will. learn-ai's checkpointer keeps
full prompts and replies (`DjangoCheckpoint` and `DjangoCheckpointWrite` in
`ai_chatbots/models.py`). Its cleanup task deletes anonymous sessions older than
`AI_CHATBOTS_SESSION_EXPIRY_DAYS`, and search-summary sessions with no follow-up after 7 days;
it never deletes an authenticated learner's sessions by age (`delete_stale_sessions` in
`ai_chatbots/tasks.py`, learn-ai 40932de). The expiry is 36,500 days in Production
(`applications/learn_ai/Pulumi.Production.yaml:20`). A learner's sessions go only if their
learn-ai user row is deleted, since `UserChatSession.user` cascades
(`ai_chatbots/models.py`). Whether deleting an account in Keycloak, or through learn-ai's SCIM
endpoint, deletes that row has not been checked.

Proposed: account deletion reaches conversations whether or not the learner ever had a memory
bank. A conversation retention period does not gate memory writers. The long expiry is
deliberate until the data-handling policy sets a shorter one (mbertrand, 2026-11-23), and an
Open edX grading write touches no conversation. The account-deletion signal below does come
before service writers, because the deletion ledger they check (§5.7) is written from it. The deployed forget job finds deleted learners by listing banks
(§5.11), so it would miss a learner who chatted but never had a note written, or whose bank a
clear already removed, and a consent record (§5.6) left without a bank. Deletion is driven
instead by a durable account-deletion signal (Keycloak's deletion of the user, recorded where
every store can act on it) that fans out to Hindsight, to the consent table, and to each app
holding conversations. Each store's completion is recorded against the signal, so a step that
fails is retried from the signal rather than rediscovered from a bank that may already be
gone; the bank listing stays as a reconciliation check. Whether `pydantic-ai-harness` provides
history and compaction, and whether learn-ai keeps its checkpointer, stay open (§5.13).

### 5.10 Backend evaluation (2026-09-15 to 2026-10-29)

This is the record of how the backend was chosen, kept as written apart from updated section
references. Its proposal for categories C and D, three notes per learner stored in learn-ai's
database, was superseded by the decisions in §5.12. It used these lifetime categories:

| | Category | Lifetime | On 2026-09-15 |
| --- | --- | --- | --- |
| A | In-session conversation state | One thread | learn-ai only: LangGraph `AsyncDjangoSaver` writes `DjangoCheckpoint` / `DjangoCheckpointWrite` rows holding full prompts and replies (`checkpointers.py:281,327`) |
| B | Context compaction | One request | learn-ai's `MessageTruncationNode` keeps the last 6 human messages (`api.py:305-384`); mit-learn does tiktoken truncation on a single prompt (`learning_resources/utils.py:807-815`) |
| C | Cross-session recall | Across sessions | None. RFC mitodl/hq#13314 proposes it |
| D | Durable user-scoped facts | Until deleted | None LLM-derived. MIT Learn profile fields are the source of truth in the RFC |
| E | Corpus retrieval (RAG) | Corpus lifetime | mit-learn's Qdrant collections. Out of scope here; it belongs to `tk-policy-scope-of-embeddings-and-mcp-tool-access-i-3d8034` |

Starting conditions, verified 2026-09-15:

- Nothing to migrate. No integration stores user profiles, preferences, or learned facts.
  learn-ai carries a `langmem` dependency and summarization prompts with no node wired to them
  (`chatbots.py:422-427`). The RFC's prototype branch is the only implementation.
- No deletion path. No repo can delete a user's LLM-derived content. Retention and deletion
  belong to the data-handling policy, which is on hold (`llm-usage-policies-spec.md` §3).
- witan is not the substrate. Its only entry points are the CLI and the deployed MCP
  endpoint (agent-kit `mcp/servers/witan/pyproject.toml`; `witan/__init__.py` exports nothing); it has no
  embeddings (`WITAN_EMBED_ENABLED` off by default, no vector column), no per-row ACL, and no
  retention; the omnigraph data tier is ClusterIP-only and exposing it through APISIX was
  rejected in witan's ADR-0005 (agent-kit `mcp/servers/witan/docs/adr/`). Writes serialise per graph, measured p50 33.3 s with 8 concurrent
  writers on a 1,045-row graph. It is agent tooling.
- Infrastructure on hand. Postgres RDS per app, Valkey per app, Qdrant Cloud provisioned
  for mit-learn alone (the in-cluster `qdrant` namespace is empty), OpenSearch, ClickHouse
  (multi-tenant, Opik), S3, and a Glue plus Starburst lakehouse. No graph database runs in
  production. CNPG is local-dev only.
- The RFC's seam. Its prototype built the narrow interface (§5.4 item 7) as a LangGraph
  `BaseStore` adapter (`DjangoMemoryStore`, namespace `("memories", global_id)`, value
  `{"text": …}`), whose deletion guarantee came from a Postgres foreign key and whose search
  was deliberately inert, with no embedding index.

The project owner's stated preference (2026-09-15) is to incorporate
[cognee](https://www.cognee.ai/) for general-purpose memory. Evaluated 2026-09-15 against
cognee 1.5.4 (released 2026-09-04, Apache-2.0, 30.7k stars, active).

What cognee is good at. A knowledge graph built from ingested documents, with 24 search
types (graph completion, triplets, temporal, Cypher, RAG and hybrid completion), a real
multi-tenant model (`User` with `tenant_id`, `Tenant`, `Role`, dataset ACLs) where every API
call takes a user and retrieval can be constrained to one, and one-call per-user deletion
(`forget(everything=True)` for a user's datasets, `memory_only=True` to drop graph nodes and
embeddings while keeping raw files) that reaches the graph, vector, and relational stores.

What it costs us.

| | Finding |
| --- | --- |
| New infrastructure | Postgres-as-graph is explicitly a demo feature in OSS and a licensed product in production (README.md:235). The default graph provider is the embedded `ladybug` file, which is single-writer and a poor fit for multi-replica Kubernetes, so production means running Neo4j or Kuzu. We run no graph database today |
| Our stores | RDS Postgres works (relational plus pgvector) and Valkey is optional. Qdrant, OpenSearch, ClickHouse and the lakehouse are not supported adapters; there is no Qdrant adapter in `databases/vector/` |
| Its model calls | Made in-process through litellm, so they do not pass through this library. Provider, endpoint, and key are configurable (including `llm_provider="custom"` for an OpenAI-compatible gateway route) with per-stage overrides, so routing is solvable. Tracing is not: the `Observer` enum is `NONE / LLMLITE / LANGSMITH`, with no Opik, though it emits OTel spans honouring `OTEL_EXPORTER_OTLP_*`, so Opik would have to be reached by pointing OTLP at it |
| Ingestion cost | The default pipeline runs entity extraction and summarization per chunk, roughly two structured-output calls per chunk plus an embedding per data point. A ten-chunk document is about twenty model calls. Exact token counts unverified |
| Prompt cost | `search` defaults to `top_k=15`, and graph completion returns expanded triplets and chunks: realistically thousands of tokens per request, against the RFC's ~1,100-token budget for three notes |
| Telemetry | Posts to `https://test.prometh.ai` with user and tenant ids, a machine-persistent id, and a hash derived from the LLM API key, unless `TELEMETRY_DISABLED` is set (`shared/utils.py:21,251,362`) |
| Operational | Migrations auto-run on FastAPI startup and on the first `remember()`/`cognify()` call in an SDK process, across relational, graph, and vector stores. Backup and restore are undocumented. The Helm chart is thin (`replicaCount: 1`, no graph database, `appVersion` 1.16.0 against a 1.5.4 release). 173 PyPI releases since 2024, dev versions published out of order, and LLM-generated changelogs that claim no breaking changes: pin exact versions |
| Fit behind the narrow interface | Poor. There is no namespaced key/value get and put. A `put` becomes `add()` plus a `cognify()` run (LLM calls, seconds), and `get` has no equivalent; `search` returns graph-expanded text rather than the value stored. An adapter would be lossy and slow |
| Evidence at our scale | Vendor-published only (Bayer, Knowunity, Wyoming). Their own evaluation report is self-labelled preliminary and concedes the 10M configuration was tuned on the questions it was scored on. Nothing independent at hundreds of memories across tens of thousands of learners |

What it does not do, so these stay ours either way: in-session transcript storage, rolling
summarization of a live chat, token-bounded history, and `ModelMessage` serialization.

Alternatives, for the record. graphiti (Apache-2.0, v0.30.2, 2026-09-08) is the strongest
fully open option and has little cloud gating, but defaults to Neo4j, so it carries the same
new-infrastructure cost. zep's Community Edition was discontinued 2025-04-02 and letta's Python
server is retired ("do not use this repository as a working Letta implementation"); neither is
a candidate. mem0 is active, but whether its OSS tier includes graph memory at all is
unverified and its graph features are gated at a paid tier.

Closer to home. PydanticAI ships first-party memory in a separate 0.x package,
`pydantic-ai-harness` 0.31.0 (2026-09-12): a `Memory` capability with `InMemoryStore`,
`FileStore`, `SqliteMemoryStore` and `PostgresMemoryStore`, a per-run namespace resolver taken
from typed deps and never exposed as a tool argument, plus `compaction` (sliding window,
clear-tool-results, summarizing, tiered) and BM25 `conversation_search`. Search is literal, not
semantic. That covers categories A, B, and the RFC's shape of C on infrastructure we already
run, at 0.x maturity.

Omnigraph. Proposed 2026-09-15 as the storage layer, possibly behind a witan variant or a
separate MCP surface, on the strength of our already running it. Evaluated the same day
against upstream `ModernRelay/omnigraph` (third-party, MIT license, Rust over Lance 11.0.0),
agent-kit, and the deployed stack. It is not viable for learner memory, on four structural
grounds rather than tuning gaps.

- Writes serialise per graph, by design. Upstream's deployment guide states one
  mutation-capable writer per cluster, with read replicas and overlapping writers explicitly
  unsupported; the commit model is a per-manifest compare-and-swap, giving roughly 6 to 7
  commits per second on object storage. Our own measurements agree: p50 33.29 s at 8 concurrent
  writers with throughput _falling_ as writers are added (ol-infrastructure
  `applications/omnigraph/data_tier.py`, the measurements in its header comment), and a QA
  probe at 16 writers returned 0 acknowledged, 16 errored, 8 indeterminate, while 13 writes
  actually landed. Reads are fine on a compacted graph (5 to 11 ms pooled HTTP) but degrade
  with fragmentation: p50 167 ms after 913 sequential inserts, 7.7 ms after `optimize`.
- Per-learner isolation is inexpressible. The partition unit is the graph, boot costs
  about 1.18 s per declared graph with a budget of roughly 110, there are no namespaces, and
  branch creation measured 120 s on production object storage. That forces one shared graph
  with a `learner_id` property. Cedar authority is per-graph and per-branch only, with no
  per-node or per-row scoping, so isolation between learners becomes an application-code
  invariant the store cannot enforce. Identities are static bearer tokens mapped to
  pre-provisioned actor ids; it does not understand JWTs, so a learner can never be a
  principal.
- Erasure has no per-record path. A delete removes the row at head, but the content stays
  readable from any prior commit. Only `omnigraph cleanup` erases; it is destructive,
  direct-storage only (never through the server), cannot be Cedar-gated at all, wants writers
  stopped when our writer is the server, and runs as a weekly job with `--older-than 30d`,
  a 30-day floor. Full erasure also means expiring S3 object versions (the bucket has
  versioning with no noncurrent-version expiry), rebuilding full-text indexes, and breaking
  time-travel and change-feed reads for every other consumer.
- The operational base is thin for learner data. Single replica, `Recreate`, no PVC, state
  in S3; no backups, no cross-region replication, and no documented restore (the team's own
  runbook says reassembling a Lance store from object versions "is not a recovery path anyone
  should be attempting under time pressure"); no metrics endpoint; `/healthz` cannot detect a
  quarantined graph; and nightly `optimize` has wedged a graph four times in fourteen days,
  once for 15 hours.

The access path is also closed today: ol-infrastructure's ADR 0009 keeps omnigraph-server on
the cluster network and witan's ADR-0005(c) explicitly rejected exposing it through APISIX as "a second, policy-unmediated
boundary". An MCP surface does not fix the contract either. Measured tier overhead is about
289 ms per call when idle, rising to roughly 2.46 s under 16 writers, and the tool-call
deadline makes writes indeterminate: in the QA probe the store committed 16 of 16 writes while
15 callers were told their write failed. There is no vendor Python SDK ("coming soon"); what
exists is agent-kit's internal hybrid HTTP-plus-CLI client.

Omnigraph's vector support is genuine (Lance IVF ANN, BM25, and `rrf()` hybrid fusion), but it
is unexercised here: witan runs BM25 only with embeddings disabled, and a Lance analyzer
rebuild once left every `search()` returning `409` for a week.

Hindsight (Vectorize). Evaluated 2026-09-16 against `vectorize-io/hindsight` at HEAD
`4f1b062`, release v0.10.0 (2026-09-14). MIT licensed, genuinely open source, and the
strongest of the three on the criteria that decided the other two.

- No new datastore. Self-hosting needs only PostgreSQL 15+ with pgvector; the graph,
  BM25, vector and temporal search all run inside Postgres. No graph database, no Qdrant, no
  queue. Images on ghcr.io, a Helm chart at v0.10.0 with HPA, PDB and a ServiceMonitor, and
  optional TEI sidecars. Embeddings and reranking default to local in-process models, so the
  full image is about 9 GB; the slim image is about 500 MB with external embedding endpoints.
- Its model calls are redirectable and traceable. Roughly 27 providers are first-class
  config, `HINDSIGHT_API_LLM_BASE_URL` plus per-operation overrides point them at our gateway,
  and `HINDSIGHT_API_LLM_DEFAULT_HEADERS` is documented for operators routing through proxies
  and request-tracing middleware. OpenTelemetry is a first-class dependency (traces default
  off) with Prometheus `/metrics`. There is no Opik integration; Opik over OTLP is plausible
  and unverified. Ingestion costs roughly 5 to 10 LLM calls per conversation (derived from
  defaults, not vendor-published); embeddings stay local by default.
- Deletion is real. One `DELETE /v1/default/banks/{bank_id}` issues actual deletes across
  documents and chunks, attachments, memory units, observation history, entities and their
  links, extension tables, the bank row, and the object-store prefix. Vectors live in those
  rows, so they go too.
- Retrieval fits the budget. `recall` defaults to 4,096 tokens but the cap is a
  per-request parameter, and results over the remaining budget are skipped. For the RFC's
  three-notes shape the better primitive is a mental model, which is a plain database read
  with no retrieval, synthesis or LLM call.
- First-party PydanticAI support: `hindsight-pydantic-ai` 0.4.20 (beta) against
  `pydantic-ai-slim`, exposing retain, recall and reflect as tools. Python client
  `hindsight-client` 0.10.0 is OpenAPI-generated and async.

What we would have to close ourselves, none of it vendor-blocked:

1. `llm_requests` keeps a readable copy of learner content. It stores each call's input and
   output up to 50,000 characters, is enabled by default, and is _not_ deleted by
   `delete_bank`; only an hourly retention sweep clears it, default one day. Set
   `HINDSIGHT_API_LLM_TRACE_ENABLED=false`. `audit_log` is off by default but retains forever
   when enabled.
2. Deletes need fencing against in-flight ingest. Writes auto-create banks
   (`_ensure_bank_exists`), and consolidation reconciles every 300 s, so a queued retain
   landing after a delete silently recreates the learner's bank.
3. Per-learner isolation is not enforced out of the box. Banks are fully isolated and
   retrieval is bank-scoped by path, but in the OSS server the `authorization` header is
   optional, the built-in MCP endpoint is unauthenticated by default, and the bundled API-key
   extension is a single shared key that authenticates the app rather than the learner.
   Enforcement at our scale means writing a custom `TenantExtension`.
4. The LangGraph `BaseStore` adapter was removed in `hindsight-langgraph` 0.2.0; the
   published docs still describe it and are stale. The narrow-interface shim becomes our code, thin but
   ours. Note also that `retain` is not a plain write: it runs asynchronous LLM extraction
   unless `retain_extraction_mode: chunks` is used or notes are stored as mental models.
5. Chart defaults are unsafe: a bundled `ankane/pgvector:latest` with the password
   `hindsight`. Disable it and point at RDS.

Cloud is not an option for learner data: Vectorize hosts all infrastructure in the USA with
OpenAI and Groq as named LLM subprocessors and no published region choice. Self-hosting is
fully featured, so this costs us nothing.

The caution is maturity and concentration, not architecture: the repo was created 2025-10-30,
is at v0.10.0, and one contributor accounts for about 58% of commits. Production references
are unnamed, and the primary benchmark is built, run and hosted by the vendor with its own
product as the subject.

Hindsight PoC results (2026-10-15, `tk-hindsight-poc-self-hosted-per-learner-memory-on--e57a70`).
Run locally against Hindsight 1.0.0 (released 2026-10-13; the v0.10.0 details above predate
it) on the slim image, with pgvector 0.8.1 on Postgres 17 and Ollama for
embeddings. It passed. The shape that works is storage only: ol-llm makes the gate and
extraction calls (§5.4 item 1) and Hindsight stores the notes it is handed, in chunks mode
with observations and consolidation off. Server-side extraction would bypass the library:
Hindsight's provider factory is hard-coded with no pluggable LLM client, and its OTel LLM spans
always carry prompt content with no off switch.

Against the five items above:

1. With `LLM_TRACE_ENABLED=false`, `llm_requests` stayed empty. `STORE_DOCUMENT_TEXT=false`
   too, since the default keeps the raw transcript in `documents.original_text`. Both
   `audit_log_enabled` and `store_document_text` are bank-configurable, so the tenant
   extension allows no per-bank config change.
2. The race is real. With stock delete, an in-flight retain wrote 40 memory units with no bank
   row after the delete returned success, and the bank delete had cascaded away the operation
   rows that would have shown the work in flight. A fence plus a two-phase forget (§5.11) left 0
   rows across 10 delays from 0 to 5 s, with 84 queued worker attempts refused by the fence.
3. Custom extensions enforce isolation (§5.11); the PoC suite passed 55 of 55 against live
   Hindsight and Keycloak 26.7.4. Per-learner Postgres schemas are not viable: 111 migrations
   run per schema at startup and the worker polls every schema. `RequestContext.allowed_bank_ids`
   is never read.
4. The narrow-interface shim is put, get, search, delete and forget over the HTTP API, now the harness
   client in ol-infrastructure `scripts/hindsight/memory_client.py`. put is a retain with
   `document_id=<app>.<key>`, so a second put replaces the first. Gateway routing of LLM
   calls, Opik over OTLP and the per-conversation call count stop applying, because Hindsight
   makes no LLM calls. It still makes embedding calls (§5.11, Server settings).
   The mental-model recommendation above does not carry over either: the deployed design
   refuses mental model create and refresh, which need an LLM.
5. Deployed against RDS (§5.11), not the bundled database. The migrations run
   `CREATE EXTENSION vector` themselves and stop when the role cannot, as on RDS, so the Vault
   role statements create it first. Locally, 111 migrations ran in about 2.5 s on an empty
   database.

Load, at 50,000 banks and 250,000 notes (5,000 written through the API, the rest cloned in SQL):
serial recall p50 75 ms and p95 121 ms, against 82 ms and 300 ms at 5,000 banks, with under 2 ms
of database time per recall. At concurrency 16, p50 773 ms at about 19 recalls/s, bound by the
single Python API process while Postgres sat idle. That suggests throughput scales with API
replicas, which was not measured. `VECTOR_INDEX_MIN_ROWS=10000` is required. The default 0
builds three partial HNSW indexes per bank with a blocking `CREATE INDEX`: 1,144 banks gave
3,452 indexes and seed p50 rose from 2.3 s to 6.3 s, where 10000 left 20 indexes in total. These
are local numbers with Ollama embeddings; they have not been re-measured on RDS or with Bedrock
embeddings.

QA end to end (2026-10-29, `tk-hindsight-qa-retain-and-recall-with-an-exchanged-8c044f`). Run
with `scripts/hindsight/qa_check.py --forget` against the deployed QA service (RDS, Cohere
Embed v4 on Bedrock) and the QA `olapps` realm, with a real learner login through
`ol-mitlearn-client`. 15 of 15 checks passed:

- The session token's `aud` names `ol-learn-ai-client` and `ol-mitlearn-memory-client`. It
  carries a `sid` and no `sub`, since `ol-mitlearn-client` has no `basic` scope.
- Exchanging it as `ol-learn-ai-client` and as `ol-mitlearn-memory-client` gives tokens with
  the same `sub` and the login's `sid`, `azp` set to the exchanging client, and `aud`
  `ol-memory-client`. Neither exchanging client carries `basic`, so that `sub` comes from the
  `sub` mapper on the `ol-memory-audience` scope.
- The un-exchanged session token gets 401. A learn-ai retain lands in `u-<sub>` under document
  id `learn-ai.<key>` with `app:learn-ai` as its only app tag, and recall finds it.
- mit-learn reads the note. Its overwrite and delete of it get 403, and the note is unchanged.
- The admin client's forget removed 1 row and deleted the bank (learn-ai's list then gets 404).
  A learn-ai write after it gets 409 from the fence.

An earlier run in the same session also showed the fence holding the bank: a retain about 13
minutes after the forget got 409. The runs were made from a workstation through a port-forward,
with a token from a direct code exchange rather than one APISIX forwarded to a learn-ai pod,
and they did not measure latency.

Proposal. Split the decision by category rather than picking one backend for all of
memory:

- A and B (in-session state, compaction): library concerns now, on PydanticAI's message
  history (`ModelMessagesTypeAdapter` round-trips exactly, so it is safe to store) plus
  compaction, with `pydantic-ai-harness` evaluated as the implementation.
- C and D (cross-session recall, user-scoped facts): ship the RFC's v1 behind the narrow
  interface. cognee is not the right tool for three short notes: it reintroduces the three
  costs the RFC rejected, adds a graph database, and overshoots the token budget. (Amended
  on 2026-10-01: the RFC's three-notes shape stands, its storage in learn-ai's database does
  not. Superseded on 2026-11-19 by §5.1 to §5.3.)
- For the richer case (hundreds of memories per learner, relationships, semantic recall),
  Hindsight leads on evidence and cognee is the fallback. Hindsight needs no datastore we do
  not already run, its model calls are redirectable to our gateway by supported configuration,
  and it deletes for real. cognee's PoC gates stay on file, but its graph-database requirement
  and in-process litellm calls make it the weaker of the two unless the Hindsight PoC fails.
  Neither is adopted without a PoC that clears the items listed against it here. (Hindsight
  cleared its PoC on 2026-10-15 and was adopted, §5.12.)
- Omnigraph is not a candidate for learner memory, for the reasons above. Erasure and
  per-learner isolation are the binding constraints, and neither is an engineering gap against
  a known design. It remains the right store for what it does today, which is team-shared agent
  memory where every principal is a staff member and nothing is a learner's to delete.

### 5.11 The deployed service

As built by ol-infrastructure #6423, #6424, #6492 and #7028.

Identity. An app calls with a token from Keycloak standard token exchange (RFC 8693) of the
learner's session token, requesting the `ol-memory-audience` scope. Verified on Keycloak 26.7.4
(our pinned version): the result has `sub` set to the Keycloak user id, the same in every app
and the value both apps store as `global_id`, so §5.4 item 6 holds; `azp` set to the exchanging
client; `aud` set to `ol-memory-client` alone; the user's `sid`; and a 300 s lifetime (the olapps
realm has no lifespan override). `KeycloakTenantExtension` verifies the signature against JWKS,
the issuer, audience and expiry, maps `azp` to an app name through the stack's
`hindsight:app_clients`, and takes the learner from `sub`, so no header can point an app at
another learner. A token with a `client_id` claim or no `sid` is a service account and never
reaches a learner bank, except through the admin client's forget sequence (Forget, below).
Keycloak itself refuses an exchange that does not request the audience
scope ("Requested audience not available"), one from a client without standard token exchange
enabled, and one of a token whose `azp` and `aud` do not name the requesting client ("Client is
not within the token audience"). The olapps app clients predate Keycloak's `basic` scope, so
their tokens carry no `sub`; the audience scope adds a `sub` mapper, which puts it on memory
tokens only. Exchange is not the only way to get such a token: an app's own login can request
the optional audience scope, and the service cannot tell the two apart. Both take the app
client's secret, and neither reaches past the token's own learner.

Which client each app exchanges as. APISIX 3.19.0's OIDC plugin can forward the session access
token upstream as `X-Access-Token`, replacing a client-supplied one. ol-infrastructure's
`OLApisixOIDCConfig` turns that off unless a route opts in with `set_access_token_header`, as
learn-ai's routes do. Both of learn-ai's OIDC resources log learners in through `ol-mitlearn-client`
(Vault `secret-operations/sso/mitlearn`); the `/ai/*` routes also share mit-learn's session
cookie, while the legacy host keeps its own. Every token either app receives therefore has `azp`
`ol-mitlearn-client`, and `azp` cannot tell them apart. That client cannot be a memory identity
either: mit-learn, learn-ai, mitxonline, ol-analytics-api and jupyterhub all read its secret, so
any of them could write as mit-learn. Each app exchanges with a client only it holds:

- learn-ai as `ol-learn-ai-client` (Vault `secret-operations/sso/learn-ai`, already in
  learn-ai's policy).
- mit-learn as `ol-mitlearn-memory-client`, which has no login flow and only exchanges (Vault
  `secret-operations/sso/mitlearn-memory`). Its profile notes are removed (§5.1), so mit-learn
  writes nothing until a use case in §5.3 gives it something to write. The client stays, but
  the mit-learn stack no longer delivers its secret, the `OL_LLM_MEMORY_*` settings or the
  forwarded `X-Access-Token`, and mit-learn's Vault policy no longer grants the path; a use
  case that writes restores them.

`ol-mitlearn-client`'s default scopes name both clients as audiences of its tokens, which is what
lets them exchange. The Canvas bot routes use key-auth and carry no learner token, so they cannot
write learner memory.

Sharing. A learner's bank is `u-<sub>`, and every app reads all of it. Every app write carries
exactly the tag `app:<name>` (Hindsight's write tag scope refuses anything else), its document
ids must start with `<app>.`, and Hindsight refuses one app changing or deleting another app's
note with a 403. The prefix stops one app taking a key another app will write. Apps may retain,
retag and delete their own notes and nothing else. Editing memory units is refused because
Memory Defense screens only retain, so an edit would store its text unredacted; an app replaces
a note by retaining it again. Config changes, export, statistics, reflect, mental models,
directives and other whole-bank operations are refused. Another learner's bank answers 404,
not 403, so banks cannot be probed.

General memory. `g-<name>` banks, readable by every app and written only with a
client-credentials token carrying the `ol-memory-general` scope. The grant is honored only on a
service-account token, so a learner token never writes general memory, and the grant never
reaches a learner bank. No client holds the scope yet.

Forget. Only `ol-memory-admin-client` deletes a learner's memory. It uses client credentials and
names the learner in `x-ol-learner`, and the validator limits it to the forget sequence. The
sequence has two phases because deleting a bank cascades away its operation rows, the only
record of work in flight. Clearing the bank's memories raises a fence (one hour, in
`ol_memory_bank_fence`) and keeps the bank row; pending operations are cancelled and processing
ones drained; then the bank is deleted. While fenced, the validator refuses bank creation, worker
retries, and every write except an app deleting its own notes. The validator checks a worker task only
when it starts, so a `BEFORE INSERT` trigger on every content table with a `bank_id` also
refuses inserts into a fenced bank, whatever the writer. It was added after a retain whose
embeddings timed out inserted 24 notes 45 s after its learner's bank was deleted. The harness
(`scripts/hindsight/test_isolation.py`) passed 84 of 84 on a fresh database on 2026-10-17,
including a forget racing an async retain.

The forget is platform-owned (decided 2026-11-13): no app holds the admin client, because a
leaked admin secret can wipe any learner's memory and recovery is a whole-database restore.
A scheduled job (`applications/hindsight/forget_job.py` and
`scripts/forget_deleted_learners.py`, #7028) lists learner banks from the database, looks each
learner up in Keycloak, and forgets those whose account is gone. Its Vault role reads the admin
client, a Keycloak lookup client, and a database login that can select only `banks.bank_id`, so
the job never reads a note. A run that would forget more than `hindsight:forget_cap` learners
(25 in Production) forgets none and fails.

Server settings. `LLM_PROVIDER=none`, `RETAIN_EXTRACTION_MODE=chunks`, observations and
auto-consolidation off, `LLM_TRACE_ENABLED=false`, `STORE_DOCUMENT_TEXT=false`,
`VECTOR_INDEX_MIN_ROWS=10000`, MCP off, and the file upload API off with attachments refused
(attachment bytes sit in a table with no `bank_id`, out of the trigger's reach). Hindsight makes
no LLM calls, so extraction stays in ol-llm under §5.4 item 1. It does embed every note and every
recall query itself, calling Bedrock through LiteLLM in-process with the pod's IRSA role
(decision 6). Before storage, a retain's content, context, metadata keys and values, and entity text
are redacted with the built-in secret and card screen plus email and phone patterns. Document
ids, entity types and timestamps are not, so a document-id key must not carry learner content.
Names, problem text and answers are not pattern-matchable and stay the ol-llm gate's job (§5.4
item 2).

Where it runs. Hindsight `1.3.1-slim` (`HINDSIGHT_VERSION` in `src/bridge/lib/versions.py`) on
the applications EKS cluster, cluster-internal at `hindsight.hindsight.svc.cluster.local` with
no APISIX route, one API replica, and RDS Postgres 18 (the `OLPostgresDBConfig` default in
`components/aws/database.py`, which the stack does not override) with Vault dynamic
credentials. Hindsight reads `DATABASE_URL` once, so rotation restarts the
pod. QA came up on 2026-10-20 and Production on 2026-10-21. The Keycloak change was applied in
QA by 2026-10-20 and in Production on 2026-10-22: the Production deploy gate that carried the
memory resources was consumed that day, and the next Production preview (2026-10-23) shows none
of them pending. Not yet exercised: a QA retain and recall with a learn-ai token exchanged from
a forwarded session.

### 5.12 Decisions

Decided by the project owner:

1. 2026-10-01: the category split in §5.10 is adopted. A and B are library concerns on
   PydanticAI's message history. C and D sit behind the narrow interface. Hindsight's PoC runs
   first for the richer case and cognee is the fallback, tried only if Hindsight fails its PoC.
2. 2026-10-01: memory is a shared platform service. It is not stored in, deployed with, or
   coupled to learn-ai or any other application: one memory service across apps, reached
   through the library's interface, which is a client of that service. Consequences recorded
   then: the RFC's `DjangoMemoryStore` in learn-ai's database is not the supported path
   (`tk-bring-rfc-13314-s-learner-memory-onto-the-shared-853c25`); a backend that is a service
   in its own right is favored over a library store; tenancy has to be designed rather than
   inherited from an app's tables; one call to the shared service removes a learner's memory
   for every app; and memory is keyed on the platform user id from the authenticated identity.
3. 2026-10-15: Hindsight is the backend, used for storage and search only (§5.10, PoC results).
   A learner has one memory, shared by every app, and every app call on a learner's memory is
   authorized by a token derived from the learner's own session.
4. 2026-10-16: the service is deployed from ol-infrastructure (`applications/hindsight`), QA
   first. General memory that belongs to no learner is allowed under a separate grant. (§5.2
   narrows what it is for, since the examples given then have a system of record.)
5. 2026-10-21: embeddings are Cohere Embed v4 on Bedrock (`bedrock/cohere.embed-v4:0`, 1536
   dimensions), called with the pod's IRSA role. The requirements are multilingual input and a
   long support window. The first deployment's in-cluster bge-base-en-v1.5 is English-only and
   truncates past 512 tokens, and Azure text-embedding-3 retires on 2028-02-09. Learner content
   already goes to OpenAI, so a hosted embedding provider needs no separate approval.
6. 2026-11-09: Hindsight's own embedding calls stay outside ol-llm and are measured instead of
   routed through the library. Every retained note and every recall query still goes to
   Bedrock from Hindsight's in-process LiteLLM client.
   - Dollars: Hindsight invokes a Bedrock application inference profile per environment,
     copied from `cohere.embed-v4:0` and tagged `Application: hindsight`, through
     `EMBEDDINGS_LITELLM_SDK_MODEL_ID`. LiteLLM still takes `bedrock/cohere.embed-v4:0` to
     shape the request, so stored vectors don't change. Cost Explorer splits by that tag only
     once `Application` is an active cost allocation tag in the payer account, which the
     linked account cannot check.
   - Per-app counts: a model call extension, `ol_memory_ext.model_calls.EmbeddingMeter`, adds
     to `ol_memory_embedding_calls_total`, `ol_memory_embedding_texts_total` and
     `ol_memory_embedding_estimated_input_tokens_total` on Hindsight's `/metrics`, labelled
     `app`, `operation`, `model` and `success`. Tokens are characters / 4: Hindsight's
     LiteLLM SDK embeddings backend never reports provider input tokens, so a call's
     `input_tokens` is 0 whatever LiteLLM returns. No text, bank, learner or document id is
     recorded.
   - The app on a retain is the document id's `<app>.` prefix. On a recall it is the app the
     validator passed for the request. That relies on Hindsight awaiting `validate_recall`
     inline before it embeds the query, and the embedding (run under `asyncio.gather`)
     inheriting the request's context, which holds in the 1.2.0 source
     (`memory_engine.py` ~9496 and ~9945). Only the QA `/metrics` check will confirm it.
     Otherwise the app is `unknown`.
   - Not covered: no §4 attribution beyond the app (no `use_case`, no user), no Opik trace,
     and no budget count.
   - Gated per stack by `hindsight:embeddings_metering`: on in QA, off in Production until QA
     shows the profile and the counters working.
7. 2026-11-13: the forget is platform-owned. No app holds the admin client; a scheduled job
   forgets learners whose Keycloak account is gone (§5.11).
8. 2026-11-19, after a review of this part:
   - Learner context with a system of record is read from its source, not copied into memory.
     mit-learn stops writing profile notes (§5.1).
   - Learner memory is the learner's interactions across the system, including Open edX
     writing performance observations that build a knowledge profile (§5.1, §5.3).
   - Problem text and answers are never stored; observations derived from performance are, so
     bots such as the tutor can personalize instruction (§5.4 item 2).
   - Hindsight scales automatically and is planned as the substrate for agentic workloads
     (§5.8).
   - The rule that every call site goes through ol-llm covers code we own. Model calls inside a
     third-party service are allowed, with the visibility §5.8 requires. The gateway is still
     evaluated, at unchanged priority.
9. 2026-11-23, from mbertrand's review of the 2026-11-19 revision:
   - The tutor may write derived performance observations if problems and solutions reliably
     stay out of its notes, after a design of its own (§5.3, §5.13).
   - Agent working memory waits for an agent that needs it (§5.8).
   - A conversation retention period does not gate memory writers. learn-ai's long expiry
     stands until the data-handling policy sets a shorter one (§5.9).

### 5.13 Open, with owners

What §5.12 records is decided. Everything else in §5.4 to §5.9 (the gate placement, the
derivation trace rule, and all of §5.5 to §5.8 marked "proposed") stays a proposal until the
owner decides it. Each open item names where it is tracked.

1. The note contract: the kind registry in ol-llm, the new `Note` fields and kind filters, and
   the validator checks in `ol_memory_ext` (§5.5). No task yet.
2. The gate (deterministic checks on every write, the model check per kind), its evaluation
   cases, and the note rendering helper in ol-llm (§5.4 items 2 and 3), plus content off for derivation calls (§5.4 item 4). Item 2 of
   `tk-bring-rfc-13314-s-learner-memory-onto-the-shared-853c25` covers the gate; nothing
   covers rendering or the derivation trace setting yet.
3. Consent enforced by the service: the per-learner record, off stopping reads and writes,
   the database trigger that makes off and clear hold at commit, learner-started clear, the
   event-time check against the last clear, and the learner-facing view (§5.6). Whether memory is on by default or opt-in needs a privacy review. No task yet.
4. The session-less write grant, with the limits in §5.7, including the platform operation
   that deletes every note one app wrote
   (`tk-grant-for-services-to-write-per-learner-memory-w-f03a14`).
5. Whether performance observations are education records under institutional policy (§5.4
   item 2), for the owners of the data-handling policy
   (`tk-policy-data-handling-and-retention-for-prompts-c-76830f`).
6. A design for learn-ai's tutor writing derived performance observations (§5.3). Problem
   text and answers appear in tutor chats, so the design shows how problems and solutions stay
   out of the tutor's notes, and whether the shared gate is enough for that or the tutor needs
   more. mbertrand allowed tutor writes on that condition on 2026-11-23. On
   `tk-learn-ai-read-and-write-learner-memory-through-o-fd3d0a`.
7. How an Open edX user maps to a Keycloak user id in each deployment (§5.7), on
   `tk-open-edx-writes-learner-performance-observations-efd73d`.
8. Autoscaling, the API and worker split, and a service SLO (§5.8), on
   `tk-autoscale-the-hindsight-memory-service-and-size--7222ae`.
9. Agent principals: fresh learner tokens for runs longer than 300 s (§5.8). Tied to the
   durable execution evaluation (`tk-evaluate-dbos-and-temporal-for-durable-agent-wor-819e78`).
   Agent working memory, deferred until an agent needs it (§5.8), has to meet what review of
   an earlier draft found. A run id a caller names is a selector, not an authorization, so
   working notes need a read rule bound to the writing app and run. Working notes kept in a
   learner's bank need a cleanup for crashed runs that crosses every bank, one more platform
   principal. An autonomous run's own bank is reached by neither forget nor clear, so it holds
   no learner content until that is designed. No task yet.
10. Conversation retention and per-learner deletion in learn-ai, and a durable
    account-deletion signal that reaches conversations and consent records whether or not a
    bank exists (§5.9). Retention waits on the data-handling policy
    (`llm-usage-policies-spec.md` §3); no task covers learn-ai's per-learner delete yet.
    Retention and learn-ai's per-learner delete do not gate memory writers; the signal gates
    service writers through the deletion ledger (item 13).
11. Whether `pydantic-ai-harness` (0.x) implements history and compaction for A and B
    (`tk-evaluate-pydantic-ai-harness-for-in-session-stat-926e93`). Where history lives is
    answered by §5.9: in the app's own database, as conversation state.
12. Whether learn-ai keeps its custom Django LangGraph checkpointer or moves to the official
    `PostgresSaver` (3.1.2), which adds `delete_thread`, `delete_for_runs`, `copy_thread` and
    `prune` at the cost of living outside Django migrations.
13. A restore resurrects forgotten learners. In the PoC, `hindsight-admin` restore brought back
    a learner forgotten after the backup, and an RDS snapshot restore would do the same. Forget
    needs a permanent deletion ledger replayed after any restore, which does not exist. No task
    yet. The ledger also has to cover the per-learner consent record (§5.6), which account
    deletion removes with the bank. A clear keeps the record, since its last-clear time is what
    refuses older notes. The validator checks the ledger on every service write (§5.7), so the
    session-less grant waits on it.
14. Hindsight fixes the vector column to the model's dimension once a bank holds data, so
    changing the embedding model means re-embedding every bank through export and import,
    which is untested (`tk-test-hindsight-export-import-re-embedding-before-1f636a`).
15. APISIX's `access_token_expires_leeway` defaults to 0, so it can forward a token with about
    1 s left and the exchange then fails. learn-ai's route sets 60 s
    (`FORWARDED_ACCESS_TOKEN_EXPIRES_LEEWAY_SECONDS`, `applications/learn_ai/definition.py:361`);
    any other app that exchanges a forwarded token needs the same before it writes.
16. Retention for memory notes. Each kind gets a retention in the registry (§5.5); without one,
    performance observations accumulate for every graded problem and a load-all reader's
    prompt grows without bound. Nothing sets one yet; ties to the data-handling policy.
17. Trace content outside forget and clear. Notes rendered into prompts, and derivation inputs
    if content is on, stay in Opik after a learner is forgotten (§5.4 items 4 and 5). Opik
    retention for these traces belongs to the data-handling policy
    (`tk-policy-data-handling-and-retention-for-prompts-c-76830f`).
18. Turning on Hindsight's server-side features: the first one needs a §5.3 row and must meet
    the six conditions in §5.8; consolidation fails the sixth today. Whether Hindsight's pod
    exports OTel spans anywhere (cluster-wide injection was not checked) decides condition 3.
19. MCP for agents, behind the tenant extension (§5.8). No task yet.
20. What general memory is for (§5.2), and which of the data platform's records, if any, are
    memory rather than context (§5.3). Decided when a use case or the data platform's work
    starts.

## 6. Call contract

The §3 decision turned into the library's API: how a call site declares itself, how the
timeout and retry values resolve, where retries and fallback happen, how output is structured,
and what the caller gets back. §6.9 holds the type stubs the implementation follows.

### 6.1 What the SDKs do by default

Measured 2026-10-01 with pydantic-ai-slim 2.52.0 against a local mock that either never
responds or returns a fixed status, calling `pydantic_ai.direct.model_request` with
`ModelSettings(timeout=1)` and default provider construction.

| Provider | HTTP attempts on a hang, 429, or 503 | A hang surfaces as | On a 400 |
| --- | --- | --- | --- |
| OpenAI (openai 3.22.1) | 3 | `ModelAPIError` from `openai.APITimeoutError` | 1 attempt, `ModelHTTPError` |
| Anthropic (anthropic 1.11.0) | 3 | `ModelAPIError` from `anthropic.APITimeoutError` | 1 attempt, `ModelHTTPError` |
| Bedrock (boto3 1.43.107) | 5 | `ModelAPIError` from `botocore.exceptions.ReadTimeoutError`, after 12.7 s for a 1 s read timeout | 1 attempt, `ModelHTTPError` |
| Google (google-genai 2.26.0) | 1 | raw `httpx2.ReadTimeout` | 1 attempt, `ModelHTTPError` |
| Mistral (mistralai 3.0.0) | 1 | raw `httpx2.ReadTimeout` | 1 attempt, `ModelHTTPError` |

Three consequences for the contract:

- Left alone, a 300 s batch timeout on Bedrock is five attempts and more than 25 minutes
  before the caller sees an error, and any retry the library adds multiplies that.
- `FallbackModel`'s default `fallback_on=(ModelAPIError,)` does not catch a Google or Mistral
  timeout, so those would skip fallback entirely.
- Bedrock still ignores `ModelSettings.timeout` in 2.52.0 (`models/bedrock.py` never reads
  it). Its timeout comes only from the boto3 client's `read_timeout` and `connect_timeout`.

429 and 5xx responses map to `ModelHTTPError` with `status_code` and a parsed `retry_after` on
all five providers.

### 6.2 Declaring a use case and resolving its policy

Every call site names a `UseCase`, declared once as a module-level constant. It carries the
§4 attribution fields the call site owns (`app`, `name`), the profile (`request` or `batch`),
the model, and any policy defaults that differ from the profile's.

The three policy settings resolve in the §3.2 order, later wins:

1. the profile default (request: 60 s, 2 retries, 10 s; batch: 300 s, 5 retries, 300 s);
2. a value set on the `UseCase`, which requires `policy_reason`; building a model from a use
   case that overrides a setting without a reason raises `ValueError`;
3. `OL_LLM_<PROFILE>_<SETTING>`, with `<PROFILE>` one of `REQUEST` or `BATCH`;
4. `OL_LLM_<USE_CASE>_<SETTING>`, with the use case name upper-cased and every character
   outside `A-Z0-9` replaced by `_` (`course-translation` reads
   `OL_LLM_COURSE_TRANSLATION_TIMEOUT_SECONDS`).

`<SETTING>` is `TIMEOUT_SECONDS`, `MAX_RETRIES`, or `MAX_BACKOFF_SECONDS`. A use case may not
be named `request` or `batch`. An environment value that does not parse raises `ValueError`
when the model is built, not on first use. The resolved values go on the root trace as
`opik.metadata.policy_timeout_seconds`, `policy_max_retries`, and `policy_max_backoff_seconds`.

What the numbers mean:

- `TIMEOUT_SECONDS` bounds one attempt. On a streamed response it bounds the gap between
  chunks, not the whole stream: a mock stream of six chunks 0.6 s apart completed in 3.6 s
  under `timeout=1`, and a stall after two chunks raised `ModelAPIError` 1 s later (measured
  on the OpenAI model class only).
- Worst-case wall clock for one call is `(MAX_RETRIES + 1) × TIMEOUT_SECONDS` plus backoff:
  190 s on the request profile and 3,300 s on the batch profile at the defaults, and that
  again for each fallback model. Celery time limits, the arq `job_timeout`, and Dagster op
  timeouts have to sit above it. The course-translation Celery limit is 29 minutes soft
  (`settings/common.py:62-67`), which is below one batch-profile call's worst case, so that
  use case needs a lower retry count or timeout when it adopts.

### 6.3 Model construction and the single retry layer

`build_model(use_case)` returns a PydanticAI `Model`. It is the only supported way to get one,
and it does three things.

It turns every SDK's own retries off. For Bedrock that means passing its own boto3 client,
which is also where the timeout goes; `BedrockProvider(aws_read_timeout=,
aws_connect_timeout=)` in §3.2 sets the same two botocore values but cannot disable
retries:

| Provider | Timeout applied as | SDK retries disabled by |
| --- | --- | --- |
| OpenAI, Azure OpenAI | `ModelSettings.timeout` on each request | `AsyncOpenAI(max_retries=0)` or `AsyncAzureOpenAI(max_retries=0)`, passed as `openai_client` |
| Anthropic | `ModelSettings.timeout` | `AsyncAnthropic(max_retries=0)`, passed as `anthropic_client` |
| Bedrock | botocore `Config(read_timeout=, connect_timeout=)`, both from the policy timeout | `Config(retries={"total_max_attempts": 1})` on a client passed as `bedrock_client` |
| Google (Gemini API and Vertex) | `ModelSettings.timeout` (a float; `httpx.Timeout` raises `UserError`) | nothing to disable, one attempt by default |
| Mistral | `ModelSettings.timeout` | nothing to disable, one attempt by default |

It wraps the provider model in a `WrapperModel` subclass that owns the retry loop. The wrapper
sets `timeout` on every request from the resolved policy, overriding whatever the caller
passed, so a model the library built cannot make a request without one. It classifies failures
by type and status:

| Raised underneath | Class | Library error | Retry | Fall back |
| --- | --- | --- | --- | --- |
| `ModelHTTPError` 429 | rate limited | `LLMRateLimited` (carries `retry_after`) | yes | yes |
| `ModelHTTPError` 408, 500, 502, 503, 504, 529 | provider unavailable | `LLMUnavailable` | yes | yes |
| `ModelHTTPError` 424 with `in_stream` set | provider unavailable | `LLMUnavailable` | yes | yes |
| `ModelAPIError` that is not `ModelHTTPError`; `TimeoutException`, `NetworkError`, and `RemoteProtocolError` from `httpx` or `httpx2` | provider unavailable | `LLMUnavailable` | yes | yes |
| `ModelHTTPError`, any other status; any other `httpx` or `httpx2` `TransportError` | rejected | `LLMRejected` (carries `status_code`, `None` for a transport error) | no | no |

The retry rows are the §3.2 statuses, an in-stream 424, and the transport errors that mean no
answer came back. PydanticAI 2.59 gives Bedrock's in-stream `modelStreamErrorException` status
424 and sets `in_stream`, and Bedrock says to retry it; before 2.59 it arrived as a
`ModelAPIError` with no status. Bedrock's 424 before a stream opens is a `ModelErrorException`,
which it gives no retry advice for, so it is rejected like any other status; it carries the
model's own status as `originalStatusCode`, which the library keeps as
`LLMRejected.original_status_code` for the batch helpers (§6.7). Like every retry
row, an in-stream 424 is retried only when it is the stream's first event (the library reads
Bedrock's first event while the stream can still be retried); after the first event it reaches
the caller unretried (§6.4).
Everything else is rejected, which closes the table so nothing is unclassified. A permanent
failure (a 501 or 505, `UnsupportedProtocol` from a bad base URL, `LocalProtocolError`,
`ProxyError`) then costs one attempt, not the full retry budget on every model in the
chain, and opens the batch circuit at once (§6.7).

The split by transport error type reaches only Google and Mistral, which raise raw `httpx2`
exceptions (§6.1). The OpenAI and Anthropic SDKs wrap every transport failure in
`APIConnectionError` (`openai/_base_client.py:1183`, `anthropic/_base_client.py:1317`) and
PydanticAI turns that into `ModelAPIError` (`models/openai.py:243-244`,
`models/anthropic.py:410-411`), so on those a bad URL scheme is retried like a dropped
connection. The wrapper does not inspect `__cause__` to tell them apart.

Backoff is exponential with jitter, starting at 0.5 s. On the request profile
`MAX_BACKOFF_SECONDS` is a total across the call, and a `Retry-After` longer than what is left
of it ends the call at once with `LLMRateLimited`, so the caller can tell the user or
reschedule instead of holding a request open. On the batch profile it caps each wait, and a
longer `Retry-After` waits the cap and tries again.

Because the wrapper sits at the `Model` level it covers Bedrock, which an HTTP-transport
retry (`pydantic_ai.retries`) cannot, and it applies equally to agents and to
`pydantic_ai.direct`.

A scratch implementation of this wrapper, run against the same mock, made exactly three
attempts on a hang, a 429, and a 503 for all five providers, one attempt on a 400, and raised
the library error with the PydanticAI exception as `__cause__`. Streams retried while opening
and not after. The library keeps that mock as a test, one case per provider, because the
attempt count depends on SDK defaults that can change in any release.

### 6.4 Fallback

A use case with `fallback_models` gets
`FallbackModel(wrapped_primary, *wrapped_fallbacks, fallback_on=(LLMRateLimited, LLMUnavailable))`.
Each model in the chain is wrapped separately and runs its own retries first, so fallback
starts only after the primary's retry budget is spent. Measured on the scratch wrapper: a 503
from both models made six attempts and raised `FallbackExceptionGroup`, and a 400 from the
primary made one attempt and raised `LLMRejected` without trying the fallback.

- When every model fails, the entry points raise the primary model's error, with the
  `FallbackExceptionGroup` as `__cause__`.
- When a fallback model answers, the result is marked degraded with reason `fallback_model`
  (§6.7), and `LLMResult.model` names the model that answered.
- Streams fall back until their first event (`FallbackModel.request_stream`,
  `models/fallback.py:349-365` in 2.59.0). A failure after the first event reaches the
  caller as the class its error maps to: a throttle as `LLMRateLimited`, a stream error or a
  dropped connection as `LLMUnavailable`.
- A model whose gateway route already falls back takes no `fallback_models`. The model catalog
  (`tk-policy-model-catalog-and-lifecycle-ba2fc7`) records which routes do, and
  `build_model` raises `ValueError` for a use case that sets both. A primary the catalog does
  not list is not checked.

### 6.5 Structured output

- A call that needs structure declares an `output_type`. Parsing model text with regular
  expressions or sentinel markers in application code is not a supported pattern.
- `ToolOutput` is the default. It is PydanticAI's own default mode
  (`default_structured_output_mode` is `tool`) for the OpenAI, Anthropic, Google, Mistral, and
  Bedrock models checked.
- `NativeOutput` is used where the use case asks for it and the model profile has
  `supports_json_schema_output` set. It is unset for `mistral-large-latest`, and asking for it
  there raises `ValueError` at build time.
- `PromptedOutput` is allowed only when the use case passes it explicitly, for a model with
  neither tools nor native output.
- Free text is `output_type=str`.
- Validation failures retry on the same model (§3.2 rule 3). `UseCase.output_retries` sets
  `Agent(retries={"output": n})`, default 1, which is PydanticAI's default. When they are
  spent the caller gets `LLMInvalidOutput`.
- A streamed run is the exception. PydanticAI's `run_stream` keeps the first output that
  matches the output type, so invalid output raises `LLMInvalidOutput` with no retry. A retry
  would stream a second answer after chunks of the discarded one, which the caller may
  already have shown. Decided 2026-10-20 (mitodl/ol-llm#11).

### 6.6 Entry points

Both paths share the model factory, policy, attribution, tracing, and errors.

- Agent path: `build_agent(use_case, ...)` returns a PydanticAI `Agent` over the wrapped
  model. `run`, `run_sync`, and `run_stream` execute it and return `LLMResult`.
- Single-call path: `complete` and `complete_sync` take a use case and a prompt or message
  list and return `LLMResult`, with no agent for the caller to build. Structured output and
  its validation retries behave as in §6.5. Whether the implementation uses
  `pydantic_ai.direct` or a tool-less agent internally is not part of the contract;
  `direct.model_request` has no output validation, so structured output needs the latter.
- The `_sync` variants exist for Celery tasks and Dagster assets.
- Streaming is for the request profile. `run_stream` is an async context manager yielding an
  object with `stream_text()`, `stream_output()`, and `result()`; `result()` is available
  once the stream is consumed and carries the same markers as a non-streamed call. Invalid
  output is not retried (§6.5).
- Call sites that are not built on PydanticAI (learn-ai's LangGraph bots) take the numbers
  from `resolve_policy(use_case)` and apply them to their own client. The retry wrapper and
  typed errors apply only to models the library builds.
  - They also run the catalog checks `build_model` runs, with `check_chat_model(use_case)`,
    when they build the client. It raises `ValueError` for a model id not in `provider:model`
    form, a retired id, an id the catalog lists with kind `embedding`, or fallbacks behind a
    route that falls back on its own. An unlisted or deprecated id, a fallback's included, logs
    the warning once per use case per process (again if the use case falls out of the
    library's bounded use case cache), and a rejected use case raises every time. It returns the `model_status` tags
    (`model_status:uncataloged`, `model_status:deprecated`), which are empty for a listed,
    allowed model.
  - `traced_chat(use_case, user_prompt, attribution=..., metadata=..., graph=...)` is a
    context manager around one chat turn. It runs `check_chat_model`, so a rejected use case
    raises on entry, and opens the root trace with the §4 fields and the `model_status` tags,
    or a span under the caller's trace when one is active. It yields a handle whose
    `callbacks` the caller passes to the LangChain run, empty when tracing is off, and whose
    `record(reply)` sets the call's output. The catalog check runs either way. The client must call the use case's model; a fallback it tries is still
    named, and priced, as that model. The caller's exceptions pass through unchanged, and
    inputs, outputs, and error messages are recorded only when `include_content` is on. Runs
    still open when the block exits end `cut_off`, not failed.
- Embeddings: `embed` and `embed_sync` take a use case and texts and return the vectors with
  the model id, dimension, and usage. They need the `pydantic-ai` extra plus the provider's
  extra. A call site built on LangChain or LangGraph keeps its own embedding client instead and
  wraps each provider request in `traced_embedding(use_case, texts, attribution=...)`, a
  context manager in the base package.
  - It opens the root trace with the §4 fields, or a span under the caller's trace when one is
    active, and records a span for the request under the use case's catalog id. The client
    must call that same model.
  - It runs the catalog checks `embed` runs for an embedding model: a retired id raises, an
    unlisted or deprecated id logs the warning and takes the `model_status` tag.
  - It yields a handle on which the caller reports the input token count from the response. On
    a cache hit the caller reports zero, since litellm fills in usage for cached items. Each
    request gets its own wrap, so a hedged call records every request it sent.
  - It lets the caller's exceptions through unchanged. The texts are recorded only when
    `include_content` is on, and the vectors never are, as with `embed`.
  - Whether Opik prices an embedding span from its model and usage is not verified.

### 6.7 Errors and degraded results

The entry points raise only `LLMError` subclasses for model failures, each with the original
exception as `__cause__` and with `use_case`, `model`, and `retryable` set.

| Library error | From |
| --- | --- |
| `LLMRateLimited`, `LLMUnavailable`, `LLMRejected` | the retry wrapper (§6.3) |
| `LLMContentFiltered` | `ContentFilterError` |
| `LLMInvalidOutput` | `UnexpectedModelBehavior` once output retries are spent (at once for a stream), including a response cut off at the token limit |
| `LLMBudgetExceeded` | `UsageLimitExceeded` |

`ContentFilterError` subclasses `UnexpectedModelBehavior`, so it is matched first. By default
PydanticAI raises it only when a filtered response has no usable content
(`_agent_graph.py:2212-2225`); agents the library builds carry the `RaiseContentFilterError`
capability so a filtered response with partial text is an error too.

Request-time surfaces map the error class to their own user-facing text. Provider messages
stay on the exception and the trace and are never shown to users.

`LLMResult.degraded` is true, with one or more reasons, when the output came from a fallback
model (`fallback_model`), was rendered from the embedded prompt default because Opik was
unreachable (`embedded_prompt`), or is knowingly incomplete (`partial_output`, e.g.
translation segments left in the source language). The same values go on the trace as
`opik.metadata.degraded` and `opik.metadata.degraded_reason` (§4.1).

The library sets the first two. `partial_output` comes from the call site, through the
`postprocess` argument of `run`, `run_stream`, and `complete`: a callable that takes the
validated output and returns a `PostProcessed` holding the output to return and any degraded
reasons. It runs inside the root trace (for a stream, in `result()`), so the result and the
trace are marked together. `LLMResult` is frozen and the trace is closed once the entry point
returns, so a check done after the call cannot mark either. `postprocess` keeps the output
type, and an exception it raises reaches the caller unchanged.

For the batch helpers (§3.2 rule 7): `LLMRejected` with a 400, 413, or 422 rejects one row's
input (too long, malformed, or refused by a provider's input moderation that answers with a
400) and is a failure of that row only, not retried under the same key (a hash of the row's
input, the prompt name and template, and the use case's primary model). A Bedrock
`ModelErrorException` (424 before a stream opens) whose `originalStatusCode` is 400, 413, or
422 is the same rejection of that row's input; any other or missing original code leaves it
with the other `LLMRejected` below, and every such 424 is logged with its
`originalStatusCode` and `resourceName` (decided 2026-11-18, mitodl/ol-llm#89). Ten row
rejections with no accepted request between them open the circuit, because then the request itself is wrong (e.g.
a parameter the model no longer takes). Any other `LLMRejected` (401, 403, 404, other
statuses, or a transport error with no status) opens the circuit at once. `LLMRateLimited` and
`LLMUnavailable` count toward a separate threshold of three in a row, and `LLMInvalidOutput`,
`LLMContentFiltered`, and `LLMBudgetExceeded` are failures of that row only; an input filter
that PydanticAI raises as `ContentFilterError` (Azure's) is `LLMContentFiltered`, a row
failure that resets both counts below rather than adding to one. The counts belong to one
batch call (or to a breaker the caller passes to several) and take rows in the order they
finish, across workers. A success or a row's own failure shows the provider accepted the
request and resets both counts. A rate limit or an outage says nothing about the request, so
it leaves the rejection count alone (400s alternating with 503s still reach ten); a row
rejection resets the transient count. Once the circuit is open, rows still in flight do not
clear the rejection run, and those rejected for their input join it. When a run of row
rejections opens the circuit, or every row a batch attempted was rejected for its input (a
batch shorter than the threshold), the batch report lists those rows: each was persisted as
not to retry, and a fixed request parameter does not change the key, so the caller clears
their skip marks once the request is fixed. Decided 2026-10-20: one oversized or filtered row
stopped the whole batch when every rejection opened the circuit.

### 6.8 Usage limits

Every run gets a `UsageLimits`. `request_limit` keeps PydanticAI's default of 50 model
requests per run unless the use case sets it. `cost_limit` is a per-run dollar ceiling. It stays
unset in phase one: the budgets decision (2026-10-01, `llm-usage-policies-spec.md` §1) is
alerts only until the spend baseline exists. PydanticAI prices a run from `genai-prices` and only warns
(`CostNotFoundWarning`) when it has no price for the model, so a `cost_limit` on an unpriced
model enforces nothing. The library's test suite checks that every catalog model has a price;
a model the catalog does not list (`llm-usage-policies-spec.md` §2.2) may have none.

### 6.9 Type stubs

`ol_llm/__init__.pyi`. Checked with `mypy --strict` against pydantic-ai-slim 2.52.0 together
with a sample batch caller and a sample streaming caller.

```python
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar, overload

from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.usage import RunUsage

OutputT = TypeVar("OutputT")
DepsT = TypeVar("DepsT")

Profile = Literal["request", "batch"]
DegradedReason = Literal["fallback_model", "embedded_prompt", "partial_output"]


@dataclass(frozen=True, kw_only=True)
class CallPolicy:
    timeout_seconds: float
    max_retries: int
    max_backoff_seconds: float


@dataclass(frozen=True, kw_only=True)
class UseCase:
    app: str
    name: str
    profile: Profile
    model: str
    fallback_models: Sequence[str] = ()
    timeout_seconds: float | None = None
    max_retries: int | None = None
    max_backoff_seconds: float | None = None
    policy_reason: str | None = None
    output_retries: int = 1
    request_limit: int | None = 50
    cost_limit: Decimal | None = None


@dataclass(frozen=True, kw_only=True)
class Attribution:
    user_id: str | None = None
    thread_id: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class PostProcessed(Generic[OutputT]):
    output: OutputT
    degraded_reasons: tuple[DegradedReason, ...] = ()


@dataclass(frozen=True, kw_only=True)
class LLMResult(Generic[OutputT]):
    output: OutputT
    model: str
    usage: RunUsage
    degraded: bool
    degraded_reasons: tuple[DegradedReason, ...]
    prompt_name: str | None
    prompt_version: str | None
    new_messages: Sequence[ModelMessage]


class LLMError(Exception):
    use_case: str
    model: str
    retryable: bool


class LLMRateLimited(LLMError):
    retry_after: float | None


class LLMUnavailable(LLMError): ...


class LLMRejected(LLMError):
    status_code: int | None
    original_status_code: int | None  # a Bedrock 424's originalStatusCode (§6.3)


class LLMContentFiltered(LLMError): ...


class LLMInvalidOutput(LLMError): ...


class LLMBudgetExceeded(LLMError): ...


def resolve_policy(use_case: UseCase) -> CallPolicy: ...
def build_model(use_case: UseCase) -> Model: ...
@overload
def build_agent(
    use_case: UseCase,
    *,
    output_type: OutputSpec[OutputT] = ...,
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    toolsets: Sequence[Any] | None = None,
    capabilities: Sequence[Any] | None = None,
) -> Agent[None, OutputT]: ...
@overload
def build_agent(
    use_case: UseCase,
    *,
    deps_type: type[DepsT],
    output_type: OutputSpec[OutputT] = ...,
    instructions: str | None = None,
    tools: Sequence[Any] = (),
    toolsets: Sequence[Any] | None = None,
    capabilities: Sequence[Any] | None = None,
) -> Agent[DepsT, OutputT]: ...


async def run(
    agent: Agent[DepsT, OutputT],
    user_prompt: str | None = None,
    *,
    deps: DepsT = ...,
    attribution: Attribution = ...,
    message_history: Sequence[ModelMessage] | None = None,
    postprocess: Callable[[OutputT], PostProcessed[OutputT]] | None = None,
) -> LLMResult[OutputT]: ...


# run_sync has the signature of run without `async`.


class LLMStream(Generic[OutputT]):
    def stream_text(self, *, delta: bool = True) -> AsyncIterator[str]: ...
    def stream_output(self) -> AsyncIterator[OutputT]: ...
    async def result(self) -> LLMResult[OutputT]: ...


def run_stream(
    agent: Agent[DepsT, OutputT],
    user_prompt: str | None = None,
    *,
    deps: DepsT = ...,
    attribution: Attribution = ...,
    message_history: Sequence[ModelMessage] | None = None,
    postprocess: Callable[[OutputT], PostProcessed[OutputT]] | None = None,
) -> AbstractAsyncContextManager[LLMStream[OutputT]]: ...


async def complete(
    use_case: UseCase,
    messages: Sequence[ModelMessage] | str,
    *,
    output_type: OutputSpec[OutputT] = ...,
    instructions: str | None = None,
    attribution: Attribution = ...,
    postprocess: Callable[[OutputT], PostProcessed[OutputT]] | None = None,
) -> LLMResult[OutputT]: ...


# complete_sync has the signature of complete without `async`.
```

`Attribution` holds the per-call §4 fields. `app` and `use_case` come from the `UseCase`,
`environment` from deployment configuration, `model` and `provider` from the model that
answered, and the prompt fields from the prompt helper, whose signature belongs to
`tk-decide-prompt-overrides-cache-behavior-fallback--5e7c55`.

### 6.10 Not verified

- Azure OpenAI was not probed separately. It uses the same OpenAI SDK client, so the
  `max_retries=0` setting is expected to behave as measured for OpenAI.
- Vertex was probed through `GoogleProvider` with an API key, not through
  `GoogleCloudProvider`.
- The stream timeout semantics were measured on the OpenAI model class only.
- The stubs type-check; nothing behind `build_agent`, `run`, or `complete` exists yet. The
  retry wrapper is the only part with a working scratch implementation.
- The scratch wrapper was run against a hang, a 429, a 503, and a 400. The rejected rows for
  other 5xx statuses and for non-retryable transport errors (§6.3) were not run.

## 7. Durable execution for agent workflows

Added 2026-10-01 at the project owner's direction: the platform should look toward supporting
persistent workflows for agentic use cases, through DBOS or Temporal. Nothing here is
decided. This part records the starting facts and what the evaluation has to answer.

### 7.1 What exists

- No integration can resume an agent run that died partway. learn-ai's LangGraph checkpointer
  persists conversation state between turns, not a run in flight. Batch pipelines get their
  resumability from the orchestrator: Dagster checkpoints in ol-data-platform, Celery retries
  in mit-learn and the translation plugins.
- Neither engine is deployed as a platform service. The only Temporal in ol-infrastructure is
  the one Airbyte bundles for itself (`applications/airbyte/`). DBOS appears nowhere.
- PydanticAI 2.52.0 ships wrappers for both: `pydantic_ai.durable_exec.temporal.TemporalAgent`
  (extra `temporal`, `temporalio>=1.27.0`) and `pydantic_ai.durable_exec.dbos.DBOSAgent` (extra
  `dbos`, `dbos>=2.10.0`). Each wraps an ordinary `Agent` and runs model requests and tool
  calls as the engine's units: Temporal activities, configured by `activity_config` and
  `model_activity_config` with a `retry_policy` and a default `start_to_close_timeout` of
  60 s; DBOS steps, configured by `model_step_config` with `retries_allowed` and
  `max_attempts`. A Prefect wrapper exists too.

### 7.2 What it means for the rest of this spec

- A third retry layer appears. The engine retries a failed activity or step on its own, on
  top of the library's wrapper (§6.3) and under any fallback chain. The one-retry-layer rule
  has to be restated for durable runs: either the engine's retries are off for model steps
  and the wrapper retries inside the step, or the reverse.
- Temporal's default activity timeout (60 s) is the request profile's timeout and far below
  the batch profile's 300 s, so the activity config has to be derived from the resolved
  `CallPolicy`.
- `TemporalAgent` needs model instances registered up front (`models=`), and inside a
  workflow only registered instances or names are valid. `build_model`'s wrapped models have
  to be registrable that way.
- `build_model` returning a plain `Model` and `build_agent` a plain `Agent` (§6.9) is what
  lets either wrapper be applied. The library core keeps that shape, so durable execution
  can be added without changing call sites that do not need it.
- The workflow id is the natural `run_id` in the attribution schema (§4.1), and a resumed run
  has to land in the same Opik trace or thread as the run it continues. Whether the
  `@opik.track` root trace survives a resume in another process is not known.

### 7.3 What the evaluation has to answer

1. Which use cases need it. No current integration is a long-running agent; the candidates
   are future ones (multi-step tutoring or authoring agents, anything that waits on a person).
2. Operating cost. Temporal is a server to run: several services and a database of its own.
   DBOS is a library that checkpoints into Postgres, which every app already has. Both
   statements are from the projects' own descriptions and were not verified here.
3. Fit with the runtimes we have: Django with Celery, Dagster, FastAPI with arq.
4. Whether a run survives a pod restart mid-tool-call and resumes without repeating a
   completed model request, with the §3 error contract intact.
5. Waiting on a human (approval, a learner's reply) for hours or days.
6. Tracing continuity in Opik across a resume.
7. Whether the engine, if it is a service, is shared across apps the way memory is (§5.11).
   §5.8 depends on the answer for agents that run longer than a learner's exchanged token.

Out of scope until that evaluation reports: adding `temporal` or `dbos` extras to `ol-llm`.

## 8. LLMOps backend portability

Decided 2026-11-12 by the project owner. Epic
`tk-llmops-backend-portability-ol-llm-interfaces-and-801aca`.

Opik stays the platform's LLMOps backend (§2.3), but the market for tracing, prompt
registries and evaluation is moving fast, and the platform should not be locked to one
vendor. So ol-llm's public interfaces, and every file ol-llm has app repositories commit, are
defined in ol-llm's terms, with Opik as one backend behind them. Memory already works this
way: the backend is chosen by name (`hindsight`, `in-memory`, or an entry point in
`ol_llm.memory_backends`) and call sites do not change when it does (§5.4 item 7). Replacing Opik
should then mean writing one adapter, importing the exports the repositories already hold,
and a generated rewrite of each app's version ids (principle 3), not code changes in every
app.

### 8.1 Where the coupling is

Read on 2026-11-12 at ol-llm `4237559`, ol-data-platform `e8c77daeb`, learn-ai `99a5fe2`,
mit-learn `5390a0d4e` and gwarek `9adef88`.

- Inside ol-llm, the Opik SDK is imported by `evaluation.py` (10 imports), `gate.py` (8),
  `tracing.py` (7), `traces.py` (7), `prompts.py` (6), `langchain.py` (5), and `testing.py`,
  `runs.py` and `pointers.py` (1 each). Evaluation is the deepest: metrics subclass Opik's
  `BaseMetric`, and runs, datasets and experiments are Opik objects.
- Opik shows in ol-llm's public API: `ManagedPrompt.source` is `"opik"` or `"embedded"`,
  `ManagedPrompt.opik_prompt` carries the SDK's prompt object for the trace link, and
  `get_prompt` and the prompt-creation helper take `project_name=`, documented as the app's
  Opik project. `gate.py` documents the gate declaration's `app` the same way.
- Apps: learn-ai (since learn-ai#157), mit-learn and gwarek import no Opik outside tests.
  ol-data-platform does in `ml/resources/opik_auth.py` (the Prompt Library for prompts not
  yet on ol-llm), `ml/lib/summarize_gate.py`, and ol-orchestrate-lib's
  `embeddings/evaluation.py`, and `ml/lib/summarize.py` checks `prompt.source == "opik"`.
- Committed files: the gate declaration (TOML) and golden datasets (JSON) are already in
  ol-llm's schemas. The pointer file names its namespace `project`, Opik's word, where the gate
  declaration and `UseCase` say `app`. ol-llm 0.0.12 exports each prompt as `<name>.json`
  with ol-llm's fields (`name`, `project`, `version`, `type`, `template_hash`, and `template` or
  `messages`); only `project` and the meaning of `version` are Opik's. No app has committed
  one yet (ol-data-platform#3348, the first, is held in draft for §8.3).

### 8.2 Principles

1. Apps import `ol_llm` only. A feature an app needs from the backend is added to ol-llm's
   interface first.
2. Committed files use ol-llm's schemas. They are the durable record of what production runs
   and the import source for a future backend.
3. One concept, our name. Opik environments, Langfuse labels and MLflow aliases are the same
   thing, a mutable pointer to a version, and ol-llm calls it a label; the namespace is the
   app. Versions are opaque strings as the backend names them, so pointer files and exports
   hold backend-specific version ids. `template_hash`, ol-llm's SHA-256 of the template, is
   the backend-neutral identity: moving to another backend imports each export as a version
   there and rewrites the version ids in pointer files and exports, matched by hash. That
   rewrite is generated, one pull request per app, and the command that does it is written
   when a move happens (principle 6). The move imports each prompt's full version history,
   not only the pointed versions, so earlier versions exist in the new backend. Reverting a
   pointer change made before the move would restore an old backend's id, so rollback to a
   version from before the move is a forward pointer change naming that version's new id,
   found by its `template_hash` (lifecycle spec §2.3 item 5, amended).
4. ol-llm renders templates itself, so the embedded default and a fetched version render
   through the same code whatever the backend. `mustache` means placeholder substitution
   only, no sections, partials or escaping, with exactly the matching rules of Opik's
   implementation so versions already in Opik render as they do today: placeholders match
   `\{\{([^{}]*?)\}\}` and the name is stripped, so `{{ name }}` equals `{{name}}`, and a
   third brace is left as literal text (opik `api_objects/prompt/text/prompt_template.py`).
   MLflow's registry uses the same double-brace placeholders. `jinja2` stays supported and is
   documented as not portable.
5. Tracing is OpenTelemetry first. Call sites use ol-llm's trace API; a backend is an exporter
   plus whatever mapping it needs. The OTel GenAI conventions are not yet stable (the
   specification moved to its own repository, open-telemetry/semantic-conventions-genai,
   created 2026-05-05, with no tagged release as of 2026-11-12), so attribute names live in one
   module.
6. One real adapter per seam, plus the file or in-memory backend that tests use. No adapters
   or migration tooling for backends we do not run.

What stays backend-specific on purpose, configured in this repository rather than in apps:
online scoring rules, access control (Keycloak, the bearer route), retention, and the UI.

### 8.3 Seams

1. Prompt export and API, `tk-ol-llm-export-prompts-as-readable-text-frontmatt-27b388`.
   - `ol-llm-prompts export` writes `<exports>/<name>.prompt.yaml` with the same fields 0.0.12
     writes, `project` renamed `app`: `name`, `app`, `version`, `type` (the template engine,
     `mustache` or `jinja2`), `template_hash`, and either `template` (a text prompt) or
     `messages` (a chat prompt, any content). The pointer file's `project` becomes `app`.
   - The public prompt API loses its Opik names: `ManagedPrompt.source` becomes `"registry"`
     or `"embedded"`, `ManagedPrompt.opik_prompt` becomes an opaque backend reference, and
     `project_name=` becomes `app=` on `get_prompt` and the creation helper.
     ol-data-platform's `summarize.py` and its test change in the same pull request that
     takes the release.
   - Why YAML: a standard serializer round-trips the text exactly and reads well in a pull
     request diff. Dumped with literal blocks preferred and read back with `safe_load`,
     PyYAML reproduced each of these exactly on 2026-11-12: the feedback-summary v4 text,
     lines with trailing spaces, a string ending in 1,900 spaces, trailing blank lines, a
     leading indent, tabs and Unicode, and a chat message list. Where a literal block cannot
     hold a string exactly it switches to a quoted style, so no trailing whitespace reaches
     the file for a hook to strip. One character does not survive a literal block (U+0085,
     NEL, with `allow_unicode=True`), so `export` checks each string's literal form reads back
     exactly and writes any that do not in the double-quoted, escaped style, which PyYAML
     round-trips for U+0085, U+2028 and a byte-order mark alike. It verifies
     `safe_load(dump(x)) == x` before writing and fails only if that still differs, so no
     prompt text is unexportable.
   - Why not TOML: `tomli-w` either escapes the whole template onto one line (its default),
     which reads no better than JSON, or, with `multiline_strings=True`, writes trailing
     spaces raw where a whitespace hook would strip them.
   - Why not a prompt file format: each brings its own renderer. Prompty (YAML frontmatter, a
     markdown body with role markers, Jinja2 by default), Dotprompt (Handlebars) and
     Humanloop's `.prompt` (JSX-like tags) would each render differently from the fetched
     version, and would move the lock-in rather than remove it. The registries define no
     repository format: Opik's CLI exports JSON or CSV with version history, for moving
     between instances; Langfuse sends a webhook or a `repository_dispatch` for each version
     and leaves the commit to a server you host (its example writes JSON); we found none
     documented for MLflow's registry.
   - PyYAML becomes a base dependency of ol-llm. Slimmed installs do not install it today:
     their lock records it only through litellm and huggingface-hub, and the slimming
     overrides drop litellm, which is the only way huggingface-hub is reached.
2. Prompt registry, `tk-ol-llm-prompt-registry-interface-with-an-opik-ad-4700e7`. An interface
   to fetch a version by label or by version, read which version a label is on, move a label,
   and create a version, with the backend chosen by name like memory. Opik implements all of it
   with today's code, including registering an environment before labeling. The file backend
   reads committed exports and implements only the reads: fetch by version and by the
   production label, which are the pointed versions. Moving a label or creating a version
   raises. It replaces the reader `load_default` uses today rather than adding a second one.
   A fetch reports `source="registry"` whatever the backend, the file backend included, and
   only the cold-start fallback to the embedded default reports `"embedded"` and is marked
   degraded.
   Rendering moves into ol-llm (principle 4). The runtime policy of the lifecycle spec (§3:
   fetch by label, the 300 s cache whose warm entries keep serving when a refresh fails, the
   2 s cold-start deadline, the embedded fallback) moves above the interface into ol-llm, so
   every backend gets it; the Opik SDK's own prompt cache stops being what provides it.
3. Tracing, `tk-ol-llm-tracing-as-opentelemetry-first-with-the-l-aee37d`. The root trace and
   the §4 attribution become OTel spans and attributes (`gen_ai.*` where defined, an `ol.`
   namespace for the rest), exported over OTLP to destinations configured by name. Opik is the
   first. A named destination with no instance configured is left out rather than defaulted,
   so Opik with neither `OPIK_URL_OVERRIDE` nor `OPIK_API_KEY` set sends nothing to Comet
   (§2.2). Tempo becomes possible
   as a second destination, which is the fix
   `tk-ol-llm-the-library-s-model-spans-reach-opik-only-63c31a` needs. §4.1 records that Opik's
   OTLP mapping has no rule for the trace environment field, so the work starts by listing
   which of Opik's native trace fields OTLP reaches; anything the Opik backend still needs
   from the SDK stays inside that backend.
4. Evaluation, `tk-ol-llm-evaluation-behind-an-interface-metrics-as-905e52`. Metrics become
   plain scoring functions returning a name, value and reason, wrapped into Opik's `BaseMetric`
   by the adapter (lifecycle spec §5.1 item 8, amended). Experiment runs and feedback scores
   sit behind an interface with Opik first. Golden datasets keep the lifecycle spec's
   arrangement (§5.1 items 3 and 6): curated in the backend, with the gate declaration
   pinning the dataset name and version, which the adapter resolves in the backend. A gate may
   also declare a repository file (`dataset.file`, as ol-data-platform's does) that it seeds
   into the backend before each run, adding only new items, and it checks that the pinned
   version holds those items. Whether each pinned dataset version is also exported to the
   repository, as prompts are, is open (§8.4).
   The gate declaration format does not change.

Order: seam 1 lands before ol-data-platform#3348 merges, because #3348 is the first app to
commit an export and a pointer file. Seams 2 to 4 follow this section's review. Each seam
blocks the open tasks that would otherwise build on the Opik-specific shape it replaces, e.g.
the drift report and the httpx2 move wait for seam 2, and learn-ai's port of its evaluation to
Opik metrics waits for seam 4.

### 8.4 Not decided

- Whether ol-data-platform's remaining Prompt Library use (`opik_auth.py`, for the courseware
  and categorization prompts) moves onto the registry interface or onto pointer files.
- Which second backend, if any, to prove the seams against beyond the file and in-memory ones.
- Whether pinned golden dataset versions are exported to the repository the way prompts are.
  Without that, a dataset curated in the backend after its seed exists only in the backend,
  and a move would have to copy it from there (seam 4).

Sources for the market survey: [Prompty](https://github.com/Microsoft/prompty/),
[Dotprompt](https://pypi.org/project/dotpromptz/),
[Humanloop .prompt files](https://humanloop.com/docs/prompt-file-format),
[Langfuse GitHub integration](https://langfuse.com/docs/prompt-management/features/github-integration),
[MLflow Prompt Registry](https://mlflow.org/docs/latest/genai/prompt-registry/),
[OTel GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai).
