"""Tests for the Cedar ``policies:`` block of the generated cluster.yaml.

The failure mode this guards is a graph that exists with no bundle governing
it. That is not "open" — omnigraph is default-deny, so an ungoverned graph
refuses every write with an error pointing at policy rather than at the missing
wiring, and it looks identical to a policy that is simply too strict. Deriving
the block from the graph map (rather than rebuilding it from ``managed_repos``)
is what makes the two impossible to drift apart, so that is what is pinned.

See agent-kit ``mcp/servers/witan/policy/README.md`` for the bundle contract.
"""

import pytest

from ol_infrastructure.applications.omnigraph.cluster_config import (
    BRIDGE_GRAPH_ID,
    COUNCIL_GRAPH_ID,
    PolicyBundle,
    build_cluster_graphs,
    build_cluster_policies,
    require_withheld_graphs_removable,
)

REPOS = [
    "https://github.com/mitodl/ol-infrastructure",
    "https://github.com/mitodl/agent-kit",
]


def policies_for(repos: list[str]) -> dict[str, PolicyBundle]:
    return build_cluster_policies(build_cluster_graphs(repos))


class TestCoverage:
    def test_every_graph_is_governed_by_exactly_one_bundle(self):
        """The invariant: no graph ungoverned, none claimed twice.

        A graph missing from every ``applies_to`` is default-deny with a
        confusing error; a graph in two bundles trips omnigraph's "one bundle
        per graph scope" selector at boot.
        """
        graphs = build_cluster_graphs(REPOS)
        policies = build_cluster_policies(graphs)

        governed = [
            graph
            for spec in policies.values()
            for graph in spec["applies_to"]
            if graph != "cluster"
        ]

        assert sorted(governed) == sorted(graphs)
        assert len(governed) == len(set(governed))

    def test_code_bundle_lists_every_code_graph(self):
        policies = policies_for(REPOS)
        assert policies["code_rules"]["applies_to"] == [
            "code-github-com-mitodl-agent-kit",
            "code-github-com-mitodl-ol-infrastructure",
        ]

    def test_memory_and_bridge_are_scoped_to_their_own_graph(self):
        """The memory bundle must never govern a code graph, or vice versa.

        They grant different actors entirely — witan-ci has no access to the
        work graph, and witan-users' blanket `change` has no business on the
        CI-owned code graphs.
        """
        policies = policies_for(REPOS)
        assert policies["memory_rules"]["applies_to"] == [COUNCIL_GRAPH_ID]
        assert policies["bridge_rules"]["applies_to"] == [BRIDGE_GRAPH_ID]

    def test_server_bundle_is_cluster_scoped(self):
        """`graph_list` binds to the server root, not to any graph."""
        assert policies_for(REPOS)["server_rules"]["applies_to"] == ["cluster"]


class TestEdgeCases:
    def test_no_managed_repos_omits_the_code_bundle(self):
        """An empty `applies_to` governs nothing but reads as though it did."""
        policies = policies_for([])
        assert "code_rules" not in policies
        assert set(policies) == {"memory_rules", "bridge_rules", "server_rules"}

    def test_code_graph_list_is_sorted(self):
        """Unstable ordering churns the config hash, restarting the server."""
        forward = policies_for(REPOS)["code_rules"]["applies_to"]
        reversed_ = policies_for(list(reversed(REPOS)))["code_rules"]["applies_to"]
        assert forward == reversed_

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("memory_rules", "./memory.policy.yaml"),
            ("code_rules", "./code-graph.policy.yaml"),
            ("bridge_rules", "./bridge.policy.yaml"),
            ("server_rules", "./server.policy.yaml"),
        ],
    )
    def test_bundle_paths_match_the_image_layout(self, name, expected):
        """Paths are relative to the cluster config dir the image bakes into.

        A rename on either side leaves the server unable to load the bundle,
        which is a boot failure rather than a silent one — but it is a boot
        failure in the data tier, so it is pinned on both sides.
        """
        assert policies_for(REPOS)[name]["file"] == expected


class TestWithheldGraphs:
    """``omnigraph:withheld_graphs`` rebuilds a graph over two deploys.

    The deploy that withholds a graph deletes it, so what it renders has to
    pass omnigraph's own config validation, and what an unset key renders has
    to be byte-for-byte what it was before, or every stack restarts its server.
    """

    def test_withholding_the_bridge_drops_its_graph_and_its_bundle(self):
        """Omnigraph refuses a bundle naming an undeclared graph
        (`dangling_graph_reference`), which would fail the plan of the very
        deploy that removes the graph.
        """
        graphs = build_cluster_graphs(REPOS, [BRIDGE_GRAPH_ID])
        policies = build_cluster_policies(graphs)

        assert BRIDGE_GRAPH_ID not in graphs
        assert "bridge_rules" not in policies
        governed = [
            graph
            for spec in policies.values()
            for graph in spec["applies_to"]
            if graph != "cluster"
        ]
        assert sorted(governed) == sorted(graphs)

    def test_withholding_a_code_graph_drops_it_from_the_code_bundle(self):
        withheld = "code-github-com-mitodl-agent-kit"
        policies = build_cluster_policies(build_cluster_graphs(REPOS, [withheld]))
        assert policies["code_rules"]["applies_to"] == [
            "code-github-com-mitodl-ol-infrastructure"
        ]

    @pytest.mark.parametrize("unset", [None, []])
    def test_nothing_withheld_renders_what_it_did_before(self, unset):
        """Key order included: it feeds the config hash that restarts the server."""
        graphs = build_cluster_graphs(REPOS, unset)
        assert list(graphs) == list(build_cluster_graphs(REPOS))
        assert list(build_cluster_policies(graphs)) == [
            "memory_rules",
            "bridge_rules",
            "server_rules",
            "code_rules",
        ]

    def test_council_cannot_be_withheld(self):
        """Its contents are authored, so nothing re-derives them after a delete."""
        with pytest.raises(ValueError, match="council"):
            build_cluster_graphs(REPOS, [COUNCIL_GRAPH_ID])

    def test_an_unknown_graph_is_refused(self):
        """A typo would withhold nothing, and the delete would silently not happen."""
        with pytest.raises(ValueError, match="code-brigde"):
            build_cluster_graphs(REPOS, ["code-brigde"])

    @pytest.mark.parametrize("malformed", ["code-bridge", {}, 0, [1]])
    def test_a_value_that_is_not_a_list_of_ids_is_refused(self, malformed):
        """`pulumi config set` without `--path` stores a bare string."""
        with pytest.raises(ValueError, match="must be a list"):
            build_cluster_graphs(REPOS, malformed)

    def test_a_withheld_graph_must_be_allowlisted(self):
        """Withheld alone updates the ConfigMap, the plan gate fails the deploy,
        and the next boot refuses to start on the ConfigMap left behind.
        """
        with pytest.raises(ValueError, match="code-bridge"):
            require_withheld_graphs_removable([BRIDGE_GRAPH_ID], [])

    def test_a_withheld_and_allowlisted_graph_passes(self):
        require_withheld_graphs_removable([BRIDGE_GRAPH_ID], [BRIDGE_GRAPH_ID])
