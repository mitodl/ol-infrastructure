"""Tests for which CoreDNS log lines the exfiltration-service rule matches."""

import re
from typing import Any

import pytest
from pulumi import ResourceOptions

from ol_infrastructure.infrastructure.grafana_alerting.log_rules import exfil_dns


def _domain_matched(name: str) -> str | None:
    """Return the domain the rule reads from a CoreDNS line looking up ``name``."""
    return _domain_read(exfil_dns.lookup_expr('cluster=~".*-production"'), name)


def _domain_read(expr: str, name: str) -> str | None:
    """Return the domain ``expr``, one lookup expression, reads for ``name``."""
    line_filter, label_parser = re.findall(r"`([^`]*)`", expr)
    assert line_filter == label_parser
    line = (
        f'[INFO] 10.2.159.109:54187 - 59718 "AAAA IN {name}. udp 44 false 512"'
        " NOERROR qr,rd,ra 84 0.0021s"
    )
    match = re.search(line_filter, line)
    return match["domain"] if match else None


@pytest.mark.parametrize(
    ("name", "domain"),
    [
        ("i8936rc1.requestcatcher.com", "requestcatcher.com"),
        ("paste.rs", "paste.rs"),
        ("c2VjcmV0.a.b.oast.fun", "oast.fun"),
        ("0.tcp.ngrok.io", "ngrok.io"),
        (r"a\ b.x.oast.fun", "oast.fun"),
        (r"a\\.oast.fun", "oast.fun"),
    ],
)
def test_a_listed_domain_and_its_subdomains_match(name: str, domain: str) -> None:
    """The label is the listed domain, so a random subdomain adds no series."""
    assert _domain_matched(name) == domain


@pytest.mark.parametrize(
    "name",
    [
        "notrequestcatcher.com",
        "paste.rs.example.com",
        "pasteXrs",
        "pypi.org",
        r"a\.paste.rs.x.org",
    ],
)
def test_other_names_do_not_match(name: str) -> None:
    """Only the end of the name counts, on a label boundary."""
    assert _domain_matched(name) is None


def test_learner_cluster_paste_lookups_raise_the_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule that covers what the paging rule leaves out exists and matches."""
    groups: list[dict[str, Any]] = []
    monkeypatch.setattr(
        exfil_dns.alerting, "RuleGroup", lambda _name, **kwargs: groups.append(kwargs)
    )
    exfil_dns.create("folder", lambda expr: [expr], ResourceOptions())  # type: ignore[list-item]
    rules = {rule.name: rule for rule in groups[0]["rules"]}
    # saas/rootly pages at any hour by this name.
    assert "PodLookedUpExfiltrationServiceCritical" in rules
    warning = rules["PodLookedUpPasteServiceWarning"]
    assert warning.labels["severity"] == "warning"
    (expr,) = warning.datas
    assert 'cluster="applications-production"' in expr
    assert _domain_read(expr, "paste.rs") == "paste.rs"


def test_paste_sites_do_not_page_from_the_learner_cluster() -> None:
    """Learners reach paste sites for ordinary reasons; capture sites still page."""
    others, learners = exfil_dns.critical_expr().split(" or ")
    assert 'cluster!="applications-production"' in others
    assert _domain_read(others, "paste.rs") == "paste.rs"
    assert 'cluster="applications-production"' in learners
    assert _domain_read(learners, "paste.rs") is None
    assert _domain_read(learners, "x.requestcatcher.com") == "requestcatcher.com"
