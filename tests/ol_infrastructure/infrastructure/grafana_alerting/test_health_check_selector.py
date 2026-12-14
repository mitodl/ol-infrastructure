r"""The health-check exclusion selector must survive PromQL's string unescaping.

Written as a non-raw Python string, the selector reaches PromQL as
`"^\^?health.*"`, and Mimir rejects the whole query with "unknown escape
sequence U+005E '^'". That failed quietly twice: the alert rules sat in
KeepLast and the archive's recording rules never synced.
"""

import re

import pytest

from ol_infrastructure.applications.observability_archive import recording_rules
from ol_infrastructure.infrastructure.grafana_alerting.metric_rules import (
    otel_service_red,
)
from tests.ol_infrastructure.infrastructure.grafana_alerting.test_user_journey import (
    unescape_promql_string,
)

SELECTORS = {
    "otel_service_red": otel_service_red._SELECTOR,
    "recording_rules": recording_rules._SERVICE_SELECTOR,
}


def _health_regex(selector: str) -> str:
    match = re.search(r'http_target!~"([^"]*)"', selector)
    assert match, f"no http_target exclusion in {selector!r}"
    return unescape_promql_string(match.group(1))


@pytest.mark.parametrize("name", SELECTORS)
@pytest.mark.parametrize(
    ("target", "excluded"),
    [
        ("health/", True),
        (r"health/readiness\/?", True),
        ("^health/liveness/$", True),
        ("api/health/", False),
        ("^api/v0/users/me/$", False),
    ],
)
def test_health_exclusion_is_valid_promql(
    name: str, target: str, *, excluded: bool
) -> None:
    """The selector unescapes cleanly and excludes both Django route styles."""
    regex = _health_regex(SELECTORS[name])
    assert bool(re.fullmatch(regex, target)) is excluded
