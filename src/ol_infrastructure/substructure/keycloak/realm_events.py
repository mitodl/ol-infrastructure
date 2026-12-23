"""Event recording shared by the realms that keep login and admin events."""

import pulumi_keycloak as keycloak
from pulumi import Input, ResourceOptions

from bridge.lib.magic_numbers import SECONDS_IN_ONE_DAY

# Login events are purged after this. Admin event expiry is the realm
# attribute adminEventsExpiration, which RealmEvents does not manage; while it
# is unset, admin events are kept until deleted.
LOGIN_EVENTS_EXPIRATION_SECONDS = 90 * SECONDS_IN_ONE_DAY


def create_realm_events(
    resource_name: str,
    realm_id: Input[str],
    opts: ResourceOptions | None = None,
) -> keycloak.RealmEvents:
    """Record Keycloak's default login event types and every admin event.

    An empty enabled_event_types saves the event types Keycloak saves by
    default, which include LOGIN, LOGIN_ERROR, CLIENT_LOGIN and
    CLIENT_LOGIN_ERROR but not REFRESH_TOKEN. Admin events carry their
    representations.

    :param resource_name: The Pulumi resource name.
    :param realm_id: The realm's name.
    :param opts: Resource options, normally the Keycloak provider.
    :returns: The realm's event configuration.
    :rtype: keycloak.RealmEvents
    """
    return keycloak.RealmEvents(
        resource_name,
        realm_id=realm_id,
        events_enabled=True,
        events_expiration=LOGIN_EVENTS_EXPIRATION_SECONDS,
        admin_events_enabled=True,
        admin_events_details_enabled=True,
        enabled_event_types=[],
        events_listeners=["jboss-logging"],
        opts=opts,
    )
