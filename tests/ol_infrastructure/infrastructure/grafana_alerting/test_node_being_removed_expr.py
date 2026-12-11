"""Tests for the NodeNotReady removal exclusion.

A node reports Unknown for a few minutes on its way out, so NodeNotReady
subtracts nodes being removed. Dropping an arm pages on routine node
turnover; dropping the 1h bound on the cordon arm leaves a node cordoned
for days unwatched.
"""

from ol_infrastructure.infrastructure.grafana_alerting.metric_rules import (
    eks_general as rule,
)


def test_deletion_timestamp_and_karpenter_taint_arms() -> None:
    """Karpenter disruption and node deletion each count as removal."""
    assert rule.NODE_BEING_REMOVED.startswith("kube_node_deletion_timestamp or ")
    assert ' or kube_node_spec_taint{key="karpenter.sh/disrupted"}' in (
        rule.NODE_BEING_REMOVED
    )


def test_cordon_arm_is_bounded_to_its_first_hour() -> None:
    """A node cordoned for the whole last hour no longer counts as removal."""
    assert (
        " or ((kube_node_spec_unschedulable == 1) unless on (cluster, node) ("
        in rule.NODE_BEING_REMOVED
    )
    assert rule.NODE_BEING_REMOVED.endswith(
        "(min_over_time(kube_node_spec_unschedulable[1h])) == 1))"
    )


def test_cordon_bound_survives_a_kube_state_metrics_restart() -> None:
    """A restart starts a new series; aggregating by node keeps the hour whole."""
    assert (
        "min by (cluster, node) (min_over_time(kube_node_spec_unschedulable[1h]))"
        in rule.NODE_BEING_REMOVED
    )
