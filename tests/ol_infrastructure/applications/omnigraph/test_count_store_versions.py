"""Tests for the per-graph version census.

What the alert rules depend on is the split: a ``__manifest`` version on main
or on a branch tree is one cleanup can never remove, and a node or edge table
version is one it can. A key outside ``_versions/`` is neither. And the
``graph`` label is the graph ID on both a v2 root (``graphs/<id>.omni``) and a
0.18 v5 root (``graphs/<id>.<ULID>.omni``), so the alerts keep their identity
across a cutover.
"""

import subprocess

import pytest

from ol_infrastructure.applications.omnigraph.scripts import count_store_versions
from ol_infrastructure.applications.omnigraph.scripts.count_store_versions import (
    count_versions,
    main,
    render,
)

_COUNCIL = "2026-10-27 10:00:00 1 fmt14/graphs/council.omni"
_LISTING = [
    f"{_COUNCIL}/__manifest/_versions/1.manifest",
    f"{_COUNCIL}/__manifest/tree/act-1/_versions/2.manifest",
    f"{_COUNCIL}/nodes/ab12/_versions/3.manifest",
    f"{_COUNCIL}/edges/cd34/_versions/4.manifest",
    f"{_COUNCIL}/nodes/ab12/data/x.lance",
    f"{_COUNCIL}/__manifest/_transactions/1.txn",
    "2026-10-27 10:00:00 1 fmt14/graphs/code-bridge.omni/nodes/ef56/_versions/9.m",
    "",
]
_GRAPHS_URI = "s3://bucket/fmt14/graphs/"

# Root names as `omnigraph cluster apply` 0.18.0 created them on a fresh local
# root, the second council one after removing council and declaring it again.
_COUNCIL_ULID = "01M9965JAZJM4E28CND7XZZWMM"
_REDECLARED_COUNCIL_ULID = "01M9965XXPMY7Q1RRPYPT0QTAR"
_V5_COUNCIL = f"2026-12-07 10:00:00 1 fmt20/graphs/council.{_COUNCIL_ULID}.omni"
_V5_LISTING = [
    f"{_V5_COUNCIL}/__manifest/_versions/18446744073709551614.manifest",
    f"{_V5_COUNCIL}/__manifest/tree/act-1/_versions/18446744073709551613.manifest",
    f"{_V5_COUNCIL}/nodes/0000000000000001-0000000000000003/_versions/1.manifest",
    f"{_V5_COUNCIL}/nodes/0000000000000001-0000000000000003/data/x.lance",
    "2026-12-07 10:00:00 1 fmt20/graphs/code-ol-infrastructure."
    "01M9965JAXBEBQZTJ9T7AA45J0.omni/nodes/ef56/_versions/9.manifest",
]


def _fake_listing(stdout: str, returncode: int = 0, graphs_uri: str = _GRAPHS_URI):
    def run(args, **_kwargs):
        assert args[-1] == graphs_uri
        return subprocess.CompletedProcess(args, returncode, stdout=stdout)

    return run


def _version_key(root: str) -> str:
    return f"2026-12-07 10:00:00 1 fmt20/graphs/{root}/nodes/ab12/_versions/1.m"


def test_splits_manifest_and_table_versions_per_graph():
    """Main and branch-tree manifests are one kind, node and edge tables another."""
    counts = count_versions(_LISTING)

    assert counts["council", ""] == {"manifest": 2, "table": 2}
    assert counts["code-bridge", ""] == {"table": 1}


def test_v5_root_reports_the_graph_id_without_its_incarnation():
    """A 0.18 root's `<id>.<ULID>.omni` is labelled with the bare graph ID."""
    assert render(count_versions(_V5_LISTING)) == [
        "event=omnigraph_versions graph=code-ol-infrastructure"
        " incarnation=01M9965JAXBEBQZTJ9T7AA45J0 manifest_versions=0"
        " table_versions=1 versions=1",
        f"event=omnigraph_versions graph=council incarnation={_COUNCIL_ULID}"
        " manifest_versions=2 table_versions=1 versions=3",
    ]


def test_two_roots_of_one_graph_are_counted_apart():
    """A removed creation's files are not part of the live graph's cleanup plan."""
    counts = count_versions(
        [
            _version_key(f"council.{_COUNCIL_ULID}.omni"),
            _version_key(f"council.{_REDECLARED_COUNCIL_ULID}.omni"),
            _version_key(f"council.{_REDECLARED_COUNCIL_ULID}.omni"),
        ]
    )

    assert counts == {
        ("council", _COUNCIL_ULID): {"table": 1},
        ("council", _REDECLARED_COUNCIL_ULID): {"table": 2},
    }


@pytest.mark.parametrize(
    ("root", "graph"),
    [
        # Not a ULID: the dot is part of the name.
        ("team.notes.omni", "team.notes"),
        # 26 characters, but `U` is not Crockford base32.
        ("team.01M9965XXPMY7Q1RRPYPT0QTAU.omni", "team.01M9965XXPMY7Q1RRPYPT0QTAU"),
        # Lowercase is not the canonical form omnigraph writes and parses.
        ("team.01m9965xxpmy7q1rrpypt0qtar.omni", "team.01m9965xxpmy7q1rrpypt0qtar"),
        # Only the last dotted part is the incarnation.
        (f"team.notes.{_COUNCIL_ULID}.omni", "team.notes"),
    ],
)
def test_only_a_ulid_shaped_suffix_is_stripped(root, graph):
    """An ID that has dots of its own keeps them."""
    assert [key[0] for key in count_versions([_version_key(root)])] == [graph]


def test_main_reports_graph_council_on_a_v5_root(monkeypatch, capsys):
    """The CronJob's output for a 0.18 root keys council's line on `council`."""
    monkeypatch.setattr(
        count_store_versions.subprocess,
        "run",
        _fake_listing("\n".join(_V5_LISTING), graphs_uri="s3://bucket/fmt20/graphs/"),
    )

    assert main({"OMNIGRAPH_STORAGE_ROOT": "s3://bucket/fmt20"}) == 0
    council = [
        line for line in capsys.readouterr().out.splitlines() if "council" in line
    ]
    assert council == [
        f"event=omnigraph_versions graph=council incarnation={_COUNCIL_ULID}"
        " manifest_versions=2 table_versions=1 versions=3"
    ]


def test_renders_one_logfmt_line_per_graph_sorted():
    """Each line carries both kinds and their sum, which the rules unwrap."""
    assert render(count_versions(_LISTING)) == [
        "event=omnigraph_versions graph=code-bridge manifest_versions=0"
        " table_versions=1 versions=1",
        "event=omnigraph_versions graph=council manifest_versions=2"
        " table_versions=2 versions=4",
    ]


def test_main_prints_counts(monkeypatch, capsys):
    """The root's trailing slash does not change the listed prefix."""
    monkeypatch.setattr(
        count_store_versions.subprocess, "run", _fake_listing("\n".join(_LISTING))
    )

    assert main({"OMNIGRAPH_STORAGE_ROOT": "s3://bucket/fmt14/"}) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_main_fails_when_the_root_holds_no_graph(monkeypatch):
    """A wrong root would otherwise print nothing, which the rules read as OK.

    `aws s3 ls --recursive` on an empty prefix exits 1 with no output.
    """
    monkeypatch.setattr(
        count_store_versions.subprocess, "run", _fake_listing("", returncode=1)
    )

    assert main({"OMNIGRAPH_STORAGE_ROOT": "s3://bucket/fmt14"}) == 1


def test_main_fails_when_the_listing_fails(monkeypatch):
    """A failed listing fails the Job rather than printing a partial count."""

    monkeypatch.setattr(
        count_store_versions.subprocess, "run", _fake_listing("", returncode=253)
    )

    with pytest.raises(subprocess.CalledProcessError):
        main({"OMNIGRAPH_STORAGE_ROOT": "s3://bucket/fmt14"})
