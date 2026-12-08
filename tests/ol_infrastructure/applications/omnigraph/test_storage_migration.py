"""Tests for the storage-format migration script's pure logic.

The two functions here decide *what* gets migrated and *where* it lands, and
both fail silently when they are wrong: a short graph list quietly leaves a
repo's graph behind at the old root, and a botched repoint quietly rebuilds
into a root nobody is serving — with `load` reporting success either way.
The omnigraph calls are faked here; the rehearsal against real 0.17.1 and
0.18.0 binaries is what checks them.
"""

import hashlib
import importlib.util
import json
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from ol_infrastructure.applications.omnigraph.cluster_config import (
    build_cluster_graphs,
    build_cluster_policies,
)

# Loaded by path: the script lives in `scripts/` so it can be mounted into a
# pod as a file, and that directory is deliberately not an importable package.
_SCRIPT = (
    Path(__file__).parents[4]
    / "src"
    / "ol_infrastructure"
    / "applications"
    / "omnigraph"
    / "scripts"
    / "migrate_storage_format.py"
)
_spec = importlib.util.spec_from_file_location("migrate_storage_format", _SCRIPT)
if _spec is None or _spec.loader is None:  # pragma: no cover - path is a constant
    LOAD_MSG = f"could not load the migration script from {_SCRIPT}"
    raise RuntimeError(LOAD_MSG)
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)

REPOS = [
    "https://github.com/mitodl/ol-infrastructure",
    "https://github.com/mitodl/mit-learn",
    "https://github.com/mitodl/agent-kit",
]


def _cluster_yaml(tmp_path: Path, storage: str = "s3://ol-data-witan-ci") -> Path:
    """Build a cluster.yaml with the same code that generates the real one."""
    graphs = build_cluster_graphs(REPOS)
    target = tmp_path / "cluster.yaml"
    target.write_text(
        yaml.dump(
            {
                "version": 1,
                "metadata": {"name": "mitodl-witan-ci"},
                "state": {"backend": "cluster"},
                "storage": storage,
                "graphs": graphs,
                "policies": build_cluster_policies(graphs),
            },
            sort_keys=False,
        )
    )
    return target


def _schema_dir(tmp_path: Path) -> Path:
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    for name in ("schema.pg", "code-schema.pg", "bridge-schema.pg"):
        (schemas / name).write_text("node X { slug: String @key }\n")
    return schemas


def test_graph_ids_match_what_the_cluster_declares(tmp_path: Path) -> None:
    """Enumerated from the config, never re-derived from `managed_repos` — the
    `code-<repo>` ids are derived values, and rebuilding that list by hand is
    how a repo gets left behind at the old root.
    """
    expected = {
        graph: spec["schema"] for graph, spec in build_cluster_graphs(REPOS).items()
    }

    found = migrate.graph_schemas_from_cluster_config(_cluster_yaml(tmp_path))

    assert found == expected
    assert found["council"] == "schema.pg"
    assert found["code-bridge"] == "bridge-schema.pg"


def test_policy_names_are_not_mistaken_for_graphs(tmp_path: Path) -> None:
    """`policies:` sits directly below `graphs:` and its entries are indented
    identically. Reading them as graph ids would send the migration looking for
    stores named `memory_rules`.
    """
    found = migrate.graph_schemas_from_cluster_config(_cluster_yaml(tmp_path))

    assert not [g for g in found if g.endswith("_rules")]


def test_repoint_rewrites_only_the_storage_line(tmp_path: Path) -> None:
    """The rebuilt config must declare the same graphs at the new root."""
    config = migrate.build_rebuild_config(
        _cluster_yaml(tmp_path),
        tmp_path / "rebuild",
        _schema_dir(tmp_path),
        "s3://ol-data-witan-ci/fmt6",
    )

    lines = config.read_text().splitlines()
    assert "storage: s3://ol-data-witan-ci/fmt6" in lines
    assert "storage: s3://ol-data-witan-ci" not in lines
    # The graph declarations must survive verbatim — same ids, same schemas.
    assert sorted(migrate.graph_schemas_from_cluster_config(config)) == sorted(
        build_cluster_graphs(REPOS)
    )
    assert config.read_text().count("schema:") == len(build_cluster_graphs(REPOS))


def test_schemas_are_staged_beside_the_config(tmp_path: Path) -> None:
    """`cluster apply` resolves `schema:` relative to the config directory, so
    the rebuild fails at the point of no return if these are not there.
    """
    rebuild = tmp_path / "rebuild"

    migrate.build_rebuild_config(
        _cluster_yaml(tmp_path), rebuild, _schema_dir(tmp_path), "s3://b/fmt6"
    )

    assert (rebuild / "schema.pg").exists()
    assert (rebuild / "code-schema.pg").exists()
    assert (rebuild / "bridge-schema.pg").exists()


@pytest.mark.parametrize(
    "bad_root",
    [
        "",
        "s3://ol-data-witan-ci/fmt<N>",  # unsubstituted placeholder
        "s3://ol-data-witan-ci",  # the root it is migrating away from
        "s3://ol-data-witan-ci/scratch",  # not a format-versioned prefix
        "/ol-data-witan-ci/fmt6",  # not an S3 URI
    ],
)
def test_a_root_that_is_not_fmt_n_is_refused(tmp_path: Path, bad_root: str) -> None:
    """The empty case is the one that matters most. `cluster validate` accepts a
    blank `storage:`, and the repoint check compares against
    `f"storage: {new_root}"` — which for an empty root is the very line it
    would be rejecting, so it would pass its own guard. `<` and `>` are legal
    in S3 keys, so an unsubstituted `fmt<N>` becomes a real prefix.
    """
    with pytest.raises(SystemExit):
        migrate.build_rebuild_config(
            _cluster_yaml(tmp_path),
            tmp_path / "rebuild",
            _schema_dir(tmp_path),
            bad_root,
        )


def test_a_config_with_no_storage_line_is_refused(tmp_path: Path) -> None:
    """A renamed or moved `storage:` key means the repoint silently did
    nothing, and the rebuild would land at whatever the config already said.
    """
    source = _cluster_yaml(tmp_path)
    source.write_text(
        "\n".join(
            line
            for line in source.read_text().splitlines()
            if not line.startswith("storage:")
        )
    )

    with pytest.raises(SystemExit, match="was not repointed"):
        migrate.build_rebuild_config(
            source, tmp_path / "rebuild", _schema_dir(tmp_path), "s3://b/fmt6"
        )


def _completed(argv: list[str], stdout: str = "", returncode: int = 0) -> Any:
    return migrate.subprocess.CompletedProcess(argv, returncode, stdout, "")


# `snapshot --json` as omnigraph 0.18.0 prints it, trimmed to two tables.
# 0.17.1 prints the same keys.
SNAPSHOT_JSON = {
    "graph_branch": "main",
    "graph_manifest_version": 5,
    "internal_schema_version": 20,
    "datasets": [
        {
            "entity_kind": "edge",
            "type_name": "Supersedes",
            "dataset_path": "edges/0000000000000009-00000000000000bd",
            "published_dataset_version": 1,
            "native_dataset_branch": None,
            "entity_count": 0,
        },
        {
            "entity_kind": "node",
            "type_name": "Memory",
            "dataset_path": "nodes/0000000000000001-00000000000000b5",
            "published_dataset_version": 3,
            "native_dataset_branch": None,
            "entity_count": 41,
        },
    ],
}


def test_snapshot_counts_are_read_per_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verification compares per table. A total-row check would pass a rebuild
    that put every row in the wrong table.
    """
    monkeypatch.setattr(
        migrate, "run", lambda argv, **_: _completed(argv, json.dumps(SNAPSHOT_JSON))
    )

    tables, schema = migrate.read_snapshot("omnigraph", ["--target", "x"])

    assert tables == {"Supersedes": 0, "Memory": 41}
    assert schema == 20


def test_a_snapshot_listing_no_tables_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty list on both sides would compare {} to {} and pass."""
    empty = SNAPSHOT_JSON | {"datasets": []}
    monkeypatch.setattr(
        migrate, "run", lambda argv, **_: _completed(argv, json.dumps(empty))
    )

    with pytest.raises(SystemExit, match="listed no tables"):
        migrate.read_snapshot("omnigraph", ["--target", "x"])


def test_the_old_root_is_read_by_graph_uri_and_the_new_one_through_its_ledger() -> None:
    """A v2 root keeps `graphs/<id>.omni`; a v5 root adds an incarnation ULID
    only its ledger knows, so the new root is addressed by graph id.
    """
    assert migrate.old_graph_target("s3://b/fmt14", "council") == [
        "--target",
        "s3://b/fmt14/graphs/council.omni",
    ]
    assert migrate.new_graph_target("s3://b/fmt20", "council") == [
        "--target",
        "s3://b/fmt20",
        "--graph",
        "council",
    ]


NODE_ROW = '{"type":"Memory","id":"m1","data":{"slug":"m1","title":"t"}}\n'
EDGE_ROW = '{"edge":"Supersedes","id":"[\\"m2\\",\\"m1\\"]","from":"m2","to":"m1"}\n'


def test_a_row_digest_ignores_property_order_but_not_values() -> None:
    """Rows are compared by content, so key order in the export line is noise."""
    key, digest = migrate.row_digest(NODE_ROW)
    reordered = '{"data":{"title":"t","slug":"m1"},"id":"m1","type":"Memory"}'
    changed = '{"type":"Memory","id":"m1","data":{"slug":"m1","title":"u"}}'

    assert key == "node:Memory:m1"
    assert migrate.row_digest(reordered) == (key, digest)
    assert migrate.row_digest(changed)[1] != digest
    assert migrate.row_digest(EDGE_ROW)[0] == 'edge:Supersedes:["m2","m1"]'


def test_rows_are_compared_one_by_one() -> None:
    """Missing, extra and changed rows are each counted, with examples."""
    expected = migrate.fingerprint_rows([NODE_ROW, EDGE_ROW])
    new = [
        '{"type":"Memory","id":"m1","data":{"slug":"m1","title":"changed"}}\n',
        '{"type":"Memory","id":"m9","data":{"slug":"m9","title":"t"}}\n',
    ]

    report = migrate.compare_rows(expected, new)

    assert report["ok"] is False
    assert (report["missing"], report["extra"], report["changed"]) == (1, 1, 1)
    assert report["missing_examples"] == ['edge:Supersedes:["m2","m1"]']
    assert report["extra_examples"] == ["node:Memory:m9"]
    assert report["changed_examples"] == ["node:Memory:m1"]
    assert migrate.compare_rows(expected, [EDGE_ROW, NODE_ROW])["ok"] is True


# Past the ~64 KiB a Linux pipe buffers, so a child writing this much to
# stderr blocks until someone reads it.
LOUD_STDERR_BYTES = 256 * 1024


def test_a_streamed_command_that_floods_stderr_does_not_deadlock() -> None:
    """Reading stderr only after stdout ends deadlocks a child that fills the
    stderr pipe first: it blocks on that write and never closes stdout.
    """
    script = (
        "import sys; "
        f"sys.stderr.write('x' * {LOUD_STDERR_BYTES}); sys.stderr.flush(); "
        "print('row')"
    )
    lines: list[str] = []
    reader = threading.Thread(
        target=lambda: lines.extend(
            migrate.stream_lines([sys.executable, "-c", script])
        ),
        daemon=True,
    )
    reader.start()
    reader.join(timeout=30)

    assert not reader.is_alive(), "stream_lines deadlocked on a full stderr pipe"
    assert lines == ["row\n"]


def test_an_export_carrying_a_row_twice_is_refused() -> None:
    """A duplicate key would hide a missing row behind its twin."""
    with pytest.raises(SystemExit, match="twice"):
        migrate.fingerprint_rows([NODE_ROW, NODE_ROW])


def test_an_export_short_of_its_snapshot_stops_before_the_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`export` exiting 0 over a truncated stream is caught before anything is
    written to the new root.
    """

    def fake_run(argv: list[str], stdout_path: Path | None = None, **_: Any) -> Any:
        if argv[1] == "snapshot":
            return _completed(argv, json.dumps(SNAPSHOT_JSON))
        assert stdout_path is not None
        stdout_path.write_text(NODE_ROW)
        return _completed(argv)

    monkeypatch.setattr(migrate, "run", fake_run)

    with pytest.raises(SystemExit, match="holds 1 rows, the snapshot counts 41"):
        migrate.baseline_and_export("omnigraph", "s3://b/fmt14", ["council"], tmp_path)


def _bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledgers: list[bytes | None]
) -> list[list[str]]:
    """Run ``bootstrap`` with every omnigraph call and the ledger read faked."""
    calls: list[list[str]] = []
    rebuild_dir = tmp_path / "rebuild"
    rebuild_dir.mkdir()
    (rebuild_dir / "memory.policy.yaml").write_text("groups: {}\n")

    def fake_run(argv: list[str], **_: Any) -> Any:
        calls.append(argv)
        if argv[1:3] == ["cluster", "status"]:
            return _completed(argv, json.dumps({"lock_id": None}))
        return _completed(argv)

    reads = iter(ledgers)
    monkeypatch.setattr(migrate, "run", fake_run)
    monkeypatch.setattr(migrate, "build_rebuild_config", lambda *_: rebuild_dir)
    monkeypatch.setattr(migrate, "read_root_object", lambda *_: next(reads))
    migrate.bootstrap(
        "omnigraph",
        "s3://b/fmt20",
        rebuild_dir,
        tmp_path / "cluster.yaml",
        tmp_path / "schemas",
        "svc-witan-admin",
        tmp_path / "tokens.json",
        "render-policy-groups.py",
        "us-east-1",
    )
    return calls


def test_the_bootstrap_applies_once_and_checks_lock_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.18's apply releases admission on its own, so the Job only checks that
    nothing is held; there is no unlock step to take.
    """
    calls = _bootstrap(tmp_path, monkeypatch, [None, b'{"version": 5}'])

    steps = [argv[2] if argv[1] == "cluster" else argv[1] for argv in calls]
    assert steps[1:] == ["validate", "apply", "status"]
    assert calls[0][1] == "render-policy-groups.py"
    assert calls[2][3:5] == ["--target", "s3://b/fmt20"]
    assert calls[2][-3:] == ["--as", "svc-witan-admin", "--json"]


def test_the_bootstrap_refuses_a_root_that_already_has_a_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-run would merge the export into what the last run left."""
    with pytest.raises(SystemExit, match="already exists"):
        _bootstrap(tmp_path, monkeypatch, [b'{"version": 5}'])


def test_the_bootstrap_refuses_a_ledger_0_18_cannot_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.18 refuses a v2 ledger at boot, so the Job refuses it first."""
    with pytest.raises(SystemExit, match="v2 ledger"):
        _bootstrap(tmp_path, monkeypatch, [None, b'{"version": 2}'])


def test_a_root_left_locked_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's first boot on the new root is refused by any lock."""
    lock_id = "01M996SGJN76C2B3J3MN4AAKR7"
    monkeypatch.setattr(
        migrate,
        "run",
        lambda argv, **_: _completed(argv, json.dumps({"lock_id": lock_id})),
    )

    with pytest.raises(SystemExit, match=lock_id):
        migrate.require_unlocked("omnigraph", "s3://b/fmt20", "the bootstrap apply")


def test_a_ulid_is_canonical() -> None:
    """The served optimize refuses an operation id that is not a canonical ULID."""
    first = migrate.mint_ulid()

    assert len(first) == 26
    assert set(first) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    assert first[0] in "01234567"


def _FakeServer(answers: list[tuple[int, dict[str, Any]]]) -> Any:  # noqa: N802
    """Return a LoopbackServer whose requests are answered from a list."""
    server = migrate.LoopbackServer("http://127.0.0.1:1", {"svc-witan-admin": "t"})
    server.requests = []

    def call(_actor: str, method: str, path: str, *_: Any, **__: Any) -> Any:
        server.requests.append((method, path))
        return answers.pop(0)

    server.call = call
    return server


def _operation(state: str, datasets: list[dict[str, Any]] | None = None) -> Any:
    outcome = {"kind": "optimize", "datasets": datasets or []}
    return {"operation": {"state": state, "outcome": outcome}}


def test_a_served_optimize_is_polled_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The index build: the deferred or failed tables come back, the rest
    do not.
    """
    monkeypatch.setattr(migrate.time, "sleep", lambda _: None)
    deferred = {"type_key": "node:Memory", "outcome": "deferred", "reason": "x"}
    server = _FakeServer(
        [
            (202, _operation("accepted")),
            (200, _operation("running")),
            (
                200,
                _operation(
                    "succeeded",
                    [{"type_key": "node:Task", "outcome": "optimized"}, deferred],
                ),
            ),
        ]
    )

    assert server.optimize("svc-witan-admin", "council") == [deferred]
    assert server.requests[0] == ("POST", "/graphs/council/operations/optimize")
    assert [method for method, _ in server.requests[1:]] == ["GET", "GET"]


def test_a_served_optimize_that_failed_stops_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An index build that did not finish leaves search on unindexed tables."""
    monkeypatch.setattr(migrate.time, "sleep", lambda _: None)
    server = _FakeServer([(202, _operation("accepted")), (200, _operation("failed"))])

    with pytest.raises(SystemExit, match="ended failed"):
        server.optimize("svc-witan-admin", "council")


def test_a_refused_load_stops_the_job(tmp_path: Path) -> None:
    """A batch the server refused is rows missing from the new root."""
    batch = tmp_path / "council.jsonl"
    batch.write_text(NODE_ROW)
    refused = {"code": "resource_limit", "disposition": {"effects": "none"}}
    server = _FakeServer([(413, refused)])

    with pytest.raises(SystemExit, match="413"):
        server.load("svc-witan-admin", "council", batch)
    assert server.requests == [
        ("POST", "/graphs/council/load/ndjson?mode=merge"),
    ]


def test_an_index_that_is_not_current_is_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`unsupported` is a schema fact; `missing` after the optimize is a fault."""
    status = {
        "indexes": [
            {"type_key": "node:Memory", "property": "slug", "kind": "btree"}
            | {"state": "current"},
            {"type_key": "edge:Supersedes", "property": "confidence"}
            | {"kind": "btree", "state": "unsupported"},
            {"type_key": "node:Memory", "property": "content"}
            | {"kind": "full_text", "state": "missing"},
        ]
    }
    monkeypatch.setattr(
        migrate, "run", lambda argv, **_: _completed(argv, json.dumps(status))
    )

    assert migrate.index_problems("omnigraph", "s3://b/fmt20", "council") == [
        "node:Memory.content (full_text): missing"
    ]


def _search_answers(answers: dict[str, list[str] | None]) -> Any:
    def fake_run(argv: list[str], **_: Any) -> Any:
        term = json.loads(argv[argv.index("--params") + 1])["q"]
        slugs = answers[term]
        if slugs is None:
            return migrate.subprocess.CompletedProcess(
                argv, 1, "", "full-text index requires rebuild"
            )
        return _completed(argv, json.dumps({"rows": [{"m.slug": s} for s in slugs]}))

    return fake_run


def test_the_stem_pairs_pass_when_each_pair_ranks_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BM25 stems both terms of a pair to one token, so both rank alike."""
    terms = ("cluster", "clusters", "write", "writes", "migration", "migrations")
    same: dict[str, list[str] | None] = {term: ["a", "b"] for term in terms}
    monkeypatch.setattr(migrate, "run", _search_answers(same))

    assert migrate.bm25_stem_pairs("omnigraph", "s3://b/fmt20")["ok"] is True


def test_the_stem_pairs_fail_on_a_difference_an_empty_result_or_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failure is recorded, not raised, so the verdict lists them all."""
    answers: dict[str, list[str] | None] = {
        "cluster": ["a", "b"],
        "clusters": ["b", "a"],
        "write": [],
        "writes": [],
        "migration": None,
        "migrations": ["a"],
    }
    monkeypatch.setattr(migrate, "run", _search_answers(answers))

    result = migrate.bm25_stem_pairs("omnigraph", "s3://b/fmt20")

    assert result["ok"] is False
    assert "'cluster' and 'clusters' rank differently" in result["problems"]
    assert "search for 'write' returned no rows" in result["problems"]
    assert (
        "search for 'migration' failed: full-text index requires rebuild"
        in result["problems"]
    )


def _verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after: dict[str, int],
    before: dict[str, int],
) -> tuple[dict[str, Any], list[str]]:
    """Run ``verify`` with the snapshot faked and every row matching."""
    (tmp_path / "council.rows.json").write_text(
        json.dumps(migrate.fingerprint_rows([NODE_ROW]))
    )
    monkeypatch.setattr(migrate, "read_snapshot", lambda *_: (after, 20))
    monkeypatch.setattr(migrate, "stream_lines", lambda _: iter([NODE_ROW]))
    monkeypatch.setattr(migrate, "index_problems", lambda *_: [])
    report, formats, failed = migrate.verify(
        "omnigraph",
        "s3://b/fmt20",
        ["council"],
        {"council": before},
        tmp_path,
        {"council": []},
        {"council": {}},
    )
    assert formats == {"council": 20}
    return report, failed


def test_verify_fails_a_short_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every table has to match the baseline exactly."""
    report, failed = _verify(
        tmp_path, monkeypatch, {"Memory": 1, "Tagged": 3}, {"Memory": 2, "Tagged": 3}
    )

    assert failed == ["council"]
    assert report["council"]["changed_tables"] == ["Memory"]


def test_verify_accepts_an_empty_table_the_new_schema_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph created before its schema grew a type has no baseline row for
    that table, and the rebuild creates it empty. Found on a real local store
    that predates TaskComment.
    """
    report, failed = _verify(
        tmp_path, monkeypatch, {"Memory": 1, "TaskComment": 0}, {"Memory": 1}
    )

    assert failed == []
    assert report["council"]["new_tables"] == ["TaskComment"]
    assert report["council"]["rows"]["ok"] is True


def test_verify_fails_a_new_table_that_has_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No export can put rows in a table the old graph lacked, so rows there
    mean the rebuild loaded something the baseline never counted.
    """
    report, failed = _verify(
        tmp_path, monkeypatch, {"Memory": 1, "TaskComment": 3}, {"Memory": 1}
    )

    assert failed == ["council"]
    assert report["council"]["changed_tables"] == ["TaskComment"]


@pytest.mark.parametrize(
    ("schema", "actor"),
    [
        ("schema.pg", "svc-witan-admin"),
        ("code-schema.pg", "svc-witan-ci"),
        ("bridge-schema.pg", "svc-witan-ci"),
    ],
)
def test_each_graph_is_loaded_by_the_actor_its_bundle_lets_write_main(
    schema: str, actor: str
) -> None:
    """No group holds `change` on main in all three bundles."""
    assert migrate.load_actor(schema) == actor


def test_a_graph_with_an_unknown_schema_has_no_load_actor() -> None:
    """A new schema needs its load actor named before it can migrate."""
    with pytest.raises(SystemExit, match="no load actor"):
        migrate.load_actor("other-schema.pg")


def test_run_tokens_are_private_and_one_per_actor(tmp_path: Path) -> None:
    """The token map is a bearer credential, so only the Job's user reads it."""
    path = tmp_path / "tokens.json"
    tokens = migrate.write_run_tokens(path, ["svc-witan-ci", "svc-witan-admin"] * 2)

    assert sorted(tokens) == ["svc-witan-admin", "svc-witan-ci"]
    assert json.loads(path.read_text()) == tokens
    assert path.stat().st_mode & 0o777 == 0o600


def test_cutover_instructions_set_both_paired_config_values() -> None:
    """omnigraph:internal_schema_version is required alongside storage_prefix
    (ol-infrastructure's storage.py::validate_internal_schema_version) — the
    printed cutover command has to set both, or the very next `pulumi
    preview` following it fails.
    """
    instructions = migrate.cutover_instructions("fmt6", 6)
    assert "pulumi config set omnigraph:storage_prefix fmt6 " in instructions
    assert "pulumi config set omnigraph:internal_schema_version 6 " in instructions


def test_cutover_instructions_clear_the_migration_knobs() -> None:
    """Clearing migrate_from_image/migrate_to_prefix in the SAME config
    change as the cutover is what __main__.py's own
    `if MIGRATE_TO_PREFIX == STORAGE_PREFIX` guard requires — its error
    message says so, and this is that advice followed.
    """
    instructions = migrate.cutover_instructions("fmt6", 6)
    assert "pulumi config rm omnigraph:migrate_from_image " in instructions
    assert "pulumi config rm omnigraph:migrate_to_prefix " in instructions


def _export(tmp_path: Path, nodes: int, edges: int = 0) -> Path:
    """Build an export shaped like omnigraph's: node records, then edge records."""
    path = tmp_path / "graph.jsonl"
    lines = [
        json.dumps({"type": "Memory", "data": {"slug": f"m-{i}"}}) for i in range(nodes)
    ]
    lines += [
        json.dumps({"edge": "RelatesTo", "from": f"m-{i}", "to": f"m-{i + 1}"})
        for i in range(edges)
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_a_small_export_is_loaded_whole(tmp_path: Path) -> None:
    """The common case stays one load, with no temporary files."""
    export = _export(tmp_path, nodes=10)

    assert migrate.chunk_export(export) == [export]


def test_an_export_over_the_row_cap_is_split(tmp_path: Path) -> None:
    """Omnigraph caps a keyed write at 8,192 rows per table (0.9 onwards), so
    one `load` of a populated graph fails outright.
    """
    export = _export(tmp_path, nodes=migrate.KEYED_ROW_CAP + 100)

    batches = migrate.chunk_export(export)

    assert len(batches) > 1
    for batch in batches:
        rows = [ln for ln in batch.read_text().splitlines() if ln.strip()]
        assert len(rows) <= migrate.KEYED_ROW_CAP
    total = sum(
        len([ln for ln in b.read_text().splitlines() if ln.strip()]) for b in batches
    )
    assert total == migrate.KEYED_ROW_CAP + 100


def test_an_export_over_the_byte_cap_is_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omnigraph 0.13 also caps a keyed write at 32 MiB of parsed rows per
    table, which a few thousand wide rows reach long before the row cap.
    """
    export = _export(tmp_path, nodes=100)
    bound = export.stat().st_size // 3
    monkeypatch.setattr(migrate, "LOAD_BYTE_BATCH", bound)

    batches = migrate.chunk_export(export)

    assert len(batches) == 4
    assert all(b.stat().st_size <= bound for b in batches)
    assert "".join(b.read_text() for b in batches) == export.read_text()


def test_a_row_over_the_byte_bound_gets_a_batch_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row cannot be split; whether it loads is the engine's to say."""
    export = _export(tmp_path, nodes=3)
    monkeypatch.setattr(migrate, "LOAD_BYTE_BATCH", 1)

    batches = migrate.chunk_export(export)

    assert [len(b.read_text().splitlines()) for b in batches] == [1, 1, 1]


def test_every_node_precedes_every_edge_across_batches(tmp_path: Path) -> None:
    """An edge resolves against nodes already persisted or present in the same
    batch; an endpoint in neither fails the whole load with `dst '...' not
    found`. That ordering outranks the row bound.
    """
    export = _export(tmp_path, nodes=migrate.KEYED_ROW_CAP + 10, edges=50)

    seen_edge = False
    for batch in migrate.chunk_export(export):
        for line in batch.read_text().splitlines():
            if not line.strip():
                continue
            if "edge" in json.loads(line):
                seen_edge = True
            else:
                assert not seen_edge, "a node followed an edge across batches"
    assert seen_edge


def test_batch_numbering_continues_across_the_node_and_edge_groups(
    tmp_path: Path,
) -> None:
    """The two groups are written by separate passes, so their numbering has to
    share a counter: restarting it for the edges would have edge batches
    reopening the node batch files and silently dropping every node row.
    """
    export = _export(
        tmp_path, nodes=migrate.KEYED_ROW_CAP + 10, edges=migrate.KEYED_ROW_CAP + 10
    )

    batches = migrate.chunk_export(export)

    assert len(batches) == len({b.name for b in batches}), "a batch file was reused"
    total = sum(
        len([ln for ln in b.read_text().splitlines() if ln.strip()]) for b in batches
    )
    assert total == 2 * (migrate.KEYED_ROW_CAP + 10)


def test_a_format_that_did_not_move_is_reported() -> None:
    """Both images on one format means the outage bought nothing — or the wrong
    image was named as migrate_from_image.
    """
    problems = migrate.check_format_moved({"council": 4}, {"council": 4})

    assert problems
    assert "did not move" in problems[0]


def test_graphs_left_on_different_formats_are_reported() -> None:
    """Cutting over onto a cluster the new binary can only partly open."""
    problems = migrate.check_format_moved(
        {"council": 4, "code-bridge": 4}, {"council": 6, "code-bridge": 4}
    )

    assert problems
    assert "not all on one format" in problems[0]


def test_a_clean_format_move_reports_nothing() -> None:
    """Every graph moved to one new format — the shape a cutover needs."""
    assert not migrate.check_format_moved(
        {"council": 4, "code-bridge": 4}, {"council": 6, "code-bridge": 6}
    )


def test_bucket_is_extracted_from_either_root_shape() -> None:
    """The source root is the bare bucket only before the first cutover; after
    one it carries a prefix. Both must resolve to the same bucket, which is what
    the migration checks instead of containment.
    """
    assert migrate.bucket_of("s3://ol-data-witan-ci") == "ol-data-witan-ci"
    assert migrate.bucket_of("s3://ol-data-witan-ci/fmt5") == "ol-data-witan-ci"


def test_policy_bundles_are_staged_alongside_the_schemas(tmp_path: Path) -> None:
    """The generated cluster.yaml's `policies:` block references
    `./memory.policy.yaml` and friends, which sit in the same baked directory
    as the schemas. Staging only `*.pg` left those unresolvable and
    `omnigraph cluster validate` refused the rebuilt config — after a clean
    16-graph export, at the point of no return, on the first real run.
    """
    schemas = _schema_dir(tmp_path)
    for policy in (
        "memory.policy.yaml",
        "code-graph.policy.yaml",
        "bridge.policy.yaml",
        "server.policy.yaml",
    ):
        (schemas / policy).write_text("version: 1\nrules: []\n")
    rebuild = tmp_path / "rebuild"

    migrate.build_rebuild_config(
        _cluster_yaml(tmp_path), rebuild, schemas, "s3://b/fmt6"
    )

    staged = {p.name for p in rebuild.iterdir()}
    assert {"memory.policy.yaml", "code-graph.policy.yaml"} <= staged
    assert {"schema.pg", "code-schema.pg", "bridge-schema.pg"} <= staged


def test_the_source_cluster_yaml_never_shadows_the_repointed_one(
    tmp_path: Path,
) -> None:
    """The staging copy must not bring the original cluster.yaml across — it
    would overwrite the repointed one and send the rebuild at the OLD root.
    """
    schemas = _schema_dir(tmp_path)
    (schemas / "cluster.yaml").write_text("storage: s3://ol-data-witan-ci\n")
    rebuild = tmp_path / "rebuild"

    config = migrate.build_rebuild_config(
        _cluster_yaml(tmp_path), rebuild, schemas, "s3://b/fmt6"
    )

    assert "storage: s3://b/fmt6" in config.read_text().splitlines()
    assert "storage: s3://ol-data-witan-ci" not in config.read_text().splitlines()


WRITERS = [
    ("omnigraph", "omnigraph-optimize"),
    ("witan", "witan-ci-indexer"),
]
SERVER = ("omnigraph", "omnigraph-server")
WITAN_SERVER = ("witan", "witan-server")


def _deployment(*, replicas: int) -> dict[str, Any]:
    return {
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app.kubernetes.io/name": "omnigraph-server"}},
        }
    }


def _pod(name: str, phase: str) -> dict[str, Any]:
    return {"metadata": {"name": name}, "status": {"phase": phase}}


def _cronjob(*, suspend: bool) -> dict[str, Any]:
    return {"spec": {"suspend": suspend}}


def _job(
    name: str, owner: str, *, active: int | None, finished: str | None = None
) -> dict[str, Any]:
    status: dict[str, Any] = {} if active is None else {"active": active}
    if finished is not None:
        status["conditions"] = [{"type": finished, "status": "True"}]
    return {
        "metadata": {
            "name": name,
            "ownerReferences": [{"kind": "CronJob", "name": owner}],
        },
        "status": status,
    }


class _FakeApi:
    """The API reads the pre-flight makes, answered from dicts.

    The server is scaled down with no pods unless a test says otherwise.
    """

    def __init__(
        self,
        cronjobs: dict[tuple[str, str], dict[str, Any] | None],
        jobs: dict[str, list[dict[str, Any]]],
        deployment: dict[str, Any] | None = None,
        pods: list[dict[str, Any]] | None = None,
    ) -> None:
        self.cronjobs = cronjobs
        self.jobs = jobs
        self.deployment = deployment or _deployment(replicas=0)
        self.pods = pods or []
        self.paths: list[str] = []

    def get(self, path: str) -> dict[str, Any] | None:
        self.paths.append(path)
        parts = path.split("?", maxsplit=1)[0].split("/")
        if parts[1] == "api":
            return {"items": self.pods}
        namespace = parts[5]
        if parts[6] == "deployments":
            return self.deployment
        if parts[6] == "jobs":
            return {"items": self.jobs.get(namespace, [])}
        return self.cronjobs.get((namespace, parts[7]))


def test_a_scaled_down_server_with_no_pods_does_not_block() -> None:
    """Pods are listed by the Deployment's own selector, not a second copy of it."""
    api = _FakeApi({}, {})

    assert not migrate.server_blockers(*SERVER, api.get)
    assert api.paths == [
        "/apis/apps/v1/namespaces/omnigraph/deployments/omnigraph-server",
        "/api/v1/namespaces/omnigraph/pods"
        "?labelSelector=app.kubernetes.io/name%3Domnigraph-server",
    ]


def test_a_server_that_still_declares_replicas_blocks() -> None:
    """Pulumi does not reconcile `replicas`, so something else can scale it up."""
    api = _FakeApi({}, {}, deployment=_deployment(replicas=1))

    assert migrate.server_blockers(*SERVER, api.get) == [
        "deployment omnigraph/omnigraph-server declares 1 replica(s)"
    ]


def test_a_server_pod_blocks_until_its_containers_have_exited() -> None:
    """A Terminating pod is still Running and can commit for its whole grace
    period. Failed and Succeeded are the phases that mean it has exited; an
    evicted pod stays behind as Failed.
    """
    api = _FakeApi(
        {},
        {},
        pods=[
            _pod("omnigraph-server-a", "Running"),
            _pod("omnigraph-server-b", "Failed"),
            _pod("omnigraph-server-c", "Succeeded"),
            _pod("omnigraph-server-d", "Unknown"),
        ],
    )

    assert migrate.server_blockers(*SERVER, api.get) == [
        "pod omnigraph/omnigraph-server-a is Running",
        "pod omnigraph/omnigraph-server-d is Unknown",
    ]


def test_a_missing_server_deployment_blocks() -> None:
    """The server exists everywhere, so not finding it means the wrong name."""
    assert migrate.server_blockers(*SERVER, lambda _: None) == [
        "deployment omnigraph/omnigraph-server not found"
    ]


@pytest.mark.parametrize(
    "bad", ["omnigraph-server", "omnigraph/", "/x", "a/b/c", "", "  "]
)
def test_a_server_without_a_namespace_is_refused(bad: str) -> None:
    """The pre-flight has to be able to address every server it waits on."""
    with pytest.raises(SystemExit):
        migrate.parse_server_deployments(bad)


def test_both_servers_are_parsed() -> None:
    """omnigraph-server and witan-server, as the Job's env names them."""
    assert migrate.parse_server_deployments(
        "omnigraph/omnigraph-server witan/witan-server"
    ) == [SERVER, WITAN_SERVER]


def test_the_preflight_reads_witan_server_as_well() -> None:
    """witan-server left running hangs every write for 150s and loses it, so
    the export waits for it too.
    """
    api = _FakeApi({}, {})

    assert not migrate.current_writer_blockers([], [SERVER, WITAN_SERVER], api.get)
    assert "/apis/apps/v1/namespaces/witan/deployments/witan-server" in api.paths


def test_writer_specs_are_parsed_per_namespace() -> None:
    """The env var the Job is given: space-separated <namespace>/<cronjob>."""
    assert (
        migrate.parse_writer_cronjobs(
            "omnigraph/omnigraph-optimize  witan/witan-ci-indexer"
        )
        == WRITERS
    )


@pytest.mark.parametrize("bad", ["witan-ci-indexer", "witan/", "/x", "a/b/c"])
def test_a_writer_without_a_namespace_is_refused(bad: str) -> None:
    """A writer the pre-flight cannot address is a config error, not a skip."""
    with pytest.raises(SystemExit):
        migrate.parse_writer_cronjobs(bad)


def test_an_unsuspended_writer_blocks() -> None:
    """The case a skipped witan deploy leaves behind: nothing running yet, but
    the next tick would start a writer mid-export.
    """
    blockers = migrate.writer_blockers(
        "witan", "witan-ci-indexer", _cronjob(suspend=False), []
    )

    assert blockers == ["cronjob witan/witan-ci-indexer is not suspended"]


def test_an_active_job_blocks_even_when_suspended() -> None:
    """`suspend` stops the next schedule, not a run already in progress."""
    blockers = migrate.writer_blockers(
        "witan",
        "witan-ci-indexer",
        _cronjob(suspend=True),
        [_job("witan-ci-indexer-29781", "witan-ci-indexer", active=1)],
    )

    assert blockers == ["job witan/witan-ci-indexer-29781 has 1 active pod(s)"]


def test_finished_and_failed_jobs_do_not_block() -> None:
    """A month-old failed Job has no `active` count. Treating it as work in
    progress would hold the outage open until the pre-flight times out.
    """
    jobs = [
        _job(
            "witan-ci-indexer-old-failed",
            "witan-ci-indexer",
            active=None,
            finished="Failed",
        ),
        _job(
            "witan-ci-indexer-done", "witan-ci-indexer", active=0, finished="Complete"
        ),
    ]

    assert not migrate.writer_blockers(
        "witan", "witan-ci-indexer", _cronjob(suspend=True), jobs
    )


def test_a_job_the_controller_has_not_reconciled_blocks() -> None:
    """A CronJob can create a Job just before suspension. Until the Job
    controller fills in its status it reads `status: {}`, and its pod can start
    writing after the pre-flight cleared.
    """
    blockers = migrate.writer_blockers(
        "witan",
        "witan-ci-indexer",
        _cronjob(suspend=True),
        [_job("witan-ci-indexer-29782", "witan-ci-indexer", active=None)],
    )

    assert blockers == ["job witan/witan-ci-indexer-29782 has not finished"]


def test_another_cronjobs_active_job_is_not_attributed() -> None:
    """Jobs are listed per namespace, so ownership decides which writer is busy."""
    jobs = [_job("witan-view-reaper-1", "witan-view-reaper", active=1)]

    assert not migrate.writer_blockers(
        "witan", "witan-ci-indexer", _cronjob(suspend=True), jobs
    )


def test_an_undeclared_writer_does_not_block() -> None:
    """The CI indexer does not exist in an environment with no managed repos."""
    assert not migrate.writer_blockers("witan", "witan-ci-indexer", None, [])


def test_the_preflight_waits_for_a_running_writer_to_finish() -> None:
    """A busy writer is waited out, not treated as a failure."""
    api = _FakeApi(
        cronjobs={
            ("omnigraph", "omnigraph-optimize"): _cronjob(suspend=True),
            ("witan", "witan-ci-indexer"): _cronjob(suspend=True),
        },
        jobs={"witan": [_job("witan-ci-indexer-1", "witan-ci-indexer", active=1)]},
    )
    sleeps: list[float] = []

    def finish_on_first_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        api.jobs["witan"] = [
            _job(
                "witan-ci-indexer-1", "witan-ci-indexer", active=0, finished="Complete"
            )
        ]

    migrate.wait_for_writers(
        WRITERS,
        [SERVER],
        get=api.get,
        wait_seconds=60,
        poll_seconds=5,
        sleep=finish_on_first_sleep,
        clock=lambda: 0.0,
    )

    assert sleeps == [5]


def test_the_preflight_gives_up_naming_every_blocker() -> None:
    """At the deadline the Job exits before exporting, with the whole list."""
    api = _FakeApi(
        cronjobs={
            ("omnigraph", "omnigraph-optimize"): _cronjob(suspend=True),
            ("witan", "witan-ci-indexer"): _cronjob(suspend=False),
        },
        jobs={
            "omnigraph": [_job("omnigraph-optimize-7", "omnigraph-optimize", active=1)]
        },
        pods=[_pod("omnigraph-server-a", "Running")],
    )
    now = iter([0.0, 100.0])

    with pytest.raises(SystemExit) as exc:
        migrate.wait_for_writers(
            WRITERS,
            [SERVER],
            get=api.get,
            wait_seconds=60,
            poll_seconds=5,
            sleep=lambda _: None,
            clock=lambda: next(now),
        )

    message = str(exc.value)
    assert "omnigraph/omnigraph-optimize-7 has 1 active pod(s)" in message
    assert "witan/witan-ci-indexer is not suspended" in message
    assert "pod omnigraph/omnigraph-server-a is Running" in message


def test_an_api_error_mid_poll_is_waited_out() -> None:
    """The Job has no retries, so one failed read must not end the migration."""
    api = _FakeApi(
        cronjobs={
            ("omnigraph", "omnigraph-optimize"): _cronjob(suspend=True),
            ("witan", "witan-ci-indexer"): _cronjob(suspend=True),
        },
        jobs={},
    )
    calls = {"n": 0}

    def flaky_get(path: str) -> dict[str, Any] | None:
        calls["n"] += 1
        if calls["n"] == 1:
            timeout_msg = "read timed out"
            raise TimeoutError(timeout_msg)
        return api.get(path)

    sleeps: list[float] = []
    migrate.wait_for_writers(
        WRITERS,
        [SERVER],
        get=flaky_get,
        wait_seconds=60,
        poll_seconds=5,
        sleep=sleeps.append,
        clock=lambda: 0.0,
    )

    assert sleeps == [5]


def test_the_job_invalidates_the_same_key_the_script_writes() -> None:
    """Two copies of the key template, one in the pod spec and one in the script."""
    from ol_infrastructure.applications.omnigraph.storage_migration import (  # noqa: PLC0415
        VERDICT_KEY_TEMPLATE,
    )

    assert VERDICT_KEY_TEMPLATE == migrate.VERDICT_KEY_TEMPLATE


def test_the_verdict_is_keyed_by_the_target_prefix() -> None:
    """A re-run of one migration overwrites its verdict; another format never does."""
    assert migrate.verdict_object("s3://ol-data-witan-qa/fmt9") == (
        "ol-data-witan-qa",
        "migrations/fmt9/verdict.json",
    )


# AWS's published SigV4 example for an S3 PUT, from "Examples: Signature
# Calculations in AWS Signature Version 4" in the S3 API reference.
_AWS_EXAMPLE_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # noqa: S105  # pragma: allowlist secret
_AWS_EXAMPLE_KEY_ID = "AKIAIOSFODNN7EXAMPLE"  # pragma: allowlist secret


def test_sigv4_matches_the_published_s3_put_example() -> None:
    """Checks the signer against a signature AWS computed, not one we did."""
    payload_hash = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
    authorization = migrate.sigv4_authorization(
        method="PUT",
        path="/test$file.text",
        headers={
            "Host": "examplebucket.s3.amazonaws.com",
            "Date": "Fri, 24 May 2013 00:00:00 GMT",
            "x-amz-date": "20130524T000000Z",
            "x-amz-storage-class": "REDUCED_REDUNDANCY",
            "x-amz-content-sha256": payload_hash,
        },
        payload_hash=payload_hash,
        region="us-east-1",
        service="s3",
        access_key=_AWS_EXAMPLE_KEY_ID,
        secret_key=_AWS_EXAMPLE_SECRET,
    )

    assert authorization == (
        "AWS4-HMAC-SHA256 "
        f"Credential={_AWS_EXAMPLE_KEY_ID}/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=date;host;x-amz-content-sha256;x-amz-date;"
        "x-amz-storage-class, "
        "Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"
    )


def test_sigv4_agrees_with_botocore_for_the_verdict_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact header set `put_object` sends, signed both ways."""
    import botocore.auth  # noqa: PLC0415
    from botocore.auth import S3SigV4Auth  # noqa: PLC0415
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415
    from botocore.credentials import Credentials  # noqa: PLC0415

    body = b'{"ok": true}'
    payload_hash = hashlib.sha256(body).hexdigest()
    host = "ol-data-witan-ci.s3.us-east-1.amazonaws.com"
    headers = {
        "host": host,
        "content-type": "application/json",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": "20260930T120000Z",
        "x-amz-security-token": "session-token",
    }
    ours = migrate.sigv4_authorization(
        method="PUT",
        path="/migrations/fmt9/verdict.json",
        headers=headers,
        payload_hash=payload_hash,
        region="us-east-1",
        service="s3",
        access_key="AKIDEXAMPLE",
        secret_key=_AWS_EXAMPLE_SECRET,
    )

    request = AWSRequest(
        method="PUT",
        url=f"https://{host}/migrations/fmt9/verdict.json",
        data=body,
        headers={k: v for k, v in headers.items() if k != "host"},
    )
    signer = S3SigV4Auth(
        Credentials("AKIDEXAMPLE", _AWS_EXAMPLE_SECRET, "session-token"),
        "s3",
        "us-east-1",
    )
    # botocore stamps its own x-amz-date from the clock; pin it to ours.
    monkeypatch.setattr(
        botocore.auth,
        "get_current_datetime",
        lambda: datetime(2026, 9, 30, 12, 0, 0),  # noqa: DTZ001
    )
    signer.add_auth(request)

    assert ours == request.headers["Authorization"]
