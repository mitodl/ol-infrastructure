"""Required actions shared by the olapps realm and the local-dev realm."""

import pulumi
import pulumi_keycloak as keycloak

# Keycloak runs a user's pending required actions sorted by priority, then by
# name (RequiredActionProviderModel.RequiredActionComparator). Created without
# a priority, every action stores 0 and the name decides. Pulumi auto-names
# these (e.g. ol-apps-update-password-5478217), which puts UPDATE_PASSWORD
# ahead of VERIFY_EMAIL: a new account would pick its password before proving
# it owns the address. These are the priorities
# Keycloak gives a new realm (DefaultRequiredActions), so the email is verified
# first and the registration form, which leaves out the password when "Verify
# email" is on, hands the password to the UPDATE_PASSWORD action afterwards.
REQUIRED_ACTION_PRIORITIES: dict[str, int] = {
    "VERIFY_EMAIL": 50,
    "CONFIGURE_TOTP": 54,
    "UPDATE_PASSWORD": 57,
    "UPDATE_EMAIL": 70,
}


def create_required_actions(
    resource_prefix: str,
    realm_id: pulumi.Input[str],
    *,
    verify_email: bool,
    opts: pulumi.ResourceOptions | None = None,
) -> dict[str, keycloak.RequiredAction]:
    """Enable the realm's required actions in a fixed order.

    :param resource_prefix: Prefix for the Pulumi resource names, e.g. ``ol-apps``.
    :param realm_id: The realm the actions belong to.
    :param verify_email: Whether a new user must verify their email address.
    :param opts: Resource options, e.g. an explicit provider.
    :returns: The required actions, keyed by alias.
    :rtype: dict[str, keycloak.RequiredAction]
    """
    return {
        alias: keycloak.RequiredAction(
            f"{resource_prefix}-{alias.lower().replace('_', '-')}",
            realm_id=realm_id,
            alias=alias,
            default_action=alias == "VERIFY_EMAIL" and verify_email,
            enabled=True,
            priority=priority,
            opts=opts,
        )
        for alias, priority in REQUIRED_ACTION_PRIORITIES.items()
    }
