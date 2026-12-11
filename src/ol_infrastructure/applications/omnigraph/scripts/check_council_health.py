"""Authenticated synthetic probe: prove `council` answers real queries.

It sends TWO queries, and the second one exists because the first cannot see
what broke CI on 2026-09-08: an ordinary read and a full-text (`search()`)
read fail independently, so a probe that only does the former reports healthy
while every BM25 caller is being refused. See `SEARCH_PROBE_QUERY` below.

It then reads index state (omnigraph 0.18): `council`'s own index status on
`main`, and the server's `/readyz` counts for every graph it serves. See
WHICH INDEX STATES FAIL THE PROBE below.

Carved out of tk-observability-for-shared-witan-service-ad3dba item 1
(tk-an-authenticated-synthetic-probe-for-council-to--e89d8f). Two alert rules
already cover a lost `council` graph from opposite directions —
`WitanToolCallErrorRate` (needs live traffic) and `WitanGraphBlockedAtStartup`
(needs a pod restart) — and a real window sits between them: `council` lost
during a quiet period with no restart goes unreported until someone tries to
use the service, which for a shared agent memory graph can be hours.

Neither existing health check can close that window, and both should stay as
they are:
  - omnigraph's `/healthz` is flat and never auth-gated by design.
  - witan's own probe answers from process state alone — a probe that checks
    the data tier converts backend SLOWNESS into frontend DEATH, which is
    exactly what took the service down on 2026-08-12.

So this is a deliberately separate, out-of-band, AUTHENTICATED caller: it runs
as its own CronJob, in its own pod, with its own narrowly-scoped Cedar
identity (`svc-witan-probe` — read + invoke_query on the memory graph only,
nothing else), and does the one thing neither existing check can: run a real
query against `council` and see whether it comes back.

WHY THIS NEEDS NO NEW ALERT RULE

A failing run IS the signal. `WitanScheduledJobNeverSucceeded` and
`eks_general.py`'s `WorkloadJobFailed*` already alert on a CronJob whose Job
fails — this script just needs to exit non-zero for a real failure and exit 0
for a real success, cleanly, so those existing rules have something honest to
key off. The CronJob's own name is added to `eks_general.py`'s fast staleness
bucket, for the "stopped running entirely" case those Job-failure rules
cannot see.

WHY STDLIB-ONLY

Same reason as `sync_actor_tokens.py`: one HTTP call needs nothing installed,
so this ships as a ConfigMap against `python:3.12-slim` rather than a built
image — a change here is a change to this stack and nothing else.

WHY A RAW HTTP CALL RATHER THAN THE `witan_core` CLIENT

The whole point is to exercise the same wire contract every real caller uses
(`POST /graphs/<id>/query`, `witan_core.omnigraph_http.PooledTransport.query`)
without depending on `witan_core` being installed — installing it here would
turn this ConfigMap back into an image-build problem. The query text below is
deliberately trivial and read-only.

WHICH INDEX STATES FAIL THE PROBE

omnigraph reports each declared index as `current`, `missing`, `lagging`,
`incompatible`, `unbuildable` or `unsupported` (upstream
docs/user/operations/index-status.md at v0.18.0). Answers are the same in
every state except one: an `incompatible` full-text index refuses the search.
The others only cost a scan. So `incompatible` is the only state that fails
the probe, read two ways:

- `council`, by name (`GET /graphs/council/index-status?branch=main`, gated by
  the `read` the probe already holds). Each failing index is named with
  omnigraph's own message, which carries the remedy. It is read before the
  queries, so an incompatible `Memory.content` index is named rather than
  reported only as the search query's 409.
- Every served graph, by count (`GET /readyz` `index_counts`, unauthenticated
  and nameless). That covers code-bridge and the per-repo code graphs without
  granting this identity anything on them.

The other states are logged, so a trend is visible, and fail nothing:

- `missing` is routine. An index build skips an empty table (empty reads
  `current`), and nothing builds in the background, so the first write to a
  type that was empty at the last build leaves its indexes `missing` until the
  next maintenance window's `optimize`. Observed on 0.18.0: a council built
  with only Memory rows, then one Topic row, reports all five Topic indexes
  `missing`. A new schema type and a newly indexed code graph do the same.
- `lagging` is the steady state of a full-text index: it covers only the rows
  present when it was built, and every later write leaves it `lagging` until
  `index rebuild --kind full-text` runs. The 2026-12-11 maintenance windows
  reported full-text indexes pending a rebuild on written tables in all three
  environments.
- `/readyz` drops `index_counts` while any served graph's index read fails,
  and the probe logs `server_indexes=unreported` and passes. Persistently
  unreported counts are worth a look (see the runbook).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.request
from typing import Any, cast

LOG = logging.getLogger("check-council-health")

# One bounded read against a node type every environment's memory graph
# schema declares. No parameters, so there is nothing for a caller to get
# wrong — the whole point is to fail on the SERVER'S answer, not on this
# script's own input.
PROBE_QUERY = """
query council_probe() {
    match { $m: Memory }
    return { $m.slug }
    limit 1
}
"""

# A second bounded read that goes through the FULL-TEXT path specifically.
#
# The plain query above cannot see a dead BM25 index, and on 2026-09-08 that
# was not hypothetical: CI was skipped in the 2026-09-01 Lance 11 analyzer
# rebuild, every `search()`/`bm25()` query there was refused with HTTP 409
# `full_text_index_rebuild_required`, and this probe went on passing every 15
# minutes because `match { $m: Memory }` is an ordinary read. The
# rebuild-required guard is deliberately narrow — "ordinary reads remain
# available; do not return a partial indexed result" — and that narrowness is
# exactly what made the existing probe blind to it. `check_omnigraph_format.py`
# stays green through an analyzer bump too, and correctly so: the on-disk
# format does not move. Nothing else watches this.
#
# ★ IT DELIBERATELY DOES NOT ASSERT ON THE HIT COUNT. A search matching zero
# rows is a legitimate answer — an empty or freshly-cut-over graph would fail
# such an assertion forever, for no defect. What this probe asserts is that the
# full-text path ANSWERS AT ALL, which is precisely the thing that breaks: the
# failure mode is a refusal (HTTP 409), not a wrong result, so `run_probe`'s
# existing non-2xx handling turns it into a non-zero exit with no new
# machinery. Keep the literal inline rather than parameterising it, for the
# same reason the query above takes no parameters.
SEARCH_PROBE_QUERY = """
query council_search_probe() {
    match {
        $m: Memory
        search($m.content, "witan")
    }
    return { $m.slug }
    limit 1
}
"""

#: Every query one run makes, in order — the ordinary read first, then the
#: full-text read.
#:
#: This tuple, not a hand-kept number, is what says how many queries a run
#: makes: ``council_probe.py`` takes the CronJob's ``activeDeadlineSeconds``
#: from :data:`PROBE_ACTIVE_DEADLINE_SECONDS`, which counts one HTTP call per
#: query plus the contract discovery. Adding a third probe here therefore widens that
#: deadline automatically instead of quietly eating into the headroom the pod
#: needs to be scheduled and start an interpreter — which is exactly what
#: adding the second one did, when the deadline was a literal 60.
PROBE_QUERIES: tuple[tuple[str, str], ...] = (
    ("ordinary", PROBE_QUERY),
    ("search", SEARCH_PROBE_QUERY),
)

HTTP_TIMEOUT_SECONDS = 15

#: The HTTP contract header omnigraph-server 0.12 and later require on every
#: protected route: without exactly one, carrying exactly the server's
#: contract, it answers 400 ``api_contract_mismatch`` before it looks at the
#: graph or the query. The server also stamps its contract on every response.
HTTP_API_CONTRACT_HEADER = "Omnigraph-Http-Api"
API_CONTRACT_MISMATCH = "api_contract_mismatch"

#: The contracts this probe speaks: the ones
#: ``witan_core.omnigraph_http.SUPPORTED_HTTP_API_CONTRACTS`` speaks, which
#: this script cannot import (see WHY A RAW HTTP CALL above). The probe sends
#: whichever of these the server announces on ``/healthz``, so it follows the
#: deployed server across a contract bump instead of pinning one: the ConfigMap
#: carrying this script swaps before the server pod rolls, so a pinned value
#: would be wrong for part of every cutover.
SUPPORTED_HTTP_API_CONTRACTS = ("0.14", "0.13")

#: Public, unauthenticated, and stamped with the server's contract on 0.13.0
#: and 0.14.0 alike. omnigraph's own CLI asks it before every data request for
#: the same reason.
HEALTHZ_PATH = "/healthz"

#: The probed graph's index report, read before the queries, and the
#: server-wide counts, read after them. One GET each.
INDEX_STATUS_PATH = "/graphs/{graph_id}/index-status?branch=main"
READYZ_PATH = "/readyz"
INDEX_CHECK_CALLS = 2
HTTP_NOT_FOUND = 404

#: See WHICH INDEX STATES FAIL THE PROBE in the module docstring.
FAILING_INDEX_STATES = ("incompatible",)

#: Budget for everything in a run that is not an HTTP call: pod scheduling,
#: image pull, interpreter start. Generous on purpose — the deadline below is
#: a backstop for a wedged run, not a policy on slow nodes.
PROBE_STARTUP_BUDGET_SECONDS = 30

#: What `council_probe.py` sets as the CronJob's `activeDeadlineSeconds`.
#:
#: DERIVED, and that is the point. It lives here, beside the two inputs it is
#: a function of, because here is where drift starts: when this script grew
#: its second query, a literal 60 in the deployment would have silently
#: halved the startup headroom instead of widening the deadline. Adding a
#: third probe to PROBE_QUERIES now moves this on its own.
#:
#: One HTTP call per query, plus the contract discovery and the two index
#: checks: currently (1 + 2 + 2) * 15 + 30 = 105.
PROBE_HTTP_CALLS = 1 + len(PROBE_QUERIES) + INDEX_CHECK_CALLS
PROBE_ACTIVE_DEADLINE_SECONDS = (
    PROBE_HTTP_CALLS * HTTP_TIMEOUT_SECONDS + PROBE_STARTUP_BUDGET_SECONDS
)


class ProbeError(Exception):
    """A condition that must exit the run non-zero.

    :param status: The HTTP status the server answered with, when it answered.
    """

    def __init__(self, msg: str, *, status: int | None = None) -> None:
        super().__init__(msg)
        self.status = status


def _error_code(body: str) -> str | None:
    """Return the ``code`` of an omnigraph error body, or None if it has none.

    A proxy's HTML error page is not JSON, and that is an ordinary failure to
    report verbatim, not something to raise on.
    """
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    return parsed.get("code") if isinstance(parsed, dict) else None


def _unreachable(
    method: str, url: str, exc: urllib.error.URLError | TimeoutError
) -> str:
    """Describe a request that got no HTTP answer at all."""
    if isinstance(exc, TimeoutError):
        return f"{method} {url} timed out after {HTTP_TIMEOUT_SECONDS}s"
    return f"{method} {url} failed: {exc.reason}"


def _stamps(stamped: list[str]) -> str:
    """Show a response's contract stamps the way a message names them."""
    return ", ".join(stamped) if stamped else "none"


def discover_contract(server_addr: str) -> str:
    """Return the HTTP contract the server announces on ``HEAD /healthz``.

    :param server_addr: The omnigraph-server base URL.
    :returns: The server's contract, one of :data:`SUPPORTED_HTTP_API_CONTRACTS`.
    :rtype: str
    :raises ProbeError: when the server can't be reached, or announces no
        single contract this probe speaks.
    """
    url = f"{server_addr.rstrip('/')}{HEALTHZ_PATH}"
    request = urllib.request.Request(url, method="HEAD")  # noqa: S310 - server_addr is our own config
    try:
        with urllib.request.urlopen(  # noqa: S310 - server_addr is our own config
            request, timeout=HTTP_TIMEOUT_SECONDS
        ) as response:
            stamped = response.headers.get_all(HTTP_API_CONTRACT_HEADER) or []
    except urllib.error.HTTPError as exc:
        msg = f"HEAD {url} failed: HTTP {exc.code}"
        raise ProbeError(msg) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ProbeError(_unreachable(request.get_method(), url, exc)) from exc
    if len(stamped) != 1 or stamped[0] not in SUPPORTED_HTTP_API_CONTRACTS:
        msg = (
            f"HEAD {url} announced {HTTP_API_CONTRACT_HEADER}: "
            f"{_stamps(stamped)}; this probe "
            f"speaks exactly one of {', '.join(SUPPORTED_HTTP_API_CONTRACTS)}. "
            "Add the server's contract to SUPPORTED_HTTP_API_CONTRACTS in "
            "check_council_health.py once witan-core speaks it."
        )
        raise ProbeError(msg)
    return stamped[0]


def run_probe(
    server_addr: str,
    graph_id: str,
    token: str,
    query: str = PROBE_QUERY,
    *,
    contract: str,
) -> dict[str, Any]:
    """POST a probe query and return the decoded JSON body on success.

    Raises :class:`ProbeError` for anything that means `council` did not
    answer: an unreachable server, a non-2xx response, or a 2xx body that
    is not the JSON shape a query response actually takes. That last case
    matters as much as the network failures — a 200 from a misconfigured
    proxy in front of the real server would otherwise read as success.
    """
    url = f"{server_addr.rstrip('/')}/graphs/{graph_id}/query"
    payload = json.dumps({"query": query, "params": {}}).encode()
    request = urllib.request.Request(  # noqa: S310 - server_addr is our own config
        url,
        method="POST",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            HTTP_API_CONTRACT_HEADER: contract,
        },
    )
    status, parsed = _send(request, contract)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rows"), list):
        msg = (
            f"POST {url} returned HTTP {status} with an unexpected body shape "
            f"('rows' missing or not a list): {parsed!r}"
        )
        raise ProbeError(msg)
    return parsed


def _send(request: urllib.request.Request, contract: str) -> tuple[int, Any]:
    """Send ``request`` and return its status and decoded JSON body.

    :raises ProbeError: for an unreachable server, a non-2xx answer, a 2xx not
        stamped with ``contract``, or a body that is not JSON.
    """
    method = request.get_method()
    url = request.full_url
    try:
        with urllib.request.urlopen(  # noqa: S310 - server_addr is our own config
            request, timeout=HTTP_TIMEOUT_SECONDS
        ) as response:
            status = response.status
            stamped = response.headers.get_all(HTTP_API_CONTRACT_HEADER) or []
            body = response.read()
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", "replace")
        detail = error_body[:500]
        if _error_code(error_body) == API_CONTRACT_MISMATCH:
            # Named apart from every other refusal because the remedy is
            # different: the graph and this probe's credentials may be fine.
            # The server announced this contract on /healthz moments earlier,
            # so either it changed contract between the two calls or something
            # between the two rewrote the header.
            msg = (
                f"{method} {url} failed: the server refused "
                f"{HTTP_API_CONTRACT_HEADER}: {contract}, which its "
                f"{HEALTHZ_PATH} announced moments earlier (HTTP {exc.code} "
                f"{detail}). A server that changed contract mid-run clears on "
                "the next run; one that keeps refusing the contract it "
                "announces needs looking at."
            )
            raise ProbeError(msg) from exc
        msg = f"{method} {url} failed: HTTP {exc.code} {detail}"
        raise ProbeError(msg, status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ProbeError(_unreachable(method, url, exc)) from exc

    # The server stamps its contract on every response. A response stamped
    # with anything else, or with nothing, came from something other than the
    # server that answered /healthz (a proxy answering in its place), whatever
    # the body looks like.
    if stamped != [contract]:
        msg = (
            f"{method} {url} returned HTTP {status} stamped "
            f"{HTTP_API_CONTRACT_HEADER}: {_stamps(stamped)}, not {contract}"
        )
        raise ProbeError(msg)

    try:
        return status, json.loads(body)
    except json.JSONDecodeError as exc:
        msg = (
            f"{method} {url} returned HTTP {status} with a non-JSON body "
            f"({body[:200]!r}): {exc}"
        )
        raise ProbeError(msg) from exc


def _count_states(states: list[str]) -> dict[str, int]:
    """Count index states, in first-seen order."""
    counts: dict[str, int] = {}
    for state in states:
        counts[state] = counts.get(state, 0) + 1
    return counts


def check_graph_indexes(
    server_addr: str, graph_id: str, token: str, *, contract: str
) -> dict[str, int]:
    """Read ``graph_id``'s index status on ``main`` and return counts by state.

    Returns no counts on a 404. omnigraph 0.17.1, the image the fmt14 rollback
    serves, has no such route and answers "no route matches the request path";
    it announces the same HTTP contract as 0.18.0, so the contract can't tell
    them apart. The other 404 on 0.18, "graph not found", also refuses the
    queries that run next, so the probe still fails on it there.

    :raises ProbeError: when an index is in a state of
        :data:`FAILING_INDEX_STATES`, naming each such index with omnigraph's
        message, or when the report is not the shape 0.18 sends.
    """
    path = INDEX_STATUS_PATH.format(graph_id=graph_id)
    url = f"{server_addr.rstrip('/')}{path}"
    request = urllib.request.Request(  # noqa: S310 - server_addr is our own config
        url,
        headers={
            "Authorization": f"Bearer {token}",
            HTTP_API_CONTRACT_HEADER: contract,
        },
    )
    try:
        status, report = _send(request, contract)
    except ProbeError as exc:
        if exc.status != HTTP_NOT_FOUND:
            raise
        LOG.info("%s reports no index status (pre-0.18 server): %s", graph_id, exc)
        return {}
    indexes = report.get("indexes") if isinstance(report, dict) else None
    if not isinstance(indexes, list) or not all(
        isinstance(index, dict) and isinstance(index.get("state"), str)
        for index in indexes
    ):
        msg = (
            f"GET {url} returned HTTP {status} with an unexpected body shape "
            f"('indexes' missing, or an entry without a state): {report!r}"
        )
        raise ProbeError(msg)
    failing = [
        f"{index.get('type_key')}.{index.get('property')} "
        f"{index.get('kind')} {index['state']}: {index.get('message')}"
        for index in indexes
        if index["state"] in FAILING_INDEX_STATES
    ]
    if failing:
        msg = f"{graph_id} indexes on main need work: " + "; ".join(failing)
        raise ProbeError(msg)
    return _count_states([index["state"] for index in indexes])


def check_server_indexes(server_addr: str, *, contract: str) -> dict[str, int]:
    """Read ``/readyz``'s index counts over every served graph's ``main``.

    Returns no counts while the server has not reported them yet: it fills
    them in from a background probe after startup.

    :raises ProbeError: when a state of :data:`FAILING_INDEX_STATES` counts
        above zero, or when ``/readyz`` refuses.
    """
    url = f"{server_addr.rstrip('/')}{READYZ_PATH}"
    request = urllib.request.Request(  # noqa: S310 - server_addr is our own config
        url, headers={HTTP_API_CONTRACT_HEADER: contract}
    )
    status, readyz = _send(request, contract)
    counts = readyz.get("index_counts") if isinstance(readyz, dict) else None
    if counts is None:
        return {}
    if not isinstance(counts, dict) or not all(
        isinstance(value, int) for value in counts.values()
    ):
        msg = f"GET {url} returned HTTP {status} with index_counts {counts!r}"
        raise ProbeError(msg)
    failing = {
        state: counts[state]
        for state in FAILING_INDEX_STATES
        if counts.get(state, 0) > 0
    }
    if failing:
        msg = (
            f"{READYZ_PATH} counts "
            + ", ".join(f"{count} {state}" for state, count in failing.items())
            + " index(es) over the served graphs' main, and an incompatible "
            "full-text index refuses every search on its graph. Find the graph "
            "with `omnigraph index status --graph <id> --json` and run "
            "`omnigraph index rebuild --kind full-text` on it."
        )
        raise ProbeError(msg)
    return counts


def _row_count(result: dict[str, Any]) -> int:
    """Rows a query returned, preferring the server's own count."""
    return int(result.get("row_count", len(result.get("rows", []))))


def main() -> int:
    """Run the probe once and exit non-zero on any failure to answer."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    server_addr = os.environ.get("OMNIGRAPH_SERVER_ADDR")
    graph_id = os.environ.get("OMNIGRAPH_GRAPH_ID", "council")
    token = os.environ.get("OMNIGRAPH_BEARER_TOKEN")
    missing = [
        name
        for name, value in (
            ("OMNIGRAPH_SERVER_ADDR", server_addr),
            ("OMNIGRAPH_BEARER_TOKEN", token),
        )
        if not value
    ]
    if missing:
        LOG.error("missing required env var(s): %s", ", ".join(missing))
        return 1

    try:
        # `missing` being empty is what guarantees these are str, not None;
        # cast rather than assert since this is not a runtime invariant worth
        # enforcing twice, just a fact the type checker cannot see through
        # the comprehension above.
        contract = discover_contract(cast(str, server_addr))
        graph_indexes = check_graph_indexes(
            cast(str, server_addr), graph_id, cast(str, token), contract=contract
        )
        counts = {
            label: _row_count(
                run_probe(
                    cast(str, server_addr),
                    graph_id,
                    cast(str, token),
                    query=query,
                    contract=contract,
                )
            )
            for label, query in PROBE_QUERIES
        }
        server_indexes = check_server_indexes(cast(str, server_addr), contract=contract)
    except ProbeError as exc:
        # Not `.exception()`: `exc` is already a fully-formatted, known
        # failure message (a classified HTTP/JSON condition), not an
        # unexpected exception whose traceback would add anything here.
        LOG.error("council-health probe failed: %s", exc)  # noqa: TRY400
        return 1

    LOG.info(
        "council-health probe OK: graph=%s contract=%s %s "
        "graph_indexes=%s server_indexes=%s",
        graph_id,
        contract,
        " ".join(f"{label}_row_count={count}" for label, count in counts.items()),
        _format_counts(graph_indexes),
        _format_counts(server_indexes),
    )
    return 0


def _format_counts(counts: dict[str, int]) -> str:
    """Render index-state counts for the log line, or say there were none."""
    return ",".join(f"{state}:{n}" for state, n in counts.items()) or "unreported"


if __name__ == "__main__":
    sys.exit(main())
