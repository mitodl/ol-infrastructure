"""Tests for the council-health synthetic probe.

The property worth pinning is what "the probe worked" actually means: a 2xx
response is not enough on its own (a misconfigured proxy can return one), the
request has to carry the bearer token, and a genuine server error or an
unreachable server both have to come back as a non-zero exit — that exit code
is the only signal the CronJob-failure alert rules ever see.
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any, ClassVar, Protocol

import pytest

from ol_infrastructure.applications.omnigraph.scripts.check_council_health import (
    HTTP_TIMEOUT_SECONDS,
    INDEX_CHECK_CALLS,
    PROBE_ACTIVE_DEADLINE_SECONDS,
    PROBE_HTTP_CALLS,
    PROBE_QUERIES,
    PROBE_STARTUP_BUDGET_SECONDS,
    SEARCH_PROBE_QUERY,
    ProbeError,
    check_graph_indexes,
    check_server_indexes,
    discover_contract,
    main,
    run_probe,
)

INDEX_STATUS = "/graphs/council/index-status?branch=main"


def _index(state: str, prop: str = "content", **extra: Any) -> dict[str, Any]:
    """One row of a 0.18.0 index-status report."""
    return {
        "type_key": "node:Memory",
        "property": prop,
        "kind": "full_text",
        "state": state,
        **extra,
    }


#: Council's indexes in the shape the 0.18.0 server reported on 2026-12-11: a
#: written table's full-text index lagging, the rest current, one edge index
#: unsupported. The probe must pass them.
HEALTHY_INDEXES: list[dict[str, Any]] = [
    _index("current", "@id", kind="btree"),
    _index(
        "lagging",
        reason="uncovered_entities",
        remedy="full_text_rebuild",
        message=(
            "entities written since the index was built are read by a scan; "
            "run `omnigraph index rebuild --kind full-text`"
        ),
    ),
    {
        "type_key": "edge:Supersedes",
        "property": "confidence",
        "kind": "btree",
        "state": "unsupported",
    },
]


def _index_status(indexes: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrap ``indexes`` in a 0.18.0 index-status report."""
    return {"graph_branch": "main", "graph_manifest_version": 29, "indexes": indexes}


#: QA's /readyz index_counts on 2026-12-11.
HEALTHY_INDEX_COUNTS: dict[str, int] = {
    "current": 631,
    "missing": 0,
    "lagging": 328,
    "incompatible": 0,
    "unbuildable": 0,
    "unsupported": 6,
}


def _readyz(index_counts: dict[str, int]) -> dict[str, Any]:
    """QA's /readyz on 2026-12-11, trimmed, with ``index_counts``."""
    return {"ready": True, "status": "serving", "index_counts": index_counts}


class _RouteTable(Protocol):
    def get(self, key: str, default: Any, /) -> Any: ...


class _StubHandler(BaseHTTPRequestHandler):
    """Serves whatever ``routes`` maps the path to: (status, body).

    GETs fall back to ``get_routes``, which the fixture fills with a healthy
    index report and /readyz, so a test about the queries needs only routes.
    """

    routes: ClassVar[_RouteTable] = {}
    get_routes: ClassVar[dict[str, tuple[int, Any]]] = {}
    #: Every request this handler has served, for tests that assert on how the
    #: probe called out rather than only on what came back.
    requests: ClassVar[list[dict[str, Any]]] = []
    #: The ``Omnigraph-Http-Api`` value stamped on every response, as 0.13 and
    #: 0.14 servers do. ``None`` sends none (a proxy answering in the server's
    #: place), and a list repeats the header.
    stamp: ClassVar[str | list[str] | None] = None

    def _send_stamp(self):
        stamps = [self.stamp] if isinstance(self.stamp, str) else self.stamp or []
        for value in stamps:
            self.send_header("Omnigraph-Http-Api", value)

    def do_HEAD(self):
        self.__class__.requests.append({"method": "HEAD", "path": self.path})
        status, _ = self.routes.get(self.path, (200, {}))
        self.send_response(status)
        self._send_stamp()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.__class__.requests.append(
            {
                "method": "GET",
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "http_api": self.headers.get_all("Omnigraph-Http-Api"),
            }
        )
        fallback = self.get_routes.get(self.path, (404, {"error": "not found"}))
        self._respond(*self.routes.get(self.path, fallback))

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length else b""
        self.__class__.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "http_api": self.headers.get_all("Omnigraph-Http-Api"),
                "body": json.loads(raw_body) if raw_body else None,
            }
        )
        self._respond(*self.routes.get(self.path, (404, {"error": "not found"})))

    def _respond(self, status: int, body: Any) -> None:
        payload = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self._send_stamp()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


@pytest.fixture
def stub_server():
    server = HTTPServer(("127.0.0.1", 0), _StubHandler)
    # shutdown() returns only at serve_forever's next poll, so the 0.5s default
    # poll interval added half a second to every test's teardown.
    thread = Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    _StubHandler.routes = {}
    _StubHandler.get_routes = {
        INDEX_STATUS: (200, _index_status(HEALTHY_INDEXES)),
        "/readyz": (200, _readyz(HEALTHY_INDEX_COUNTS)),
    }
    _StubHandler.requests = []
    _StubHandler.stamp = "0.14"
    yield server, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_run_probe_sends_the_bearer_token_and_query_path(stub_server):
    _, base = stub_server
    _StubHandler.routes = {
        "/graphs/council/query": (200, {"rows": [{"m.slug": "x"}], "row_count": 1})
    }

    result = run_probe(
        base, "council", "t", contract="0.14"
    )  # pragma: allowlist secret

    assert result["row_count"] == 1
    [seen] = _StubHandler.requests
    assert seen["path"] == "/graphs/council/query"
    assert seen["authorization"] == "Bearer t"
    assert seen["body"]["params"] == {}
    assert "match" in seen["body"]["query"]


def test_run_probe_sends_the_contract_it_is_given(stub_server):
    """omnigraph-server answers 400 to a protected request without it."""
    _, base = stub_server
    _StubHandler.stamp = "0.13"
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}

    run_probe(base, "council", "t", contract="0.13")  # pragma: allowlist secret

    [seen] = _StubHandler.requests
    assert seen["http_api"] == ["0.13"]


@pytest.mark.parametrize("contract", ["0.13", "0.14"])
def test_the_contract_is_discovered_from_healthz(stub_server, contract):
    _, base = stub_server
    _StubHandler.stamp = contract

    assert discover_contract(base) == contract
    [seen] = _StubHandler.requests
    assert (seen["method"], seen["path"]) == ("HEAD", "/healthz")


@pytest.mark.parametrize(
    ("stamp", "found"),
    [(None, "none"), ("0.15", "0.15"), (["0.14", "0.14"], "0.14, 0.14")],
    ids=["unstamped", "unsupported", "repeated"],
)
def test_healthz_without_one_supported_contract_fails_the_probe(
    stub_server, stamp, found
):
    """A server on a contract this probe doesn't speak, or something
    answering in the server's place, is named rather than queried.
    """
    _, base = stub_server
    _StubHandler.stamp = stamp

    with pytest.raises(ProbeError, match=rf"announced Omnigraph-Http-Api: {found};"):
        discover_contract(base)


def test_a_healthz_refusing_head_fails_the_probe_with_its_status(stub_server):
    _, base = stub_server
    _StubHandler.routes = {"/healthz": (405, {})}

    with pytest.raises(ProbeError, match=r"HEAD .*/healthz failed: HTTP 405"):
        discover_contract(base)


def test_an_unreachable_healthz_fails_the_probe():
    with pytest.raises(ProbeError, match=r"HEAD .*/healthz failed"):
        discover_contract("http://127.0.0.1:1")  # nothing listens on port 1


def test_a_contract_mismatch_is_reported_apart_from_an_auth_failure(stub_server):
    """Both are refusals of a healthy graph, with different remedies: one is a
    server that changed contract since /healthz answered, the other a
    credential. The body is the 0.14.0 server's own.
    """
    _, base = stub_server
    _StubHandler.stamp = "0.14"
    _StubHandler.routes = {
        "/graphs/council/query": (
            400,
            {
                "error": (
                    "exactly one omnigraph-http-api header with value 0.14 is required"
                ),
                "code": "api_contract_mismatch",
            },
        )
    }

    with pytest.raises(ProbeError, match=r"refused Omnigraph-Http-Api: 0\.13"):
        run_probe(base, "council", "t", contract="0.13")  # pragma: allowlist secret

    _StubHandler.routes = {
        "/graphs/council/query": (
            401,
            {"error": "invalid bearer token", "code": "unauthorized"},
        )
    }
    with pytest.raises(ProbeError, match="HTTP 401") as excinfo:
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret
    assert "refused Omnigraph-Http-Api" not in str(excinfo.value)


def test_a_success_stamped_with_another_contract_is_a_failure(stub_server):
    _, base = stub_server
    _StubHandler.stamp = "0.14"
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}

    with pytest.raises(
        ProbeError, match=r"stamped Omnigraph-Http-Api: 0\.14, not 0\.13"
    ):
        run_probe(base, "council", "t", contract="0.13")  # pragma: allowlist secret


def test_an_unstamped_success_is_a_failure(stub_server):
    """Both supported servers stamp every response, so a 2xx without one came
    from something answering in the server's place.
    """
    _, base = stub_server
    _StubHandler.stamp = None
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}

    with pytest.raises(ProbeError, match=r"stamped Omnigraph-Http-Api: none"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


def test_a_blocked_graph_fails_the_probe(stub_server):
    """0.12+ answers 503 graph_unavailable for a graph that failed to open,
    where 0.11 answered 404. Either way council is down.
    """
    _, base = stub_server
    _StubHandler.stamp = "0.13"
    _StubHandler.routes = {
        "/graphs/council/query": (
            503,
            {"error": "graph is unavailable", "code": "graph_unavailable"},
        )
    }

    with pytest.raises(ProbeError, match=r"HTTP 503.*graph_unavailable"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


def test_run_probe_targets_the_graph_id_it_is_given(stub_server):
    """The acceptance test this task names: point it at a graph id that does
    not exist and confirm the probe fails for that reason.
    """
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}

    with pytest.raises(ProbeError, match="HTTP 404"):
        run_probe(
            base, "does-not-exist", "t", contract="0.14"
        )  # pragma: allowlist secret


def test_run_probe_raises_on_a_server_error(stub_server):
    _, base = stub_server
    _StubHandler.routes = {
        "/graphs/council/query": (
            500,
            {"error": "policy denied action 'read'", "code": "denied"},
        )
    }

    with pytest.raises(ProbeError, match="policy denied action"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


def test_run_probe_rejects_a_non_json_2xx_body(stub_server):
    """A 200 with the wrong shape is a misrouted request, not a working probe —
    e.g. an HTML page from a proxy in front of the real server.
    """
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (200, "<html>not json</html>")}

    with pytest.raises(ProbeError, match="non-JSON body"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


def test_run_probe_rejects_a_2xx_body_missing_rows(stub_server):
    """A 200 whose body is JSON but not a query response — same failure mode
    as the non-JSON case, one layer further in.
    """
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (200, {"ok": True})}

    with pytest.raises(ProbeError, match="unexpected body shape"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


@pytest.mark.parametrize(
    "malformed_rows",
    [
        None,  # {"rows": null, ...} — a present-but-empty key
        "ok",  # {"rows": "ok", ...} — present, wrong type
    ],
)
def test_run_probe_rejects_rows_that_is_not_a_list(stub_server, malformed_rows):
    """`rows` present but the wrong shape must fail the same as a missing
    key — a presence-only check would let a proxy-shaped 2xx through.
    """
    _, base = stub_server
    _StubHandler.routes = {
        "/graphs/council/query": (200, {"rows": malformed_rows, "row_count": 1})
    }

    with pytest.raises(ProbeError, match="unexpected body shape"):
        run_probe(base, "council", "t", contract="0.14")  # pragma: allowlist secret


def test_run_probe_raises_when_the_server_is_unreachable():
    with pytest.raises(ProbeError, match="failed"):
        run_probe(
            "http://127.0.0.1:1",  # nothing listens on port 1
            "council",
            "t",  # pragma: allowlist secret
            contract="0.14",
        )


def test_main_fails_closed_on_missing_env(monkeypatch):
    monkeypatch.delenv("OMNIGRAPH_SERVER_ADDR", raising=False)
    monkeypatch.delenv("OMNIGRAPH_BEARER_TOKEN", raising=False)

    assert main() == 1


def test_main_succeeds_end_to_end(stub_server, monkeypatch):
    _, base = stub_server
    _StubHandler.routes = {
        "/graphs/council/query": (200, {"rows": [{"m.slug": "x"}], "row_count": 1})
    }
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    assert main() == 0
    # The contract first, then council's index report (so an incompatible
    # index is named before the search query's 409 can end the run), then TWO
    # queries, not one: the ordinary read and the full-text read are separate
    # failure modes and the probe has to exercise both. Then the server's
    # counts over every graph.
    healthz, index_status, ordinary, search, readyz = _StubHandler.requests
    assert (healthz["method"], healthz["path"]) == ("HEAD", "/healthz")
    assert (index_status["method"], index_status["path"]) == ("GET", INDEX_STATUS)
    assert ordinary["path"] == "/graphs/council/query"
    assert search["path"] == "/graphs/council/query"
    assert "search(" not in ordinary["body"]["query"]
    assert search["body"]["query"] == SEARCH_PROBE_QUERY
    assert (readyz["method"], readyz["path"]) == ("GET", "/readyz")


@pytest.mark.parametrize("contract", ["0.13", "0.14"])
def test_main_follows_the_servers_contract(stub_server, monkeypatch, contract):
    """The same probe passes against a 0.13 and a 0.14 server, so the
    ConfigMap swapping before the server pod rolls costs no failed runs.
    """
    _, base = stub_server
    _StubHandler.stamp = contract
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    assert main() == 0
    queries = [r for r in _StubHandler.requests if r["method"] == "POST"]
    assert [r["http_api"] for r in queries] == [[contract], [contract]]


def test_main_fails_when_healthz_names_an_unsupported_contract(
    stub_server, monkeypatch
):
    _, base = stub_server
    _StubHandler.stamp = "0.15"
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret

    assert main() == 1
    assert [r["method"] for r in _StubHandler.requests] == ["HEAD"]


def test_main_fails_when_the_full_text_index_needs_a_rebuild(stub_server, monkeypatch):
    """The regression this probe was extended for.

    On 2026-09-08 CI served every ordinary read happily while refusing every
    `search()` with HTTP 409 `full_text_index_rebuild_required`, because it had
    been skipped in the Lance 11 analyzer rebuild. The old probe passed
    throughout. A stub that answers the first call and refuses the second is
    that exact shape, and it must now exit non-zero.
    """
    _, base = stub_server
    calls = {"n": 0}
    ok = (200, {"rows": [{"m.slug": "x"}], "row_count": 1})
    refused = (
        409,
        {
            "error": "full-text index 'content_idx' requires rebuild: "
            "analyzer certificate is missing",
            "code": "full_text_index_rebuild_required",
        },
    )

    class _Routes:
        def get(self, key: str, default: Any, /) -> Any:
            if key != "/graphs/council/query":
                return default
            calls["n"] += 1
            return ok if calls["n"] == 1 else refused

    _StubHandler.routes = _Routes()
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    assert main() == 1
    assert calls["n"] == 2  # it really did reach the search call


def test_search_probe_tolerates_zero_hits(stub_server, monkeypatch):
    """An empty result is a legitimate answer, not a failure.

    Asserting on hit count would fail forever on an empty or freshly-cut-over
    graph. What the probe asserts is that the full-text path ANSWERS — the
    failure mode is a refusal, not a wrong result.
    """
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    assert main() == 0


def test_main_fails_on_a_probe_failure(stub_server, monkeypatch):
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (500, {"error": "boom"})}
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret

    assert main() == 1


def test_active_deadline_is_derived_from_the_probe_query_list():
    """The deadline must track the number of queries, not sit at a literal.

    This is the regression Copilot caught on #5801: adding the search probe
    doubled worst-case client time (15s -> 30s) against a hardcoded
    `activeDeadlineSeconds = 60`, silently halving the headroom left for pod
    scheduling and interpreter start. Deriving it means a third probe widens
    the deadline instead of eating that headroom. The contract discovery
    before the queries is one more call.
    """
    assert len(PROBE_QUERIES) + 1 + INDEX_CHECK_CALLS == PROBE_HTTP_CALLS
    assert (
        PROBE_HTTP_CALLS * HTTP_TIMEOUT_SECONDS + PROBE_STARTUP_BUDGET_SECONDS
    ) == PROBE_ACTIVE_DEADLINE_SECONDS
    # The startup budget has to survive the worst case, or the backstop fires
    # on a slow node instead of on a wedged run.
    assert PROBE_STARTUP_BUDGET_SECONDS > 0
    assert PROBE_HTTP_CALLS * HTTP_TIMEOUT_SECONDS < PROBE_ACTIVE_DEADLINE_SECONDS


def test_probe_queries_covers_both_read_paths():
    """Ordinary and full-text reads fail independently; both must be probed."""
    labels = [label for label, _ in PROBE_QUERIES]
    assert labels == ["ordinary", "search"]
    ordinary, search = (query for _, query in PROBE_QUERIES)
    assert "search(" not in ordinary
    assert "search(" in search


def test_the_index_report_is_read_as_the_probe_with_its_contract(stub_server):
    """The route is gated by `read` on `main`, which svc-witan-probe holds."""
    _, base = stub_server

    counts = check_graph_indexes(
        base, "council", "t", contract="0.14"
    )  # pragma: allowlist secret

    assert counts == {"current": 1, "lagging": 1, "unsupported": 1}
    [seen] = _StubHandler.requests
    assert seen["path"] == INDEX_STATUS
    assert seen["authorization"] == "Bearer t"
    assert seen["http_api"] == ["0.14"]


INCOMPATIBLE_MESSAGE = (
    "full-text index 'content_idx' requires rebuild: run omnigraph "
    "index rebuild --kind full-text"
)


def test_an_incompatible_index_fails_the_probe_by_name(
    stub_server, monkeypatch, caplog
):
    """The failure names the index and carries omnigraph's own remedy, so the
    person paged does not have to run `index status` to learn what broke. The
    queries answer here, so only the index report can fail the run.
    """
    _, base = stub_server
    report = _index_status(
        [
            *HEALTHY_INDEXES,
            _index(
                "incompatible",
                "title",
                reason="full_text_index_rebuild_required",
                message=INCOMPATIBLE_MESSAGE,
            ),
        ]
    )
    _StubHandler.get_routes[INDEX_STATUS] = (200, report)
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}
    named = f"node:Memory.title full_text incompatible: {INCOMPATIBLE_MESSAGE}"

    with pytest.raises(ProbeError) as excinfo:
        check_graph_indexes(
            base, "council", "t", contract="0.14"
        )  # pragma: allowlist secret
    assert named in str(excinfo.value)
    assert "node:Memory.content" not in str(excinfo.value)  # lagging, not named

    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)
    with caplog.at_level("ERROR", logger="check-council-health"):
        assert main() == 1
    assert named in caplog.text


def test_an_incompatible_content_index_is_named_before_the_search_refuses(
    stub_server, monkeypatch, caplog
):
    """The search query hits `Memory.content`. Were the report read after the
    queries, its 409 would end the run and the index would go unnamed.
    """
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (
        200,
        _index_status(
            [_index("incompatible", "content", message=INCOMPATIBLE_MESSAGE)]
        ),
    )
    _StubHandler.routes = {
        "/graphs/council/query": (
            409,
            {"error": INCOMPATIBLE_MESSAGE, "code": "full_text_index_rebuild_required"},
        )
    }
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    with caplog.at_level("ERROR", logger="check-council-health"):
        assert main() == 1
    assert "node:Memory.content full_text incompatible" in caplog.text
    assert not [r for r in _StubHandler.requests if r["method"] == "POST"]


@pytest.mark.parametrize("state", ["missing", "lagging", "unbuildable", "unsupported"])
def test_index_states_that_only_cost_a_scan_pass(stub_server, state):
    """Answers are the same in these states. A full-text index reads `lagging`
    after every write until it is rebuilt, which is its steady state. A type
    that was empty at the last build reads `missing` after its first write
    until the next maintenance window's `optimize` (observed on 0.18.0).
    """
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (
        200,
        _index_status([_index(state)]),
    )

    assert check_graph_indexes(
        base, "council", "t", contract="0.14"
    ) == {  # pragma: allowlist secret
        state: 1
    }


@pytest.mark.parametrize(
    "body",
    [
        {"graph_branch": "main"},
        {"indexes": "none"},
        {"indexes": [{"type_key": "node:Memory"}]},
        "<html>not json</html>",
    ],
    ids=["no-indexes", "indexes-not-a-list", "entry-without-state", "html"],
)
def test_an_index_report_of_the_wrong_shape_fails_the_probe(stub_server, body):
    """A report the probe cannot read is not a clean report."""
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (200, body)

    with pytest.raises(ProbeError, match="body"):
        check_graph_indexes(
            base, "council", "t", contract="0.14"
        )  # pragma: allowlist secret


NO_ROUTE = {
    "error": "no route matches the request path",
    "code": "not_found",
    "disposition": {"effects": "none", "action": "fix"},
}


def test_a_server_without_the_index_route_reports_no_counts(stub_server):
    """0.17.1, the image the fmt14 rollback serves, has no index-status route
    and announces the same contract as 0.18.0 (both say 0.14), so the 404 is
    the only sign. The body is what a local 0.17.1 server returned.
    """
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (404, NO_ROUTE)

    assert (
        check_graph_indexes(
            base, "council", "t", contract="0.14"
        )  # pragma: allowlist secret
        == {}
    )


def test_a_rolled_back_server_still_has_its_queries_probed(
    stub_server, monkeypatch, caplog
):
    """After a rollback to 0.17.1 the probe keeps testing both reads, and its
    /readyz has no index_counts, so both summaries read unreported.
    """
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (404, NO_ROUTE)
    _StubHandler.get_routes["/readyz"] = (200, {"ready": True, "status": "serving"})
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    with caplog.at_level("INFO", logger="check-council-health"):
        assert main() == 0
    assert len([r for r in _StubHandler.requests if r["method"] == "POST"]) == 2
    assert "graph_indexes=unreported server_indexes=unreported" in caplog.text


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_a_refused_index_report_fails_the_probe(stub_server, status):
    """Only a 404 means the route isn't there; any other refusal is a fault."""
    _, base = stub_server
    _StubHandler.get_routes[INDEX_STATUS] = (status, {"error": "refused"})

    with pytest.raises(ProbeError, match=rf"GET .*index-status.* HTTP {status}"):
        check_graph_indexes(
            base, "council", "t", contract="0.14"
        )  # pragma: allowlist secret


def test_readyz_counts_are_read_without_the_probe_token(stub_server):
    """/readyz is public; the token has no business on it."""
    _, base = stub_server

    assert check_server_indexes(base, contract="0.14") == HEALTHY_INDEX_COUNTS
    [seen] = _StubHandler.requests
    assert (seen["method"], seen["path"]) == ("GET", "/readyz")
    assert seen["authorization"] is None


def test_an_incompatible_index_on_any_served_graph_fails_the_probe(
    stub_server, monkeypatch, caplog
):
    """A code graph's refused search is an outage the council report can't
    see, and this identity has no read on the code graphs to look by name.
    """
    _, base = stub_server
    counts = {**HEALTHY_INDEX_COUNTS, "incompatible": 2}
    _StubHandler.get_routes["/readyz"] = (200, _readyz(counts))
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}

    with pytest.raises(ProbeError, match=r"counts 2 incompatible index"):
        check_server_indexes(base, contract="0.14")

    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)
    with caplog.at_level("ERROR", logger="check-council-health"):
        assert main() == 1
    assert "counts 2 incompatible index" in caplog.text


def test_a_readyz_that_is_not_serving_fails_the_probe(stub_server):
    """503 while loading or draining. The Service has no endpoints then, so
    the queries would have failed first; this only names it if they did not.
    """
    _, base = stub_server
    _StubHandler.get_routes["/readyz"] = (503, {"ready": False, "status": "loading"})

    with pytest.raises(ProbeError, match=r"GET .*/readyz failed: HTTP 503"):
        check_server_indexes(base, contract="0.14")


def test_a_readyz_stamped_with_another_contract_fails_the_probe(stub_server):
    _, base = stub_server

    with pytest.raises(ProbeError, match=r"/readyz returned HTTP 200 stamped"):
        check_server_indexes(base, contract="0.13")


def test_readyz_counts_that_are_not_integers_fail_the_probe(stub_server):
    _, base = stub_server
    body = _readyz(HEALTHY_INDEX_COUNTS)
    body["index_counts"] = {**HEALTHY_INDEX_COUNTS, "incompatible": "2"}
    _StubHandler.get_routes["/readyz"] = (200, body)

    with pytest.raises(ProbeError, match="with index_counts"):
        check_server_indexes(base, contract="0.14")


def test_missing_indexes_on_other_graphs_pass(stub_server):
    """A code graph indexed for the first time reads `missing` until the next
    maintenance window builds it: a scan, not an outage.
    """
    _, base = stub_server
    counts = {**HEALTHY_INDEX_COUNTS, "missing": 9, "unbuildable": 1}
    _StubHandler.get_routes["/readyz"] = (200, _readyz(counts))

    assert check_server_indexes(base, contract="0.14") == counts


def test_readyz_without_counts_yet_passes(stub_server):
    """The server fills index_counts from a background probe after startup."""
    _, base = stub_server
    _StubHandler.get_routes["/readyz"] = (200, {"ready": True, "status": "serving"})

    assert check_server_indexes(base, contract="0.14") == {}


def test_main_logs_both_index_summaries(stub_server, monkeypatch, caplog):
    _, base = stub_server
    _StubHandler.routes = {"/graphs/council/query": (200, {"rows": [], "row_count": 0})}
    monkeypatch.setenv("OMNIGRAPH_SERVER_ADDR", base)
    monkeypatch.setenv("OMNIGRAPH_BEARER_TOKEN", "t")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGRAPH_GRAPH_ID", raising=False)

    with caplog.at_level("INFO", logger="check-council-health"):
        assert main() == 0
    assert "graph_indexes=current:1,lagging:1,unsupported:1" in caplog.text
    assert "server_indexes=current:631,missing:0,lagging:328" in caplog.text
