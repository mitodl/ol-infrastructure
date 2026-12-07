from collections.abc import Sequence
from typing import Any

import pulumi
import pulumi_mailgun as mailgun
from pulumi import Config
from pulumi_aws import route53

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

MAILGUN_SPF_RECORD = "v=spf1 include:mailgun.org ~all"
# Route53 rejects TXT strings longer than 255 characters, so longer values (2048-bit
# DKIM keys) are split into quoted chunks. 254 matches the split in the live records.
TXT_CHUNK_LENGTH = 254

thirty_minutes = 60 * 30


def dkim_record_value(
    sending_records: Sequence[mailgun.outputs.DomainSendingRecordsSet],
    record_name: str,
) -> str:
    """Return the DKIM TXT value from a Mailgun domain's sending records.

    The order of the sending records differs between created and imported domains,
    so the DKIM record is found by type and name rather than by position.

    :param sending_records: The domain's ``sending_records_sets``
    :param record_name: The DKIM record name, ``<selector>._domainkey.<domain>``
    :returns: The DKIM value, split into chunks Route53 accepts
    :rtype: str
    """
    value = next(
        (
            record.value
            for record in sending_records
            if record.record_type == "TXT"
            and record.name == record_name
            and record.value
        ),
        None,
    )
    if value is None:
        msg = (
            f"Mailgun reports no TXT sending record named {record_name!r}; set the "
            "domain's dkim_selector to the selector Mailgun signs with"
        )
        raise ValueError(msg)
    return '""'.join(
        value[i : i + TXT_CHUNK_LENGTH] for i in range(0, len(value), TXT_CHUNK_LENGTH)
    )


def legacy_alias_opts(
    domain_cfg: dict[str, Any], kind: str, opts: pulumi.ResourceOptions
) -> pulumi.ResourceOptions:
    """Alias a resource to the name an older version of this program gave it.

    Without the alias Pulumi would delete the old resource and import its live
    object under the new name, and the delete would remove the live object. The
    aliased resource is already in state, so any import option is dropped; importing
    over it would replace it.

    :param domain_cfg: The domain's entry from ``ol_mailgun:domains``
    :param kind: Key into the domain's ``legacy_resource_names``
    :param opts: The resource's options
    :returns: ``opts``, aliased to the legacy name if the domain lists one
    :rtype: pulumi.ResourceOptions
    """
    legacy_name = domain_cfg.get("legacy_resource_names", {}).get(kind)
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

    dkim_record_name = f"{domain_cfg.get('dkim_selector', 'mx')}._domainkey.{name}"

    zone_id = lookup_zone_id_from_domain(name)
    if zone_id is None:
        msg = f"No Route53 hosted zone found for domain '{name}'"
        raise ValueError(msg)

    # --- Mailgun domain ---
    mg_domain = mailgun.Domain(
        f"ol-mailgun-domain-{name}",
        click_tracking=domain_cfg.get("click_tracking", True),
        dkim_key_size=domain_cfg.get("dkim_key_size", 2048),
        dkim_selector=domain_cfg.get("dkim_selector", "mx"),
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
        opts=legacy_alias_opts(
            domain_cfg,
            "domain",
            mailgun_domain_opts(name, api_key, managed=managed, region=region),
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
    # The apex TXT record set also holds values other services need (domain
    # verification, delegation tokens), so those are kept alongside the SPF value.
    route53.Record(
        f"ol-mailgun-spf-{name}",
        name=name,
        type="TXT",
        ttl=thirty_minutes,
        records=[
            *domain_cfg.get("extra_txt_records", []),
            domain_cfg.get("spf", MAILGUN_SPF_RECORD),
        ],
        zone_id=zone_id,
        opts=legacy_alias_opts(
            domain_cfg,
            "spf",
            route53_record_opts(zone_id, name, "TXT", managed=managed),
        ),
    )

    # Mailgun sets the DKIM value; we read it back from the domain resource.
    # The provider does not support uploading a custom DKIM value despite the UI
    # offering that option.
    route53.Record(
        f"ol-mailgun-dkim-{name}",
        name=dkim_record_name,
        type="TXT",
        ttl=thirty_minutes,
        records=[
            mg_domain.sending_records_sets.apply(
                lambda records, record_name=dkim_record_name: dkim_record_value(
                    records, record_name
                )
            )
        ],
        zone_id=zone_id,
        allow_overwrite=True,
        opts=legacy_alias_opts(
            domain_cfg,
            "dkim",
            route53_record_opts(zone_id, dkim_record_name, "TXT", managed=managed),
        ),
    )

    route53.Record(
        f"ol-mailgun-mx-{name}",
        name=name,
        type="MX",
        ttl=thirty_minutes,
        records=["10 mxa.mailgun.org", "10 mxb.mailgun.org"],
        zone_id=zone_id,
        opts=legacy_alias_opts(
            domain_cfg,
            "mx",
            route53_record_opts(zone_id, name, "MX", managed=managed),
        ),
    )

    route53.Record(
        f"ol-mailgun-tracking-{name}",
        name=f"email.{name}",
        type="CNAME",
        ttl=thirty_minutes,
        records=["mailgun.org"],
        zone_id=zone_id,
        opts=legacy_alias_opts(
            domain_cfg,
            "tracking",
            route53_record_opts(zone_id, f"email.{name}", "CNAME", managed=managed),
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
