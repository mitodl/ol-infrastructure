"""Hindsight extensions for the Open Learning shared memory service.

Runs inside the Hindsight API image, not against this project's environment: the
stack mounts this package from a ConfigMap and selects each class with a
``HINDSIGHT_API_<KIND>_EXTENSION`` setting (see ../__main__.py).

``KeycloakTenantExtension``
    Apps call with a learner token scoped to the memory service's audience,
    normally obtained by Keycloak standard token exchange (RFC 8693) from the
    learner's own session token. The extension verifies it (JWKS signature,
    issuer, audience, expiry), maps ``azp`` to the app, and takes the learner
    from ``sub``, so an app can only act for a learner whose session it holds.
    Minting such a token takes the app client's secret, whether by exchange or
    by requesting the audience scope in the app's own login; the service cannot
    tell the two apart.

    Two grants use client credentials instead. A token carrying the general
    scope writes general memory (facts about the product, courses and so on, in
    ``g-<name>`` banks) and can never reach a learner's bank. The platform admin
    client names the learner in ``x-ol-learner``, for the forget path run on
    account deletion. App and learner go on the RequestContext in the two fields
    the engine carries into worker tasks (``tenant_id`` and ``api_key_id``).

``LearnerBankValidator``
    Confines a learner caller to the learner's own bank (``u-<keycloak sub>``).
    The bank is shared: every app reads all of it. Every write is a note under
    the note contract (spec §5.5): tags ``app:<name>`` for the writing app,
    ``kind:<kind>`` for a kind the registry (``note_kinds.json``) lists for that
    app and bank, ``source:<the kind's source>`` and, for a kind that takes one,
    ``course:<course key>``; the document id ``<app>.<kind>[.<subject>]``,
    with a subject the registry allows for the kind; and an explicit event
    time. Only items carrying an app's tag can be deleted by it, and a note is
    replaced only by one with a later or equal event. General banks are
    readable by every app and writable only under the general grant, on the
    same terms. Apps may retain their own notes and delete them, and nothing
    else. A note is replaced by retaining it again, not edited or retagged:
    memory unit edits would skip Memory Defense, which screens only retain, and
    a retag carries no payload for the validator to check. Config changes,
    server-side LLM features, knowledge pages, directives and the other bank
    operations are refused. The admin client is limited to the forget sequence,
    and a deleted bank is fenced so nothing can recreate it until in-flight work
    has drained.

``OLMemoryDefense``
    The built-in sensitive-data screen, plus email addresses and phone numbers.

``model_calls.EmbeddingMeter``
    Counts embedding calls per app on the /metrics endpoint, without their
    content (see model_calls.py).

``log_redaction.RetainInputRedactor``
    Not an extension point: a logging filter installed on import that drops the
    note preview from the API's retain error log (see log_redaction.py).

Config (lowercased, prefix stripped by the loader):
    HINDSIGHT_API_TENANT_ISSUER, _AUDIENCE, _JWKS_URL, _CLIENTS
    ("client_id=app,..."), _ADMIN_CLIENTS ("client_id,..."), _GENERAL_SCOPE
    (default "ol-memory-general"), _SCHEMA (default "public").
    HINDSIGHT_API_OPERATION_VALIDATOR_DATABASE_URL, _FENCE_SECONDS (default 3600),
    _KINDS_FILE (default the ``note_kinds.json`` beside this file; the local
    harness points it at a registry that adds ol-llm's conformance kinds).
"""

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import asyncpg
import jwt
from hindsight_api.extensions.builtin.memory_defense_regex import (
    MemoryDefenseRegexExtension,
)
from hindsight_api.extensions.memory_defense import (
    DefenseAction,
    DefenseDecision,
    apply_redaction,
)
from hindsight_api.extensions.operation_validator import (
    BankListScope,
    BankReadContext,
    BankReadOperation,
    BankWriteContext,
    BankWriteOperation,
    CreateBankContext,
    MemoryUpdateContext,
    MentalModelGetContext,
    MentalModelRefreshContext,
    OperationValidatorExtension,
    PrecheckContext,
    PrecheckOperation,
    RecallContext,
    ReflectContext,
    RetainContext,
    TagScopeContext,
    ValidationResult,
)
from hindsight_api.extensions.tenant import (
    AuthenticationError,
    Tenant,
    TenantContext,
    TenantExtension,
)
from hindsight_api.models import RequestContext

from .log_redaction import install as install_log_redaction

logger = logging.getLogger(__name__)

# The API process imports this package to load the extensions, so the retain
# error log loses its content preview before any request is served.
install_log_redaction()

LEARNER_HEADER = "x-ol-learner"
BANK_PREFIX = "u-"
ADMIN_APP = "platform-admin"
# api_key_id of a general-grant caller. Not UUID-shaped, so it never names a
# learner bank.
GENERAL_PRINCIPAL = "general"
DEFAULT_GENERAL_SCOPE = "ol-memory-general"
# The learner id is the Keycloak user id (sub), a UUID shared by every app, so
# one learner has one bank whichever app writes. Bank ids are VARCHAR(64).
LEARNER_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
GENERAL_BANK_RE = re.compile(r"^g-[a-z0-9][a-z0-9-]{0,61}$")
DEFAULT_FENCE_SECONDS = 3600
JWKS_CACHE_SECONDS = 600

# The note kind registry, a JSON copy of ol-llm's python/src/ol_llm/memory/kinds.toml
# made with ``load_note_kinds().to_json()`` (spec §5.5). Refresh it whenever kinds.toml
# changes, in the same release as the ol-llm version that writes the new kinds: the
# validator refuses any kind it does not list.
DEFAULT_KINDS_FILE = Path(__file__).with_name("note_kinds.json")
# The patterns ol-llm builds notes from (kinds.py and interface.py there). Tags and
# document ids are not redacted, so each part comes from a closed set or a pattern
# with no room for free text.
NOTE_SUBJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
COURSE_KEY_RE = re.compile(
    r"course-v1:[A-Za-z0-9_.-]+\+[A-Za-z0-9_.-]+\+[A-Za-z0-9_.-]+"
)
# The write tag scope's course pattern: fnmatch has no repetition, so the full
# pattern above is checked per item in validate_retain.
COURSE_TAG_PATTERN = "course:course-v1:*+*+*"
NOTE_TAG_NAMESPACES = ("app", "kind", "source", "course")

BankScope = Literal["learner", "general"]


@dataclass(frozen=True)
class NoteKind:
    """One registry entry: who may write a kind, where, and what it carries."""

    name: str
    source: str
    apps: frozenset[str]
    scope: BankScope
    course: bool
    max_chars: int
    # The subjects a note may name: a closed set, or any slug when open. A kind
    # with neither takes no subject.
    subjects: frozenset[str]
    open_subjects: bool

    def subject_allowed(self, subject: str | None) -> bool:
        """Whether a note of this kind may carry ``subject`` (None for none).

        No subject is always allowed: it is the kind's one general note, e.g. a
        bot instruction for every bot.
        """
        if subject is None:
            return True
        if self.open_subjects:
            return NOTE_SUBJECT_RE.fullmatch(subject) is not None
        return subject in self.subjects


def load_note_kinds(path: Path) -> dict[str, NoteKind]:
    """Read the registry ol-llm's ``NoteKinds.to_json`` writes.

    :param path: the JSON file.
    :returns: the kinds by name.
    :rtype: dict[str, NoteKind]
    """
    raw: Mapping[str, Mapping[str, Any]] = json.loads(path.read_text())["kinds"]
    return {
        name: NoteKind(
            name=name,
            source=fields["source"],
            apps=frozenset(fields["apps"]),
            scope=fields["scope"],
            course=fields["course"],
            max_chars=fields["max_chars"],
            subjects=frozenset(fields["subjects"]),
            open_subjects=fields["open_subjects"],
        )
        for name, fields in raw.items()
    }


def _bank_scope(bank_id: str) -> BankScope:
    return "learner" if bank_id.startswith(BANK_PREFIX) else "general"


# How far past the server's clock a note's event time may be, as in ol-llm
# (MAX_CLOCK_SKEW in ol_llm/memory/service.py). A later one is refused: since an
# older event never replaces a note, a far-future one would freeze the note.
MAX_CLOCK_SKEW = timedelta(minutes=1)


def _event_time(item: Mapping[str, Any]) -> datetime | None:
    """Return a retain item's timezone-aware event time, or None without one.

    The API turns ``timestamp`` into ``event_date``: absent when omitted (the
    engine then stamps the retain time), None for ``"unset"``, and a datetime
    otherwise (``MemoryItem`` and the content dict in api/http.py). A queued
    retain's worker sees the ISO string the operation row stored.
    """
    value = item.get("event_date")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value


# The app whose retain or recall the validator last passed in this context. The
# engine embeds after validating, in the same task or one started from it, so
# EmbeddingMeter reads it there; a recall has no document id to name the app.
caller_app: ContextVar[str | None] = ContextVar("ol_memory_caller_app", default=None)

# The bank writes an app or general-grant caller may make, beyond retain: its
# own notes, removed. Everything else (memory unit edits, document retags,
# knowledge pages and folders, directives, mental models, webhooks, config,
# imports, consolidation) is refused. Memory Defense screens only retain, so a
# unit edit would store its text unredacted. A retag (UPDATE_DOCUMENT) carries no
# payload in BankWriteContext, so the validator could not hold the new tags to
# the note contract, and the write scope alone cannot require an app tag. An app
# replaces a note by retaining it again. A delete stays allowed while the bank is
# fenced.
_APP_WRITES = {BankWriteOperation.DELETE_DOCUMENT}
_FENCE_EXEMPT_WRITES = {BankWriteOperation.DELETE_DOCUMENT}

# What the forget sequence needs to see: the bank's operations, to drain them.
_ADMIN_READS = {
    BankReadOperation.LIST_OPERATIONS,
    BankReadOperation.GET_OPERATION_STATUS,
}

_PRECHECK_WRITES = {PrecheckOperation.RETAIN}
# Server-side LLM features. The deployment runs with no LLM provider, so the
# engine refuses them too, but only after a mental model row exists and with a
# 500. Refusing here happens before anything is read or written.
#
# And the file retain route, which the deployment turns off
# (ENABLE_FILE_UPLOAD_API=false): its async path never calls validate_retain
# (submit_async_file_retain in engine/memory_engine.py), so its notes would skip
# the note contract.
_PRECHECK_REFUSED = {
    PrecheckOperation.DRY_RUN_EXTRACT,
    PrecheckOperation.FILES_RETAIN,
    PrecheckOperation.MENTAL_MODEL_CREATE,
    PrecheckOperation.MENTAL_MODEL_REFRESH,
    PrecheckOperation.REFLECT,
}

# The fence table, and a trigger that refuses any insert into a fenced bank.
#
# The validator checks a worker task once, when it starts, so the hooks alone
# cannot stop a task that was already running when the fence went up. Hindsight
# also lets some of a retain's concurrent sub-batches keep writing after the task
# itself has failed and been rescheduled: in the harness, a retain whose
# embeddings timed out inserted 24 notes 45s after its learner's bank had been
# deleted, with nothing logged. The trigger closes that at the store, whatever
# the writer.
#
# It goes on every table with a bank_id except bookkeeping: the operation log,
# audit log and stats cache the forget sequence writes, and the maintenance
# queues a note delete writes. A content table added by a later migration is
# covered without a change here; it is reapplied on every start. The fence table
# sits in public, beside the tables it guards. The lock timeout keeps the DDL,
# which locks each table, from queueing behind long writes and stalling the
# request that runs it; it fails and is retried on the next use instead.
_FENCE_SCHEMA_SQL = """
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS public.ol_memory_bank_fence (
    bank_id text PRIMARY KEY,
    fenced_until timestamptz NOT NULL
);
DO $do$
DECLARE
    tbl text;
    guarded boolean;
BEGIN
    -- Every process runs this on start; one at a time.
    PERFORM pg_advisory_xact_lock(hashtext('ol_memory_bank_fence'));
    CREATE OR REPLACE FUNCTION public.ol_memory_refuse_fenced() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM public.ol_memory_bank_fence
            WHERE bank_id = NEW.bank_id AND fenced_until > now()
        ) THEN
            RAISE EXCEPTION 'bank % is being deleted', NEW.bank_id
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END
    $fn$;
    -- Excluded tables lose a trigger an earlier version put on them, so the
    -- list below stays the whole truth.
    FOR tbl, guarded IN
        SELECT c.table_name, c.table_name <> ALL (ARRAY[
            'async_operations', 'audit_log', 'bank_stats_cache',
            'entity_maintenance_queue', 'graph_maintenance_queue',
            'ol_memory_bank_fence'
        ])
        FROM information_schema.columns c
        JOIN information_schema.tables t USING (table_schema, table_name)
        WHERE c.table_schema = 'public'
          AND c.column_name = 'bank_id'
          AND t.table_type = 'BASE TABLE'
    LOOP
        IF guarded THEN
            EXECUTE format(
                'CREATE OR REPLACE TRIGGER ol_memory_refuse_fenced '
                'BEFORE INSERT ON public.%I FOR EACH ROW '
                'EXECUTE FUNCTION public.ol_memory_refuse_fenced()',
                tbl
            );
        ELSE
            EXECUTE format(
                'DROP TRIGGER IF EXISTS ol_memory_refuse_fenced ON public.%I', tbl
            );
        END IF;
    END LOOP;
END
$do$;
RESET lock_timeout;
"""

# A note is replaced only by one with a later or equal event (spec §5.5), checked
# in the transaction that writes it. Equal replaces: an inferred note's event is
# its oldest evidence, so a recomputed one usually has the same time, and a retry
# with the same time carries the same content.
#
# A note is a documents row. Its event time is retain_params->>'event_date', the
# first item's timestamp as an ISO string (_build_retain_params in
# engine/retain/orchestrator.py:685-701, written by upsert_document_row in
# engine/memories/pg/retain.py:266-281); a retain with no timestamp stores no key.
# A retain to an existing id reaches that row one of two ways, each in a single
# transaction on one connection:
#
# - A full replace. The first batch's transaction (orchestrator.py:3552-3606)
#   locks the row (an INSERT .. ON CONFLICT DO UPDATE that changes nothing), then
#   handle_document_tracking deletes the old units and the row and inserts the new
#   row (fact_storage.py:300-320), and the batch's chunks and units follow before
#   it commits. So BEFORE DELETE stashes the old row's event in a
#   transaction-local setting, and BEFORE INSERT of the same id compares against
#   it. Raising rolls the whole replace back, old units included.
# - A metadata-only update, when the text is unchanged (_delta_metadata_only,
#   orchestrator.py:4842-4880): the row is updated in place, then its units, in
#   one transaction. BEFORE UPDATE compares OLD and NEW. The lock above, and any
#   update that leaves the hash and the retain params alone, is not a note write
#   and is let through.
#
# A note over one chunk (3000 characters by default) could take a delta path that
# commits changed chunks in batches before the row moves (orchestrator.py:4573),
# out of this check's reach; every registry kind's max_chars is under that.
#
# The trigger refuses a strictly older event. validate_retain drops an app's
# older one before the write, so the trigger only fires for a retain that raced
# a later one past that check (or a queued one a later note overtook), and that
# retain fails rather than replacing the note: a sync one with a 500, a queued
# one as a failed operation, since the engine does not retry an integrity error
# (_is_non_retryable_task_error in engine/memory_engine.py).
#
# It also refuses a row with two tags in one note namespace. validate_retain
# checks each item's tags, but the request-level document_tags are merged into
# every document without reaching the validator (RetainContext carries none);
# the write tag scope limits them to the caller's own tags, and this stops one
# from adding a second kind or source to a note. The scope's course pattern
# (fnmatch's * matches anything) cannot hold a course tag to the course-key
# shape, or to course kinds, so the trigger refuses a course tag that is not a
# course key, or that sits on a note whose kind is not in ol_memory_course_kind:
# the registry's course kinds, which _db rewrites from the registry on first use.
_NOTE_SCHEMA_SQL = """
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS public.ol_memory_course_kind (kind text PRIMARY KEY);
DO $do$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('ol_memory_note_event'));
    CREATE OR REPLACE FUNCTION public.ol_memory_keep_later_event() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $fn$
    DECLARE
        stashed jsonb;
        old_event timestamptz;
        new_event timestamptz;
    BEGIN
        IF TG_OP = 'DELETE' THEN
            PERFORM set_config('ol_memory.replaced_note', jsonb_build_object(
                'bank_id', OLD.bank_id, 'id', OLD.id,
                'event', OLD.retain_params->>'event_date')::text, true);
            RETURN OLD;
        END IF;
        IF EXISTS (
            SELECT 1 FROM unnest(NEW.tags) AS tag
            WHERE split_part(tag, ':', 1) IN ('app', 'kind', 'source', 'course')
            GROUP BY split_part(tag, ':', 1) HAVING count(*) > 1
        ) THEN
            RAISE EXCEPTION 'note % has two tags in one namespace', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM unnest(NEW.tags) AS tag
            WHERE tag LIKE 'course:%'
              AND (tag !~ ('^course:course-v1:[A-Za-z0-9_.-]+[+]'
                           '[A-Za-z0-9_.-]+[+][A-Za-z0-9_.-]+$')
                   OR NOT EXISTS (
                       SELECT 1 FROM unnest(NEW.tags) AS kind_tag
                       JOIN public.ol_memory_course_kind c
                         ON kind_tag = 'kind:' || c.kind
                   ))
        ) THEN
            RAISE EXCEPTION 'note % has a course tag its kind does not take', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
        new_event := (NEW.retain_params->>'event_date')::timestamptz;
        IF TG_OP = 'UPDATE' THEN
            IF NEW.content_hash IS NOT DISTINCT FROM OLD.content_hash
                AND NEW.retain_params IS NOT DISTINCT FROM OLD.retain_params THEN
                RETURN NEW;
            END IF;
            old_event := (OLD.retain_params->>'event_date')::timestamptz;
        ELSE
            stashed := nullif(
                current_setting('ol_memory.replaced_note', true), '')::jsonb;
            IF stashed IS NULL OR stashed->>'bank_id' <> NEW.bank_id
                OR stashed->>'id' <> NEW.id THEN
                RETURN NEW;
            END IF;
            PERFORM set_config('ol_memory.replaced_note', '', true);
            old_event := (stashed->>'event')::timestamptz;
        END IF;
        IF new_event < old_event THEN
            RAISE EXCEPTION 'note % holds a later event', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
        -- A metadata-only update leaves the units' mentioned_at alone
        -- (update_memory_units_metadata_and_tags), and readers take a note's event
        -- time from it, so move it with the event, keeping each chunk's offset.
        -- The relabel that follows in the same transaction (relabel_document_memories
        -- in engine/memories/pg/retain.py) sets only tags, metadata, scopes and
        -- updated_at, so it keeps the shift. A full replace never gets here: it
        -- deletes and inserts the row, and inserts units with the new event.
        IF TG_OP = 'UPDATE' AND new_event > old_event THEN
            UPDATE public.memory_units
            SET mentioned_at = mentioned_at + (new_event - old_event)
            WHERE bank_id = NEW.bank_id AND document_id = NEW.id;
        END IF;
        RETURN NEW;
    END
    $fn$;
    CREATE OR REPLACE TRIGGER ol_memory_keep_later_event
        BEFORE INSERT OR UPDATE OR DELETE ON public.documents
        FOR EACH ROW EXECUTE FUNCTION public.ol_memory_keep_later_event();
END
$do$;
RESET lock_timeout;
"""

_CONTACT_PATTERNS = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    (
        "phone",
        re.compile(
            r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}"
            r"(?!\d)"
        ),
    ),
]


def _parse_map(raw: str) -> dict[str, str]:
    return dict(pair.split("=", 1) for pair in raw.split(",") if pair)


def _redact(text: str) -> str:
    """Apply the built-in secret and card screen, then the contact patterns."""
    text = apply_redaction(text).content
    for label, pattern in _CONTACT_PATTERNS:
        text = pattern.sub(f"[REDACTED:{label}]", text)
    return text


def _redact_item(item: dict[str, Any]) -> dict[str, Any]:
    """Redact every caller-written text field of a retain item.

    Memory Defense screens only ``content``, and only in the worker: a retain's
    ``context``, ``metadata`` and ``entities`` are stored as given, and an async
    retain's items wait in its operation row before the worker sees them.
    """
    item = dict(item)
    for field in ("content", "context"):
        if isinstance(item.get(field), str):
            item[field] = _redact(item[field])
    if item.get("metadata"):
        item["metadata"] = {
            _redact(str(key)): _redact(value) if isinstance(value, str) else value
            for key, value in item["metadata"].items()
        }
    if item.get("entities"):
        item["entities"] = [
            {**entity, "text": _redact(str(entity.get("text", "")))}
            for entity in item["entities"]
        ]
    return item


class OLMemoryDefense(MemoryDefenseRegexExtension):
    """The built-in secret and card screen, plus emails and phone numbers."""

    async def screen(
        self, *, policy, bank_id, document_id, content, tags
    ) -> DefenseDecision:
        """Redact contact details on top of the built-in screen's decision."""
        decision = await super().screen(
            policy=policy,
            bank_id=bank_id,
            document_id=document_id,
            content=content,
            tags=tags,
        )
        if not policy.enabled or decision.action is DefenseAction.BLOCK:
            return decision
        text = (
            decision.redacted_content
            if decision.redacted_content is not None
            else content
        )
        matched = list(decision.matched_types)
        for label, pattern in _CONTACT_PATTERNS:
            text, n = pattern.subn(f"[REDACTED:{label}]", text)
            if n:
                matched.append(label)
        if matched == decision.matched_types:
            return decision
        return DefenseDecision(
            action=DefenseAction.REDACT,
            detector="sensitive_data",
            message=f"Sensitive data pattern matched: {', '.join(matched)}",
            redacted_content=text,
            matched_types=matched,
            hits=decision.hits,
        )


class KeycloakTenantExtension(TenantExtension):
    """Authenticate every request with a Keycloak token issued for the service."""

    def __init__(self, config: dict[str, str]):
        """Read the issuer, audience and client grants from the extension config."""
        super().__init__(config)
        self.issuer = config["issuer"]
        self.audience = config["audience"]
        self.clients = _parse_map(config["clients"])
        self.admin_clients = {
            c for c in config.get("admin_clients", "").split(",") if c
        }
        self.general_scope = config.get("general_scope", DEFAULT_GENERAL_SCOPE)
        self.schema = config.get("schema", "public")
        # No per-key cache: it never expires, so a key Keycloak removed would
        # stay trusted. The JWKS set cache's lifespan bounds that instead.
        self._jwks = jwt.PyJWKClient(config["jwks_url"], lifespan=JWKS_CACHE_SECONDS)

    async def authenticate(self, context: RequestContext) -> TenantContext:
        """Verify the bearer token and record the app and learner it acts for."""
        if not context.api_key:
            msg = "missing bearer token"
            raise AuthenticationError(msg)
        try:
            # PyJWKClient fetches over blocking urllib on a cache miss.
            key = await asyncio.to_thread(
                self._jwks.get_signing_key_from_jwt, context.api_key
            )
            claims = jwt.decode(
                context.api_key,
                key.key,
                algorithms=["RS256", "ES256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "azp", "sub"]},
            )
        except jwt.PyJWTError as exc:
            msg = f"invalid token: {exc}"
            raise AuthenticationError(msg) from exc

        client = claims["azp"]
        if client in self.admin_clients:
            app = ADMIN_APP
        elif client in self.clients:
            app = self.clients[client]
        else:
            msg = f"client {client!r} is not allowed"
            raise AuthenticationError(msg)

        # Keycloak marks a client-credentials token with a client_id claim and no
        # user session (sid); a learner's token, including one obtained by token
        # exchange, is the reverse.
        is_service_account = "client_id" in claims or "sid" not in claims
        if app == ADMIN_APP:
            # The forget path runs on account deletion, when no learner token
            # exists, so the admin client names the learner. The validator limits
            # it to the forget sequence.
            if not is_service_account:
                msg = "the admin client must use client credentials"
                raise AuthenticationError(msg)
            learner = context.extra_headers.get(LEARNER_HEADER)
            if learner is None or not LEARNER_ID_RE.match(learner):
                msg = f"missing or malformed {LEARNER_HEADER}"
                raise AuthenticationError(msg)
        elif is_service_account:
            # The general grant is a Keycloak client scope, so which clients hold
            # it is managed in Keycloak. It is honoured only on a
            # client-credentials token, so a learner token never carries it into
            # general memory.
            if self.general_scope not in claims.get("scope", "").split():
                msg = (
                    "apps must call with a learner token obtained by token "
                    "exchange, or a client-credentials token with the "
                    f"{self.general_scope} scope"
                )
                raise AuthenticationError(msg)
            learner = GENERAL_PRINCIPAL
        else:
            # An app acts for a learner only with a token exchanged from that
            # learner's own session, so the learner is whoever Keycloak says the
            # token is for; no header can name another.
            learner = claims["sub"]

        context.tenant_id = app
        context.api_key_id = learner
        return TenantContext(schema_name=self.schema)

    async def list_tenants(self) -> list[Tenant]:
        """Return the one schema every caller shares."""
        return [Tenant(schema=self.schema)]

    async def get_tenant_config(
        self,
        context: RequestContext,  # noqa: ARG002
    ) -> dict[str, object]:
        """Turn on redaction, the store's backstop for the never-remember list.

        It catches what a pattern recognizes (secrets, emails, phone numbers).
        Names and assessment content are not pattern-matchable and stay the
        extraction gate's job in ol-llm.
        """
        return {
            "memory_defense": {
                "enabled": True,
                "rules": [{"on": "sensitive_data", "action": "redact"}],
            }
        }

    async def get_allowed_config_fields(
        self,
        context: RequestContext,  # noqa: ARG002
        bank_id: str,  # noqa: ARG002
    ) -> set[str] | None:
        """Allow no per-bank config changes.

        Mission, extraction mode, audit logging and document-text storage are
        platform settings.
        """
        return set()


class LearnerBankValidator(OperationValidatorExtension):
    """Decide which banks a caller may read and write, and fence deleted ones."""

    def __init__(self, config: dict[str, str]):
        """Read the fence database and duration, and the note kind registry."""
        super().__init__(config)
        self.database_url = config["database_url"]
        self.fence = timedelta(
            seconds=int(config.get("fence_seconds", DEFAULT_FENCE_SECONDS))
        )
        self.kinds = load_note_kinds(Path(config.get("kinds_file", DEFAULT_KINDS_FILE)))
        self._pool: asyncpg.Pool | None = None
        self._pool_lock = asyncio.Lock()

    async def _db(self) -> asyncpg.Pool:
        # Hindsight only calls on_startup for tenant and HTTP extensions
        # (api/http.py:5214-5219), and the worker calls neither, so the pool is
        # created on first use.
        if self._pool is None:
            async with self._pool_lock:
                if self._pool is None:
                    pool = await asyncpg.create_pool(
                        self.database_url, min_size=1, max_size=5
                    )
                    try:
                        await pool.execute(_FENCE_SCHEMA_SQL)
                        await pool.execute(_NOTE_SCHEMA_SQL)
                        await self._write_course_kinds(pool)
                    except BaseException:
                        await pool.close()
                        raise
                    self._pool = pool
        return self._pool

    # Replaced whole, so a kind that stops taking a course leaves the table. Each
    # process writes its own registry at its first database use, so while two
    # registries run side by side (a rollout) the table follows the process that
    # got there last.
    async def _write_course_kinds(self, pool: asyncpg.Pool) -> None:
        async with pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "LOCK TABLE public.ol_memory_course_kind IN EXCLUSIVE MODE"
            )
            await connection.execute("DELETE FROM public.ol_memory_course_kind")
            await connection.execute(
                "INSERT INTO public.ol_memory_course_kind (kind)"
                " SELECT unnest($1::text[])",
                sorted(kind.name for kind in self.kinds.values() if kind.course),
            )

    @staticmethod
    def _owns(bank_id: str, rc: RequestContext) -> bool:
        return (
            rc.api_key_id is not None
            and LEARNER_ID_RE.match(rc.api_key_id) is not None
            and bank_id == f"{BANK_PREFIX}{rc.api_key_id}"
        )

    def _access(
        self,
        bank_id: str,
        rc: RequestContext,
        *,
        write: bool,
        admin_allowed: bool = False,
    ) -> ValidationResult:
        # Worker tasks carry tenant_id/api_key_id from the submitting request but
        # were authorized at submit time; only the fence applies to them.
        if rc.internal:
            return ValidationResult.accept()
        if rc.tenant_id == ADMIN_APP and not admin_allowed:
            return ValidationResult.reject(
                "the admin client may only run the forget sequence"
            )
        if GENERAL_BANK_RE.match(bank_id) and rc.tenant_id != ADMIN_APP:
            if not write or rc.api_key_id == GENERAL_PRINCIPAL:
                return ValidationResult.accept()
            return ValidationResult.reject(
                "writing general memory needs the general grant", status_code=403
            )
        if self._owns(bank_id, rc):
            return ValidationResult.accept()
        # 404 rather than 403, so a caller cannot probe for other learners' banks.
        return ValidationResult.reject("bank not found", status_code=404)

    # Both sides of the fence use the database's clock, as the trigger does.
    async def _fenced(self, bank_id: str) -> bool:
        return await (await self._db()).fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM public.ol_memory_bank_fence
                WHERE bank_id = $1 AND fenced_until > now()
            )
            """,
            bank_id,
        )

    # Expired fences are pruned on the way, so a forgotten learner's bank id does
    # not outlive the fence. The bank being fenced is left to the upsert.
    async def _raise_fence(self, bank_id: str) -> None:
        await (await self._db()).execute(
            """
            WITH expired AS (
                DELETE FROM public.ol_memory_bank_fence
                WHERE fenced_until <= now() AND bank_id <> $1
            )
            INSERT INTO public.ol_memory_bank_fence (bank_id, fenced_until)
            VALUES ($1, now() + $2)
            ON CONFLICT (bank_id) DO UPDATE SET fenced_until = EXCLUDED.fenced_until
            """,
            bank_id,
            self.fence,
        )
        logger.info("fence raised on %s for %s", bank_id, self.fence)

    async def _write(self, bank_id: str, rc: RequestContext) -> ValidationResult:
        result = self._access(bank_id, rc, write=True)
        if not result.allowed:
            return result
        if await self._fenced(bank_id):
            return ValidationResult.reject("bank is being deleted", status_code=409)
        return result

    async def precheck(self, ctx: PrecheckContext) -> ValidationResult:
        """Refuse server-side LLM features, and anyone else's bank, before parsing.

        Writes are fence-checked here too: a retain with attachments stores the
        file bytes before validate_retain runs, in a table with no bank_id for
        the trigger to guard.
        """
        if ctx.operation in _PRECHECK_REFUSED:
            return ValidationResult.reject(
                f"{ctx.operation} is not enabled", status_code=403
            )
        if ctx.operation in _PRECHECK_WRITES:
            return await self._write(ctx.bank_id, ctx.request_context)
        return self._access(ctx.bank_id, ctx.request_context, write=False)

    def _writable_kinds(self, app: str, scope: BankScope) -> list[NoteKind]:
        return [k for k in self.kinds.values() if app in k.apps and k.scope == scope]

    def _note_kind(
        self, item: Mapping[str, Any], app: str, scope: BankScope
    ) -> NoteKind | str:
        """Return the kind a retain item's tags name, or the tag rule they break."""
        tags: dict[str, list[str]] = {}
        for tag in item.get("tags") or []:
            namespace, colon, value = str(tag).partition(":")
            if not colon or namespace not in NOTE_TAG_NAMESPACES:
                return "notes carry only app, kind, source and course tags"
            tags.setdefault(namespace, []).append(value)
        if tags.get("app") != [app]:
            return f"a note carries exactly one app tag, app:{app}"
        kinds = tags.get("kind", [])
        kind = self.kinds.get(kinds[0]) if len(kinds) == 1 else None
        if kind is None or kind not in self._writable_kinds(app, scope):
            return (
                "a note carries exactly one kind tag, naming a kind registered "
                f"for {app} in {scope} memory"
            )
        courses = tags.get("course", [])
        rules = [
            (
                tags.get("source") == [kind.source],
                f"{kind.name} notes carry exactly one source tag, source:{kind.source}",
            ),
            (
                len(courses) == 1 and bool(COURSE_KEY_RE.fullmatch(courses[0]))
                if kind.course
                else not courses,
                f"{kind.name} notes carry exactly one course tag with a course key"
                if kind.course
                else f"{kind.name} notes carry no course tag",
            ),
        ]
        return next((rule for ok, rule in rules if not ok), kind)

    def _note_error(
        self, item: Mapping[str, Any], app: str, scope: BankScope
    ) -> str | None:
        """Return the note contract rule a retain item breaks, or None.

        The message names the rule and the registry's values, never the item's
        content or a tag value the registry does not list.
        """
        kind = self._note_kind(item, app, scope)
        if isinstance(kind, str):
            return kind
        base = f"{app}.{kind.name}"
        document_id = str(item.get("document_id") or "")
        subject = document_id.removeprefix(f"{base}.")
        if kind.open_subjects:
            subject_rule = "a slug"
        elif kind.subjects:
            subject_rule = f"one of {', '.join(sorted(kind.subjects))}"
        else:
            subject_rule = "none"
        rules = [
            (
                document_id == base
                or (subject != document_id and kind.subject_allowed(subject)),
                f"{kind.name} notes have the document id {base} or "
                f"{base}.<subject>, where the subject is {subject_rule}",
            ),
            (
                (event := _event_time(item)) is not None,
                "a note needs an explicit, timezone-aware event time (timestamp)",
            ),
            (
                event is None or event <= datetime.now(UTC) + MAX_CLOCK_SKEW,
                "a note's event time cannot be in the future",
            ),
            (
                len(str(item.get("content") or "")) <= kind.max_chars,
                f"{kind.name} notes are at most {kind.max_chars} characters",
            ),
        ]
        return next((rule for ok, rule in rules if not ok), None)

    async def _drop_superseded(
        self, bank_id: str, contents: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Drop the items whose note already holds a later event.

        The trigger in _NOTE_SCHEMA_SQL is what holds; this keeps the common case,
        a delayed retry, from failing the request. Every item has passed
        _note_error, so each has a document id and an event time.
        """
        events = {str(item["document_id"]): _event_time(item) for item in contents}
        rows = await (await self._db()).fetch(
            """
            SELECT id, (retain_params->>'event_date')::timestamptz AS event
            FROM public.documents
            WHERE bank_id = $1 AND id = ANY($2::text[])
              AND retain_params->>'event_date' IS NOT NULL
            """,
            bank_id,
            list(events),
        )
        stored = {row["id"]: row["event"] for row in rows}
        superseded = {
            document_id
            for document_id, event in events.items()
            if document_id in stored
            and event is not None
            and event < stored[document_id]
        }
        # A count and the kinds, not the document ids: an open subject is the
        # writer's own slug.
        if superseded:
            logger.info(
                "dropped %d retains of %s in %s: the stored notes hold later events",
                len(superseded),
                sorted({document_id.split(".")[1] for document_id in superseded}),
                bank_id,
            )
        return [item for item in contents if item.get("document_id") not in superseded]

    async def validate_retain(self, ctx: RetainContext) -> ValidationResult:
        """Allow a text retain of notes under the contract, into a writable bank.

        Notes are text. Attachment bytes live in a table with no bank_id, out of
        the fence trigger's reach, and refusing here reclaims bytes the engine
        has already stored.

        Each item from an app must be a note under the note contract (spec §5.5,
        ``_note_error``). The engine's write tag scope cannot require a tag, only
        refuse ones outside it, so the per-item rules are checked here. An app's
        document ids carry its name, so one app cannot take a key another app
        will write: the engine refuses to replace a document under another app's
        tag. An item whose note holds a later event is dropped.

        Every item is redacted here, before the engine stores anything: Memory
        Defense runs later and screens only ``content``.
        """
        if ctx.attachments:
            return ValidationResult.reject(
                "attachments are not enabled", status_code=403
            )
        rc = ctx.request_context
        caller_app.set(rc.tenant_id)
        result = await self._write(ctx.bank_id, rc)
        if not result.allowed:
            return result
        contents = ctx.contents
        # A worker replaying a queued retain is internal: its items were checked
        # when it was queued, and the trigger stops one a later note overtook.
        if not rc.internal:
            scope = _bank_scope(ctx.bank_id)
            for item in contents:
                if error := self._note_error(item, str(rc.tenant_id), scope):
                    return ValidationResult.reject(error, status_code=403)
            # A sync retain folds items that share a document id into one
            # document (retain_batch_async in engine/memory_engine.py; only the
            # queued path refuses them), so their texts would add up past the
            # kind's length limit, and the note would take the first item's event
            # time while the check below reads the last.
            document_ids = [str(item["document_id"]) for item in contents]
            if len(document_ids) != len(set(document_ids)):
                return ValidationResult.reject(
                    "a retain carries each note once", status_code=403
                )
            contents = await self._drop_superseded(ctx.bank_id, contents)
            # Nothing left to write. Handing the engine an empty retain is not a
            # no-op: in the harness it stored an empty, untagged document under a
            # generated id (sync) or queued a parent operation with no children
            # that stays pending (async). A refusal with 204 answers the caller
            # with success and no body, which the generated client accepts.
            if not contents:
                return ValidationResult.reject(
                    "the stored notes hold later events", status_code=204
                )
        return ValidationResult.accept_with(
            contents=[_redact_item(item) for item in contents]
        )

    async def validate_recall(self, ctx: RecallContext) -> ValidationResult:
        """Allow a recall from a bank the caller may read."""
        caller_app.set(ctx.request_context.tenant_id)
        return self._access(ctx.bank_id, ctx.request_context, write=False)

    async def validate_reflect(
        self,
        ctx: ReflectContext,  # noqa: ARG002
    ) -> ValidationResult:
        """Refuse reflect, which runs server-side LLM calls."""
        return ValidationResult.reject("reflect is not enabled", status_code=403)

    async def validate_create_bank(self, ctx: CreateBankContext) -> ValidationResult:
        """Allow creating only a bank the caller may write."""
        return await self._write(ctx.bank_id, ctx.request_context)

    async def validate_bank_read(self, ctx: BankReadContext) -> ValidationResult:
        """Allow reads of a bank the caller may read; the admin sees operations."""
        admin_allowed = ctx.operation in _ADMIN_READS
        return self._access(
            ctx.bank_id, ctx.request_context, write=False, admin_allowed=admin_allowed
        )

    async def validate_bank_write(self, ctx: BankWriteContext) -> ValidationResult:
        """Allow an app to delete its own notes; only the platform deletes a bank."""
        rc = ctx.request_context
        if ctx.operation == BankWriteOperation.DELETE_BANK:
            if not rc.internal and rc.tenant_id != ADMIN_APP:
                return ValidationResult.reject(
                    "only the platform may delete a learner's memory"
                )
            result = self._access(ctx.bank_id, rc, write=True, admin_allowed=True)
            if result.allowed:
                await self._raise_fence(ctx.bank_id)
            return result
        if ctx.operation == BankWriteOperation.CANCEL_OPERATION:
            return self._access(ctx.bank_id, rc, write=True, admin_allowed=True)
        if not rc.internal and ctx.operation not in _APP_WRITES:
            return ValidationResult.reject(
                f"{ctx.operation} is not enabled", status_code=403
            )
        if ctx.operation in _FENCE_EXEMPT_WRITES:
            return self._access(ctx.bank_id, rc, write=True)
        return await self._write(ctx.bank_id, rc)

    async def validate_mental_model_get(
        self, ctx: MentalModelGetContext
    ) -> ValidationResult:
        """Allow reading a mental model from a bank the caller may read."""
        return self._access(ctx.bank_id, ctx.request_context, write=False)

    async def validate_mental_model_refresh(
        self,
        ctx: MentalModelRefreshContext,  # noqa: ARG002
    ) -> ValidationResult:
        """Refuse mental model refresh, which runs server-side LLM calls."""
        return ValidationResult.reject("mental models are not enabled", status_code=403)

    async def validate_memory_update(
        self, ctx: MemoryUpdateContext
    ) -> ValidationResult:
        """Allow an internal memory update in a writable, unfenced bank.

        validate_bank_write has already refused the update for apps.
        """
        return await self._write(ctx.bank_id, ctx.request_context)

    async def resolve_write_tag_scope(self, ctx: TagScopeContext) -> list[str] | None:
        """Limit app writes to the app's own tag and its registered note tags.

        The engine refuses a write with a tag outside these patterns (fnmatch,
        ``tags_writable`` in engine/search/tags.py), or an untagged one, and lets
        an app delete only items whose every tag is in them, so never another
        app's. It cannot require a tag; validate_retain does that per item.
        The kinds, and their sources, are the ones the registry lists for the
        app in this bank's scope rather than ``kind:*``: a retain's request-level
        ``document_tags`` are merged into every note without reaching the
        validator, and this keeps them to tags the app could write anyway.
        There is no read tag scope: a learner's memory is shared, so every app
        reads all of it. A write scope also makes app callers tag-scoped to the
        engine, which refuses them whole-bank operations (export, config, clear,
        delete, statistics, operation logs).
        """
        rc = ctx.request_context
        if rc.internal or rc.tenant_id == ADMIN_APP:
            return None
        kinds = self._writable_kinds(str(rc.tenant_id), _bank_scope(ctx.bank_id))
        return [
            f"app:{rc.tenant_id}",
            *sorted({f"kind:{kind.name}" for kind in kinds}),
            *sorted({f"source:{kind.source}" for kind in kinds}),
            *([COURSE_TAG_PATTERN] if any(kind.course for kind in kinds) else []),
        ]

    async def bank_list_scope(
        self, request_context: RequestContext
    ) -> BankListScope | None:
        """List only the learner's own bank.

        General banks are addressed by name, not discovered, so no caller lists
        them. The admin client lists nothing: the list reads bank profiles, and
        the forget sequence does not need them.
        """
        if (
            request_context.api_key_id == GENERAL_PRINCIPAL
            or request_context.tenant_id == ADMIN_APP
        ):
            return BankListScope(bank_ids=[])
        return BankListScope(bank_ids=[f"{BANK_PREFIX}{request_context.api_key_id}"])
