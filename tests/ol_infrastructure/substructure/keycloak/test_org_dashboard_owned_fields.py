"""Pulumi leaves an olapps organization's name and description to MITx Online.

The provider replaces an organization whose name changes, which deletes its
members and gives it a new ID. MITx Online's staff dashboard renames
organizations, so Pulumi must not try to put the name back.
"""

import asyncio
from unittest import mock

import pulumi
import pulumi_keycloak as keycloak

# Python 3.14+ compatibility: ensure event loop exists for set_mocks()
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ol_infrastructure.substructure.keycloak.org_sso_helpers import (
    OrgConfig,
    create_org_for_learn,
)
from tests.ol_infrastructure.recording_mocks import RecordingMocks


def _org_options(resource_options: pulumi.ResourceOptions) -> pulumi.ResourceOptions:
    pulumi.runtime.set_mocks(RecordingMocks(), preview=False)
    with mock.patch.object(
        keycloak, "Organization", wraps=keycloak.Organization
    ) as organization:

        @pulumi.runtime.test
        def register():
            create_org_for_learn(
                OrgConfig(
                    org_domains=["partner.example.com"],
                    org_name="Partner",
                    org_alias="Partner",
                    learn_domain="learn.example.com",
                    realm_id="olapps",
                    resource_options=resource_options,
                )
            )

        register()
    return organization.call_args.kwargs["opts"]


def test_org_ignores_dashboard_owned_fields():
    opts = _org_options(pulumi.ResourceOptions())
    assert set(opts.ignore_changes) == {"name", "description"}


def test_realm_options_are_kept_and_not_mutated():
    """The realm's options are shared by every resource in it, so they must not
    pick up the organization's ignore_changes.
    """
    shared = pulumi.ResourceOptions(
        protect=True, ignore_changes=["attributes"], delete_before_replace=True
    )
    opts = _org_options(shared)

    assert set(opts.ignore_changes) == {"attributes", "name", "description"}
    assert opts.protect is True
    assert opts.delete_before_replace is True
    assert shared.ignore_changes == ["attributes"]
