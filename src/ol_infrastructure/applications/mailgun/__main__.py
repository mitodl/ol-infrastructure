"""Manage Mailgun sending domains and their Route53 DNS records."""

import functools
from collections.abc import Sequence
from typing import Any

import pulumi
import pulumi_mailgun as mailgun
from pulumi import Config
from pulumi_aws import route53
from pulumi_mailgun.outputs import DomainSendingRecordsSet

from ol_infrastructure.lib.aws.route53_helper import (
    lookup_zone_id_from_domain,
    route53_record_opts,
)
from ol_infrastructure.lib.mailgun_helper import (
    mailgun_credential_opts,
    mailgun_domain_opts,
)

mailgun_config = Config("mailgun")
ol_mailgun_config = Config("ol_mailgun")
api_key = mailgun_config.require("apiKey")
domains: list[dict[str, Any]] = ol_mailgun_config.require_object("domains")

# DMARC policy record value - uniform across all Mailgun-managed domains
DMARC_RECORD_VALUE = (
    "v=DMARC1; p=none; pct=100; fo=1; ri=3600;"
    " rua=mailto:e00d0fc6@dmarc.mailgun.org,mailto:b0bb505c@inbox.ondmarc.com;"
    " ruf=mailto:e00d0fc6@dmarc.mailgun.org,mailto:b0bb505c@inbox.ondmarc.com;"
)

thirty_minutes = 60 * 30

# SPF includes used when a domain's config does not set ``spf_includes``.
DEFAULT_SPF_INCLUDES = ["mailgun.org"]


def apex_txt_records(domain_cfg: dict[str, Any]) -> list[str]:
    """Return every TXT value for a domain's apex record.

    Route53 holds all TXT values for a name in one record set, so this record
    replaces whatever is there. ``spf_includes`` lists the services allowed to
    send as the domain (for example Zendesk or HubSpot alongside Mailgun), and
    ``extra_txt_records`` keeps the other apex TXT values, such as site
    verification tokens, that would otherwise be deleted.

    :param domain_cfg: One entry from the ``ol_mailgun:domains`` stack config

    :returns: The SPF record followed by any extra TXT values
    """
    includes: list[str] = domain_cfg.get("spf_includes", DEFAULT_SPF_INCLUDES)
    spf_record = " ".join(
        ["v=spf1", *(f"include:{include}" for include in includes), "~all"]
    )
    return [spf_record, *domain_cfg.get("extra_txt_records", [])]


# Route53 allows at most 255 characters in each string of a TXT value.
TXT_STRING_MAX_LENGTH = 255


def dkim_txt_value(
    sending_records: Sequence[DomainSendingRecordsSet],
    record_name: str,
) -> str:
    """Return the DKIM TXT value Mailgun publishes for ``record_name``.

    Mailgun lists the SPF record first, then DKIM, then tracking CNAMEs (some
    domains also have extra pdk CNAMEs). The DKIM record is found by name rather
    than by position.

    :param sending_records: The domain's ``sending_records_sets``
    :param record_name: The DKIM record name, e.g. ``mx._domainkey.example.com``

    :returns: The DKIM value, split into two strings if it is too long for one
    :raises ValueError: If Mailgun has no sending record with that name
    """
    value = next(
        (
            record.value
            for record in sending_records
            if record.name == record_name and record.value
        ),
        None,
    )
    if value is None:
        names = sorted(str(record.name) for record in sending_records)
        msg = (
            f"Mailgun has no DKIM record named {record_name!r} (it has {names})."
            " Set dkim_selector for this domain in the stack config."
        )
        raise ValueError(msg)
    if len(value) <= TXT_STRING_MAX_LENGTH:
        return value
    return f'{value[:254]}""{value[254:]}'


# The Production stack first managed mail.learn.mit.edu under these names. The
# aliases carry those resources over to the per-domain names, so Pulumi does not
# delete them (and the live Mailgun domain and DNS records) as resources it no
# longer declares.
LEGACY_RESOURCE_NAMES: dict[str, dict[str, str]] = {
    "mail.learn.mit.edu": {
        "domain": "ol-mailgun-mitlearn-domain-production",
        "spf": "ol-mailgun-mitlearn-spf-record",
        "dkim": "ol-mailgun-mitlearn-dkim-record",
        "mx": "ol-mailgun-mitlearn-mx-record",
        "tracking": "ol-mailgun-mitlearn-tracking-record",
    },
}


def with_legacy_alias(
    opts: pulumi.ResourceOptions, domain_name: str, resource_kind: str
) -> pulumi.ResourceOptions:
    """Add an alias to a resource's earlier name, if it had one.

    A resource with a legacy name is already in state, so any import is dropped.
    Pulumi would otherwise plan to replace it (delete and recreate).
    """
    legacy_name = LEGACY_RESOURCE_NAMES.get(domain_name, {}).get(resource_kind)
    if legacy_name is None:
        return opts
    aliased = pulumi.ResourceOptions.merge(
        opts, pulumi.ResourceOptions(aliases=[pulumi.Alias(name=legacy_name)])
    )
    aliased.import_ = None
    return aliased


for domain_cfg in domains:
    name: str = domain_cfg["name"]
    managed: bool = domain_cfg.get("managed", False)
    region: str = domain_cfg.get("region", "us")
    dkim_selector: str = domain_cfg.get("dkim_selector", "mx")
    dkim_record_name = f"{dkim_selector}._domainkey.{name}"

    zone_id = lookup_zone_id_from_domain(name)
    if zone_id is None:
        msg = f"No Route53 hosted zone found for domain '{name}'"
        raise ValueError(msg)

    # --- Mailgun domain ---
    mg_domain = mailgun.Domain(
        f"ol-mailgun-domain-{name}",
        click_tracking=domain_cfg.get("click_tracking", True),
        dkim_key_size=domain_cfg.get("dkim_key_size", 2048),
        dkim_selector=dkim_selector,
        force_dkim_authority=domain_cfg.get("force_dkim_authority", True),
        name=name,
        open_tracking=domain_cfg.get("open_tracking", True),
        region=region,
        smtp_password=(
            pulumi.Output.secret(domain_cfg["smtp_password"])
            if "smtp_password" in domain_cfg
            else None
        ),
        spam_action=domain_cfg.get("spam_action", "block"),
        use_automatic_sender_security=domain_cfg.get(
            "use_automatic_sender_security", True
        ),
        web_scheme=domain_cfg.get("web_scheme", "https"),
        wildcard=domain_cfg.get("wildcard", False),
        opts=with_legacy_alias(
            mailgun_domain_opts(name, api_key, managed=managed, region=region),
            name,
            "domain",
        ),
    )

    # --- SMTP credentials (one or more per domain) ---
    for cred in domain_cfg.get("credentials", []):
        login: str = cred["login"]
        mailgun.DomainCredential(
            f"ol-mailgun-credential-{login}-{name}",
            domain=mg_domain.id,
            login=login,
            password=pulumi.Output.secret(cred["smtp_password"]),
            opts=mailgun_credential_opts(
                name, login, api_key, managed=managed, region=region
            ),
        )

    # --- Route53 records ---
    route53.Record(
        f"ol-mailgun-spf-{name}",
        name=name,
        type="TXT",
        ttl=thirty_minutes,
        records=apex_txt_records(domain_cfg),
        zone_id=zone_id,
        opts=with_legacy_alias(
            route53_record_opts(zone_id, name, "TXT", managed=managed), name, "spf"
        ),
    )

    # Mailgun sets the DKIM value; we read it back from the domain resource.
    # The provider does not support uploading a custom DKIM value despite the UI
    # offering that option. dkim_selector must match the selector Mailgun
    # actually uses for the domain, which varies (mx, smtp, k1, pic, krs).
    route53.Record(
        f"ol-mailgun-dkim-{name}",
        name=dkim_record_name,
        type="TXT",
        ttl=thirty_minutes,
        records=[
            mg_domain.sending_records_sets.apply(
                functools.partial(dkim_txt_value, record_name=dkim_record_name)
            )
        ],
        zone_id=zone_id,
        allow_overwrite=True,
        opts=with_legacy_alias(
            route53_record_opts(zone_id, dkim_record_name, "TXT", managed=managed),
            name,
            "dkim",
        ),
    )

    route53.Record(
        f"ol-mailgun-mx-{name}",
        name=name,
        type="MX",
        ttl=thirty_minutes,
        records=["10 mxa.mailgun.org", "10 mxb.mailgun.org"],
        zone_id=zone_id,
        opts=with_legacy_alias(
            route53_record_opts(zone_id, name, "MX", managed=managed), name, "mx"
        ),
    )

    route53.Record(
        f"ol-mailgun-tracking-{name}",
        name=f"email.{name}",
        type="CNAME",
        ttl=thirty_minutes,
        records=["mailgun.org"],
        zone_id=zone_id,
        opts=with_legacy_alias(
            route53_record_opts(zone_id, f"email.{name}", "CNAME", managed=managed),
            name,
            "tracking",
        ),
    )

    route53.Record(
        f"ol-mailgun-dmarc-{name}",
        name=f"_dmarc.{name}",
        type="TXT",
        ttl=thirty_minutes,
        records=[DMARC_RECORD_VALUE],
        zone_id=zone_id,
        opts=route53_record_opts(zone_id, f"_dmarc.{name}", "TXT", managed=managed),
    )
