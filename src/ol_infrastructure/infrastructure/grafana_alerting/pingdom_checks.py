"""Pingdom uptime checks managed via a Pulumi dynamic provider.

Replaces Grafana Synthetic Monitoring (too expensive at 4-probe x 1-min cadence).
Checks are Pingdom account-wide resources, so they are created in the production
stack only to avoid duplicates across CI/QA/Production Pulumi stacks.

Production checks use 2 probe regions (NA + EU) and carry the Pingdom
integration IDs, which deliver to Rootly's "Pingdom" alert source and page.
Non-production checks use 1 probe region (NA) and carry no integration, because
the Rootly source treats any alert whose payload is not importance_level=LOW as
High urgency, and GET /checks/{id} returns no severity field to set it with.

Skipped checks (paused/dead in Pingdom at migration time, not worth monitoring):
  - ChrisTestNukeMe           plaintext.reedfish-regulus.ts.net  (test check)
  - xPro preview production   preview.xpro.mit.edu               (dead since 2022)
  - MITx production CMS       studio.mitx.mit.edu  (paused 2023, superseded by
                                                   "MITx production Studio")
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests
from pulumi import Input, ResourceOptions
from pulumi.dynamic import (
    CreateResult,
    ReadResult,
    Resource,
    ResourceProvider,
    UpdateResult,
)

_API_BASE = "https://api.pingdom.com/api/3.1"
_REQUEST_TIMEOUT = 10  # seconds
_HTTP_NOT_FOUND = 404

_PROD_PROBE_FILTERS = ["region:NA", "region:EU"]
_NON_PROD_PROBE_FILTERS = ["region:NA"]


class _PingdomCheckProvider(ResourceProvider):
    """Pulumi dynamic provider for a single Pingdom HTTP check (v3 REST API)."""

    @staticmethod
    def _auth(props: dict[str, Any]) -> dict[str, str]:
        return {"Authorization": f"Bearer {props['api_token']}"}

    @staticmethod
    def _body(props: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": props["name"],
            "host": props["host"],
            "type": "http",
            "url": props["url"],
            "port": 443,
            "encryption": True,
            "resolution": props["resolution"],
            "probe_filters": props["probe_filters"],
            "tags": props["tags"],
            "integrationids": props["integrationids"],
            "paused": props.get("paused", False),
        }

    def _existing_check_id(self, props: dict[str, Any]) -> str | None:
        """Return the ID of the live check with this name, if there is one."""
        r = requests.get(
            f"{_API_BASE}/checks",
            headers=self._auth(props),
            timeout=_REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        listing = r.json()
        checks, total = listing["checks"], listing["counts"]["total"]
        if len(checks) != total:
            # A partial listing would miss the live check and POST a duplicate.
            msg = f"GET /checks returned {len(checks)} of {total} checks"
            raise ValueError(msg)
        matches = [c["id"] for c in checks if c["name"] == props["name"]]
        if len(matches) > 1:
            msg = (
                f"{len(matches)} Pingdom checks are named {props['name']!r} "
                f"(IDs {matches}); delete the duplicates before applying"
            )
            raise ValueError(msg)
        return str(matches[0]) if matches else None

    def _put(self, check_id: str, props: dict[str, Any]) -> None:
        body = self._body(props)
        body.pop("type", None)
        r = requests.put(
            f"{_API_BASE}/checks/{check_id}",
            headers=self._auth(props),
            json=body,
            timeout=_REQUEST_TIMEOUT,
        )
        r.raise_for_status()

    def create(self, props: dict[str, Any]) -> CreateResult:
        """Adopt the live check with this name, or create one if none exists.

        `pulumi import` cannot adopt a Python dynamic resource (ADR 0010), so
        adoption happens here: an existing check is updated in place and its ID
        recorded in state. This also makes a create that Pingdom completed but
        Pulumi recorded as failed safe to retry, since the retry finds the check.
        """
        if existing_id := self._existing_check_id(props):
            self._put(existing_id, props)
            return CreateResult(
                id_=existing_id, outs={**props, "check_id": existing_id}
            )
        r = requests.post(
            f"{_API_BASE}/checks",
            headers=self._auth(props),
            json=self._body(props),
            timeout=_REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        check_id = str(r.json()["check"]["id"])
        return CreateResult(id_=check_id, outs={**props, "check_id": check_id})

    def read(self, id_: str, props: dict[str, Any]) -> ReadResult:
        """Refresh state by fetching the check from Pingdom."""
        r = requests.get(
            f"{_API_BASE}/checks/{id_}",
            headers=self._auth(props),
            timeout=_REQUEST_TIMEOUT,
        )
        if r.status_code == _HTTP_NOT_FOUND:
            return ReadResult(id_=None, outs={})
        r.raise_for_status()
        return ReadResult(id_=id_, outs=props)

    def update(
        self, id_: str, _olds: dict[str, Any], news: dict[str, Any]
    ) -> UpdateResult:
        """Update an existing Pingdom check. Type cannot be changed after creation."""
        self._put(id_, news)
        return UpdateResult(outs={**news, "check_id": id_})


class _PingdomCheck(Resource):
    """A single Pingdom HTTP uptime check as a Pulumi resource.

    Pulumi never deletes a check (`retain_on_delete`, and the provider has no
    `delete()`). `create()` adopts by name, so any URN change (a renamed
    resource, a new parent or type) leaves two URNs holding one check ID, and
    Pulumi creates the new URN before deleting the old one: a real delete would
    remove the check the new URN had just adopted. Removing an `_SMCheck` drops
    it from state only; delete the check in Pingdom by hand.
    """

    def __init__(  # noqa: PLR0913
        self,
        resource_name: str,
        *,
        api_token: Input[str],
        name: str,
        host: str,
        url: str,
        resolution: int,
        probe_filters: list[str],
        tags: list[str],
        integrationids: list[int],
        paused: bool = False,
        opts: ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            _PingdomCheckProvider(),
            resource_name,
            {
                "api_token": api_token,
                "name": name,
                "host": host,
                "url": url,
                "resolution": resolution,
                "probe_filters": probe_filters,
                "tags": tags,
                "integrationids": integrationids,
                "paused": paused,
                "check_id": None,
            },
            ResourceOptions.merge(opts, ResourceOptions(retain_on_delete=True)),
        )


def _resource_name(job: str) -> str:
    """Derive the Pulumi resource name from the Pingdom check name.

    Changing this function renames every URN at once; `retain_on_delete` keeps
    that from deleting the checks, but the preview still shows each one as a
    create plus a delete. `test_resource_names_are_pinned` holds it in place.
    """
    return re.sub(r"[^a-z0-9]+", "-", job.lower()).strip("-") + "-pingdom"


@dataclass
class _SMCheck:
    job: str
    target: str
    frequency: int  # milliseconds; converted to minutes (resolution) for Pingdom
    alert_sensitivity: str  # "high" -> PROD probes, "low" -> NON_PROD probes
    labels: dict[str, str]
    paused: bool = False


_CHECKS: list[_SMCheck] = [
    # --- Airbyte ---
    _SMCheck(
        job="Airbyte QA",
        target="https://airbyte-qa.odl.mit.edu/api/v1/health",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "airbyte"},
    ),
    # --- Concourse ---
    _SMCheck(
        job="Concourse Production",
        target="https://cicd.odl.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "concourse"},
    ),
    # --- Dagster ---
    _SMCheck(
        job="Dagster QA",
        target="https://pipelines-qa.odl.mit.edu/healthcheck/test_dagster.py",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "dagster"},
    ),
    _SMCheck(
        job="Dagster Production",
        target="https://pipelines.odl.mit.edu/healthcheck/test_dagster.py",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "dagster"},
    ),
    # --- Learn ---
    _SMCheck(
        job="Learn API Production",
        target="https://api.learn.mit.edu/learn/health/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "learn"},
    ),
    _SMCheck(
        job="Learn API RC",
        target="https://api.rc.learn.mit.edu/learn/health/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "learn"},
    ),
    _SMCheck(
        job="Learn Production",
        target="https://learn.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "learn"},
    ),
    _SMCheck(
        job="Learn QA",
        target="https://next.rc.learn.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "learn"},
    ),
    # --- Learn AI ---
    _SMCheck(
        job="Learn AI API Production",
        target="https://api.learn.mit.edu/ai/health/readiness/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "learn-ai"},
    ),
    _SMCheck(
        job="Learn AI API QA",
        target="https://api-learn-ai-qa.ol.mit.edu/api/v0/schema/swagger-ui/",
        frequency=300000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "learn-ai"},
    ),
    _SMCheck(
        job="Learn AI Frontend QA",
        target="https://learn-ai-qa.ol.mit.edu/",
        frequency=300000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "learn-ai"},
    ),
    # --- Micromasters ---
    _SMCheck(
        job="Micromasters Production",
        target="https://micromasters.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "micromasters"},
    ),
    _SMCheck(
        job="Micromasters RC",
        target="https://micromasters-rc.odl.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "micromasters"},
    ),
    # --- MITx (residential) ---
    _SMCheck(
        job="MITx Production LMS",
        target="https://lms.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "mitx"},
    ),
    _SMCheck(
        job="MITx QA LMS",
        target="https://mitx-qa.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "mitx"},
    ),
    _SMCheck(
        job="MITx Production LMS Draft",
        target="https://staging.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "staging", "service": "mitx"},
    ),
    _SMCheck(
        job="MITx QA CMS",
        target="https://studio-mitx-qa.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "mitx"},
    ),
    _SMCheck(
        job="MITx Production CMS Draft",
        target="https://studio-staging.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "staging", "service": "mitx"},
    ),
    _SMCheck(
        job="MITx Production Studio",
        target="https://studio.mitx.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "mitx"},
    ),
    # --- MITx Online ---
    _SMCheck(
        job="MITx Online Open edX Production",
        target="https://courses.mitxonline.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "mitxonline"},
    ),
    _SMCheck(
        job="MITx Online QA edX",
        target="https://courses.rc.mitxonline.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "mitxonline"},
    ),
    _SMCheck(
        job="MITx Online Production",
        # Bare "/" is answered with a synthetic 301 to MIT Learn at the Fastly
        # edge, so it no longer exercises the origin - probe a health endpoint
        # served by the app instead.
        target="https://mitxonline.mit.edu/health/readiness/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "mitxonline"},
    ),
    _SMCheck(
        job="MITx Online RC",
        target="https://rc.mitxonline.mit.edu/health/readiness/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "mitxonline"},
    ),
    # --- OCW ---
    _SMCheck(
        job="OCW Production",
        target="https://ocw.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "ocw"},
    ),
    _SMCheck(
        job="Legacy OCW",
        target="https://old.ocw.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "ocw"},
    ),
    _SMCheck(
        job="OCW Studio",
        target="https://ocw-studio.odl.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "ocw-studio"},
    ),
    # --- ODL Video ---
    _SMCheck(
        job="ODL Video Production",
        target="https://video.odl.mit.edu/terms",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "odl-video"},
    ),
    _SMCheck(
        job="ODL Video RC",
        target="https://video-rc.odl.mit.edu/terms",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "odl-video"},
    ),
    # --- Open Discussions ---
    _SMCheck(
        job="Open Discussions Production",
        target="https://open.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "open-discussions"},
    ),
    # --- Opik ---
    _SMCheck(
        job="Opik Production",
        target="https://opik.ol.mit.edu/health",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "opik"},
    ),
    _SMCheck(
        job="Opik QA",
        target="https://opik-qa.ol.mit.edu/health",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "opik"},
    ),
    # --- SSO (Keycloak) ---
    _SMCheck(
        job="SSO Production - Apps Realm",
        target="https://sso.ol.mit.edu/realms/olapps/account/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "sso"},
    ),
    _SMCheck(
        job="SSO Production - Data Realm",
        target="https://sso.ol.mit.edu/realms/ol-data-platform/account/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "sso"},
    ),
    _SMCheck(
        job="SSO QA - Apps Realm",
        target="https://sso-qa.ol.mit.edu/realms/olapps/account/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "sso"},
    ),
    _SMCheck(
        job="SSO QA - Data Realm",
        target="https://sso-qa.ol.mit.edu/realms/ol-data-platform/account/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "qa", "service": "sso"},
    ),
    # --- xPro ---
    _SMCheck(
        job="xPro Production",
        target="https://xpro.mit.edu/",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "xpro"},
    ),
    _SMCheck(
        job="xPro LMS Production",
        target="https://courses.xpro.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "xpro"},
    ),
    _SMCheck(
        job="xPro CMS Production",
        target="https://studio.xpro.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="high",
        labels={"env": "production", "service": "xpro"},
    ),
    _SMCheck(
        job="xPro RC",
        target="https://rc.xpro.mit.edu/",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "xpro"},
    ),
    _SMCheck(
        job="xPro LMS RC",
        target="https://courses-rc.xpro.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "xpro"},
    ),
    _SMCheck(
        job="xPro CMS RC",
        target="https://studio-rc.xpro.mit.edu/heartbeat",
        frequency=60000,
        alert_sensitivity="low",
        labels={"env": "rc", "service": "xpro"},
    ),
]


def create(api_token: Input[str], integration_ids: list[int]) -> None:
    """Declare all Pingdom HTTP uptime checks.

    A check with no state entry is matched to the live check of the same name
    (see `_PingdomCheckProvider.create`), so the checks that predate Pulumi
    state are adopted rather than duplicated. Check names must therefore be
    unique across the Pingdom account.
    """
    for check in _CHECKS:
        parsed = urlparse(check.target)
        host = parsed.hostname
        if not host:
            msg = f"Could not parse hostname from target URL: {check.target}"
            raise ValueError(msg)
        _PingdomCheck(
            _resource_name(check.job),
            api_token=api_token,
            name=check.job,
            host=host,
            url=parsed.path or "/",
            resolution=check.frequency // 60000,
            probe_filters=(
                _PROD_PROBE_FILTERS
                if check.alert_sensitivity == "high"
                else _NON_PROD_PROBE_FILTERS
            ),
            tags=[v for v in check.labels.values() if v],
            integrationids=(
                integration_ids if check.labels["env"] == "production" else []
            ),
            paused=check.paused,
        )
