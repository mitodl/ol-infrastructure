"""Tests for the KedaPrometheusTriggerReadsZero expression.

The rule reads no data as OK, so a selector that matches nothing and a
comparison that can never pass the threshold stage are both silent.
"""

import re

import pytest

from ol_infrastructure.infrastructure.grafana_alerting.metric_rules import (
    eks_general as rule,
)


def _selected(hpa: str) -> bool:
    return bool(re.fullmatch(rule.KEDA_WEBAPP_HPA_MATCH, hpa)) and not re.fullmatch(
        rule.KEDA_WEBAPP_HPA_EXCLUDE, hpa
    )


def test_a_zero_reading_passes_the_threshold_stage() -> None:
    """The threshold stage fires above 0, so a zero reading has to become 1."""
    assert rule.KEDA_TRIGGER_ZERO_EXPR.endswith("== bool 0")


@pytest.mark.parametrize(
    "hpa",
    [
        "keda-hpa-learn-ai-webapp-scaledobject",
        "keda-hpa-mitlearn-webapp-scaledobject",
        "keda-hpa-mitxonline-webapp-scaledobject",
        "keda-hpa-lms-edxapp-webapp-scaledobject",
        "keda-hpa-xpro-production-edxapp-lms-webapp-scaledobject",
    ],
)
def test_production_webapp_hpas_are_selected(hpa: str) -> None:
    """Names taken from the production clusters on 2026-12-08."""
    assert _selected(hpa)


@pytest.mark.parametrize(
    "hpa",
    [
        "keda-hpa-cms-edxapp-webapp-scaledobject",
        "keda-hpa-xpro-production-edxapp-cms-webapp-scaledobject",
        "keda-hpa-lakehouse-starrocks-cn",
        "keda-hpa-mitlearn-embeddings-celery-worker",
    ],
)
def test_cms_and_non_webapp_hpas_are_not_selected(hpa: str) -> None:
    """CMS idles, and the others carry triggers that sit at 0 when healthy."""
    assert not _selected(hpa)


def test_the_expression_carries_both_selectors() -> None:
    """The patterns tested above are the ones the query uses."""
    assert (
        f'horizontalpodautoscaler=~"{rule.KEDA_WEBAPP_HPA_MATCH}"'
        in rule.KEDA_TRIGGER_ZERO_EXPR
    )
    assert (
        f'horizontalpodautoscaler!~"{rule.KEDA_WEBAPP_HPA_EXCLUDE}"'
        in rule.KEDA_TRIGGER_ZERO_EXPR
    )
