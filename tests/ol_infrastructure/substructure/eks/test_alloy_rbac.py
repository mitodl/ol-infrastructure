"""The Alloy instances read their own destination Secrets and no others."""

from ol_infrastructure.substructure.aws.eks import grafana


def test_cluster_rules_grant_no_secrets_or_configmaps() -> None:
    """These rules bind to a DaemonSet's token on every node."""
    granted = {
        resource
        for rule in grafana._ALLOY_CLUSTER_RULES
        for resource in rule["resources"]
    }
    assert granted.isdisjoint({"secrets", "configmaps", "*"})


def test_destination_access_is_get_on_named_secrets() -> None:
    """A grant without resourceNames would cover the whole namespace."""
    role, binding = grafana._destination_secret_access(
        ["grafana-cloud-logs", "archive-otlp", "archive-otlp"]
    )
    (rule,) = role["rules"]
    assert rule["verbs"] == ["get"]
    assert rule["resourceNames"] == [
        "archive-otlp-grafana-k8s-monitoring",
        "grafana-cloud-logs-grafana-k8s-monitoring",
    ]
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
