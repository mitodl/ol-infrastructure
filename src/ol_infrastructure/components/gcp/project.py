"""Pulumi management of the resources that live inside a single GCP project.

An :class:`OLGCPProject` owns the GCP resource types that the credential
inventory in ``docs/plans/gcp-service-account-consumer-map.md`` found to be
both load-bearing and Pulumi-manageable, plus the federation that replaces
downloaded keys:

* **enabled services** -- ``gcp.projects.Service``
* **service accounts and their project role bindings** -- ``gcp.serviceaccount``
* **API keys, with mandatory restrictions** -- ``gcp.projects.ApiKey``
* **reCAPTCHA web keys, with mandatory allowed domains** --
  ``gcp.recaptcha.EnterpriseKey``
* **workload identity pools and their OIDC providers** --
  ``gcp.iam.WorkloadIdentityPool`` / ``WorkloadIdentityPoolProvider``
* **Data Access audit logs and the log bucket that keeps them** --
  ``gcp.projects.IAMAuditConfig``, ``gcp.logging.ProjectBucketConfig`` /
  ``ProjectSink``
* **alerts on misused service accounts** -- ``gcp.monitoring.AlertPolicy`` /
  ``NotificationChannel``

It deliberately does *not* create the project itself. ``mitol01``, the
consolidation target, already exists; whether further ``mitol`` projects can be
provisioned is an open question with IS&T. Either way this component takes the
project id as configuration and leaves the project alone.

Note what "adopt" can and cannot mean here. Service accounts and API keys
**cannot be moved between GCP projects** -- there is no API for it. So
``import_id`` only ever applies to a resource already resident in the target
project. Consolidating one out of a legacy project means creating its
replacement here, which yields a new service-account email or a new key string,
and therefore requires every external grant to be re-issued and the consuming
application to be redeployed. That work lives outside Pulumi.

It also deliberately does not create service-account *keys*. Downloaded key
material is what this whole migration exists to remove; a workload that needs
to authenticate as a service account gets Workload Identity Federation, and a
credential that genuinely cannot is created by hand and recorded as an
exception.

Generic OAuth 2.0 clients ("Sign in with Google") are absent because no API
can manage them: there is no create, update or even *list* API. They are
hand-created and stored in Vault/SOPS.

A reCAPTCHA key's site key is baked into deployed frontends, so replacing one
is an application release rather than an infrastructure change. The key's
legacy secret, which classic ``siteverify`` needs, is not exposed by the
provider at all; see the reCAPTCHA section of
``infrastructure/gcp/README.md`` for how it is read and how a property is cut
over.
"""

import json
import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Any

import pulumi_gcp as gcp
from pulumi import ComponentResource, Output, Resource, ResourceOptions
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ol_infrastructure.lib.ol_types import GCPBase

RECAPTCHA_SERVICE = "recaptchaenterprise.googleapis.com"
RECAPTCHA_ADMIN_ROLE = "roles/recaptchaenterprise.admin"
LOGGING_SERVICE = "logging.googleapis.com"
LOGGING_CONFIG_ROLE = "roles/logging.configWriter"
MONITORING_SERVICE = "monitoring.googleapis.com"
# Creating a log-based policy also needs logging.notificationRules.create, which
# LOGGING_CONFIG_ROLE carries.
MONITORING_ROLES = (
    "roles/monitoring.alertPolicyEditor",
    "roles/monitoring.notificationChannelEditor",
)
MISUSE_ALERT_REPEAT_INTERVAL = "300s"
# Longer than a weekend, so an alert cannot close itself before someone looks.
MISUSE_ALERT_AUTO_CLOSE = "604800s"
DATA_ACCESS_LOG_TYPES = ("ADMIN_READ", "DATA_READ", "DATA_WRITE")
# A principal from a pool whose provider maps google.subject to
# "<provider_id>::" + assertion.sub. Groups: project number, pool, provider, sub.
FEDERATED_SUBJECT_MEMBER = re.compile(
    r"principal://iam\.googleapis\.com/projects/(\d+)/locations/global/"
    r"workloadIdentityPools/([^/]+)/subject/([^:]+)::(.+)"
)


class APIKeyRestrictionType(StrEnum):
    """The restriction shapes an API key may carry.

    ``api_targets`` is orthogonal to the other four -- it limits *which APIs*
    a key may call, while android/browser/ios/server limit *who* may call. A
    key needs at least one of the five; six keys in the legacy estate carry
    none at all, including the only unrestricted key actually serving traffic.
    """

    android = "android_key_restrictions"
    api_targets = "api_targets"
    browser = "browser_key_restrictions"
    ios = "ios_key_restrictions"
    server = "server_key_restrictions"


class OLGCPServiceAccountIAMMemberConfig(BaseModel):
    """A grant *on* a service account, rather than one held *by* it.

    Two distinct things use this, and conflating them is easy:

    * ``roles/iam.workloadIdentityUser`` for a ``principalSet://`` -- which
      external workload may exchange its identity for this account's token.
    * ``roles/iam.serviceAccountTokenCreator`` for a person or Google group --
      who may impersonate this account from a laptop.

    Both are service-account-level IAM, invisible in the project IAM policy,
    and therefore easy to leave as undocumented console clicks.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    role: str
    member: str
    import_id: str | None = None


class OLGCPServiceAccountConfig(BaseModel):
    """A service account, the roles it holds, and the grants held on it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    account_id: str
    display_name: str
    description: str = ""
    # Project-level roles this account HOLDS. Resource-level grants (a specific
    # bucket, a specific dataset) belong on the resource, not here.
    project_roles: list[str] = Field(default_factory=list)
    # Grants held ON this account -- impersonation and federation. See
    # OLGCPServiceAccountIAMMemberConfig.
    iam_members: list[OLGCPServiceAccountIAMMemberConfig] = Field(default_factory=list)
    # Set to the live resource id to adopt an existing account instead of
    # creating one. See docs/plans/gcp-consolidation-into-mitol01.md for the id
    # format of each resource type.
    import_id: str | None = None


class OLGCPProjectIAMMemberConfig(BaseModel):
    """A project-level role held by a principal this stack does not create.

    For Google-managed accounts that a Google product writes into the project
    with, e.g. Search Console's bulk export account. A service account declared
    under ``service_accounts`` takes its roles from ``project_roles`` instead.
    """

    role: str
    member: str


class OLGCPAPIKeyConfig(BaseModel):
    """An API key. Restrictions are required, not optional."""

    # A misspelled service_account would otherwise create an unbound key.
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    key_name: str
    display_name: str
    restrictions: dict[str, Any]
    # account_id of a declared service account. Calls made with the key run as
    # that account. The Gemini API calls these authorization keys.
    service_account: str | None = None
    import_id: str | None = None
    # For a key this stack created. Set it once a consumer holds the key
    # string: a replacement mints a new string and breaks that consumer.
    protect: bool = False

    @model_validator(mode="after")
    def enforce_restrictions(self) -> "OLGCPAPIKeyConfig":
        valid = {member.value for member in APIKeyRestrictionType}
        # Every key is checked, not just the ones carrying a value. A misspelled
        # key with an empty value would otherwise pass here and then fail much
        # later, as an unexpected keyword to ApiKeyRestrictionsArgs during stack
        # evaluation.
        if unknown := set(self.restrictions) - valid:
            msg = f"Unknown API key restriction(s) {sorted(unknown)}. Valid: {sorted(valid)}"  # noqa: E501
            raise ValueError(msg)
        declared = {
            key
            for key, value in self.restrictions.items()
            if value not in (None, [], {})
        }
        if not declared:
            msg = (
                f"API key {self.key_name} declares no restrictions. An "
                "unrestricted key is usable by anyone who obtains it against "
                "every API enabled on the project. Restrict it by caller "
                "(browser/server/android/ios) or by API (api_targets), or "
                "delete the key."
            )
            raise ValueError(msg)
        return self


class RecaptchaIntegrationType(StrEnum):
    """How a site renders the reCAPTCHA widget.

    These are the three types a classic integration (``api.js`` plus
    ``siteverify``) can use: CHECKBOX is v2 "I'm not a robot", INVISIBLE is v2
    invisible, SCORE is v3. ``integration_type`` is ForceNew in the provider,
    so changing it mints a new site key.
    """

    checkbox = "CHECKBOX"
    invisible = "INVISIBLE"
    score = "SCORE"


# A bare hostname. The provider documents an allowed domain as a host with no
# path, port, query or fragment; checking it here fails the preview rather than
# the apply.
RECAPTCHA_DOMAIN_PATTERN = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"
)


class OLGCPRecaptchaKeyConfig(BaseModel):
    """A reCAPTCHA key for a website. Allowed domains are required."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    key_name: str
    display_name: str
    integration_type: RecaptchaIntegrationType
    # Subdomains of each entry are allowed implicitly. allow_all_domains is not
    # offered: a site key is public, so a key without a domain list can be
    # lifted from one page and used on any other.
    allowed_domains: list[str]
    import_id: str | None = None
    # As for API keys: set it once a frontend renders the site key, because a
    # replacement mints a new one.
    protect: bool = False

    @field_validator("allowed_domains")
    @classmethod
    def require_bare_domains(cls, domains: list[str]) -> list[str]:
        """Refuse an empty domain list or anything but a bare hostname."""
        if not domains:
            msg = "A reCAPTCHA key must declare at least one allowed domain."
            raise ValueError(msg)
        if invalid := [
            domain
            for domain in domains
            if not RECAPTCHA_DOMAIN_PATTERN.fullmatch(domain)
        ]:
            msg = (
                f"Invalid reCAPTCHA domain(s) {invalid}: use lowercase bare "
                "hostnames, e.g. rc.learn.mit.edu, with no scheme, port or path."
            )
            raise ValueError(msg)
        return domains


# Pool and provider ids share one contract: 4-32 lowercase letters, digits or
# hyphens, and the "gcp-" prefix is reserved by Google.
WORKLOAD_IDENTITY_ID_PATTERN = re.compile(r"[a-z0-9-]{4,32}")


def validate_workload_identity_id(value: str) -> str:
    """Reject an id GCP would refuse at create time rather than at plan time."""
    if not WORKLOAD_IDENTITY_ID_PATTERN.fullmatch(value) or value.startswith("gcp-"):
        msg = (
            f"{value!r} is not a valid workload identity pool/provider id: use "
            "4-32 lowercase letters, digits or hyphens, not starting with 'gcp-'."
        )
        raise ValueError(msg)
    return value


class OLGCPOIDCProviderConfig(BaseModel):
    """An OIDC issuer whose tokens a workload identity pool accepts.

    The motivating case is an EKS cluster: its service-account tokens are JWTs
    signed by a per-cluster public issuer, so a pod can exchange a projected
    token for a Google access token with no key material at rest.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    provider_id: str
    display_name: str
    # An Output when resolved from another stack, e.g. an EKS cluster's issuer.
    issuer_uri: str | Output
    # The `sub` claims (system:serviceaccount:<namespace>:<name>) this provider
    # exchanges at all. Without a condition, any service account's token from
    # the issuer gets a federated token, which reaches any grant made to the
    # whole pool (principalSet) even though no account binding names it.
    allowed_subjects: list[str] = Field(min_length=1)
    # A disabled provider refuses every exchange but keeps its config, so
    # re-enabling it is a one-line change rather than a recreate.
    disabled: bool = False

    _validate_provider_id = field_validator("provider_id")(
        validate_workload_identity_id
    )

    @property
    def attribute_condition(self) -> str:
        """CEL that admits only the allowed subjects.

        :returns: e.g. ``assertion.sub in ["system:serviceaccount:a:b"]``.
        :rtype: str
        """
        return f"assertion.sub in {json.dumps(sorted(self.allowed_subjects))}"


class OLGCPWorkloadIdentityPoolConfig(BaseModel):
    """A workload identity pool and the OIDC providers that feed it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    pool_id: str
    display_name: str
    description: str = ""
    oidc_providers: list[OLGCPOIDCProviderConfig] = Field(default_factory=list)

    _validate_pool_id = field_validator("pool_id")(validate_workload_identity_id)


class OLGCPAuditLogConfig(BaseModel):
    """Which APIs write Data Access audit logs, and how long audit logs are kept.

    Google writes Admin Activity logs for every API and keeps them 400 days.
    Data Access logs, which record reads, token exchanges and model calls, are
    off for most APIs until enabled, and the ``_Default`` bucket keeps them 30
    days.
    """

    data_access_services: list[str] = Field(min_length=1)
    retention_days: int = Field(gt=30, le=3650)


class OLGCPMisuseAlertConfig(BaseModel):
    """Alerts on service accounts used, or changed, by someone who should not.

    Both read the project's audit logs, so ``audit_logs`` must be on.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # CIDR ranges our workloads call Google from.
    trusted_source_ranges: Output[list[str]] | list[str]
    # Accounts whose job is to manage IAM, called from addresses we can't list.
    exempt_service_accounts: list[str] = Field(default_factory=list)
    webhook_url: str
    webhook_username: str
    webhook_password: Output[str] | str = Field(repr=False)


class OLGCPProjectConfig(GCPBase):
    """Configuration for the resources managed inside one GCP project."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Service names as GCP knows them, e.g. "youtube.googleapis.com".
    enabled_services: list[str] = Field(default_factory=list)
    service_accounts: list[OLGCPServiceAccountConfig] = Field(default_factory=list)
    project_iam_members: list[OLGCPProjectIAMMemberConfig] = Field(default_factory=list)
    api_keys: list[OLGCPAPIKeyConfig] = Field(default_factory=list)
    recaptcha_keys: list[OLGCPRecaptchaKeyConfig] = Field(default_factory=list)
    workload_identity_pools: list[OLGCPWorkloadIdentityPoolConfig] = Field(
        default_factory=list
    )
    audit_logs: OLGCPAuditLogConfig | None = None
    misuse_alerts: OLGCPMisuseAlertConfig | None = None
    # Required whenever api_keys are declared. The API Keys API identifies a
    # project by NUMBER, so a key read back from GCP always carries the number
    # in its `project` field. Declaring the id instead produces a permanent
    # diff on a replacement-forcing field -- which for an API key means a new
    # key string and a broken consumer.
    project_number: str | None = None

    @model_validator(mode="after")
    def require_audit_logs_for_misuse_alerts(self) -> "OLGCPProjectConfig":
        """Reject alerts that would read logs nothing writes."""
        if self.misuse_alerts is not None and self.audit_logs is None:
            msg = "misuse_alerts reads the audit logs, so audit_logs must be set."
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def require_project_number_for_api_keys(self) -> "OLGCPProjectConfig":
        if self.api_keys and not self.project_number:
            msg = (
                f"{self.project_id} declares api_keys but no project_number. "
                "gcp.projects.ApiKey stores the project NUMBER, so omitting it "
                "makes every plan want to replace the key -- issuing a new key "
                "string and breaking whatever holds the old one. Find it with "
                f"`gcloud projects describe {self.project_id} "
                "--format='value(projectNumber)'`."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def require_key_accounts_be_declared(self) -> "OLGCPProjectConfig":
        """Reject an API key bound to a service account this stack doesn't manage."""
        declared = {account.account_id for account in self.service_accounts}
        for api_key in self.api_keys:
            if api_key.service_account and api_key.service_account not in declared:
                msg = (
                    f"API key {api_key.key_name} is bound to service account "
                    f"{api_key.service_account}, which service_accounts does not "
                    "declare."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def require_bound_subjects_be_allowed(self) -> "OLGCPProjectConfig":
        """Reject a binding to a federated subject its provider's condition refuses.

        Such a binding creates cleanly and fails only at token exchange.
        """
        allowed = {
            (pool.pool_id, provider.provider_id): set(provider.allowed_subjects)
            for pool in self.workload_identity_pools
            for provider in pool.oidc_providers
        }
        configured_pools = {pool.pool_id for pool in self.workload_identity_pools}
        grants = [
            (account.account_id, grant.member)
            for account in self.service_accounts
            for grant in account.iam_members
        ] + [
            ("project_iam_members", grant.member) for grant in self.project_iam_members
        ]
        for holder, member in grants:
            match = FEDERATED_SUBJECT_MEMBER.fullmatch(member)
            if not match:
                continue
            project_number, pool_id, provider_id, subject = match.groups()
            if pool_id not in configured_pools:
                # A pool in another project is not ours to check. One in this
                # project that is not declared here is a typo.
                if project_number == self.project_number:
                    msg = (
                        f"{holder} binds {subject} through pool {pool_id}, which "
                        f"{self.project_id} does not declare"
                    )
                    raise ValueError(msg)
                continue
            if (pool_id, provider_id) not in allowed:
                msg = (
                    f"{holder} binds {subject} through provider "
                    f"{provider_id}, which pool {pool_id} does not declare"
                )
                raise ValueError(msg)
            if subject not in allowed[pool_id, provider_id]:
                msg = (
                    f"{holder} binds {subject} through "
                    f"{pool_id}/{provider_id}, whose allowed_subjects are "
                    f"{sorted(allowed[pool_id, provider_id])}"
                )
                raise ValueError(msg)
        return self


def workload_account_filter(
    project_id: str,
    exempt_accounts: Sequence[str],
    field: str = "protoPayload.authenticationInfo.principalEmail",
) -> str:
    """Match audit log entries where ``field`` is one of the project's accounts.

    The default field is the account that made the call.
    """
    domain = f"@{project_id}.iam.gserviceaccount.com"
    return " AND ".join(
        [
            f'{field}=~"{re.escape(domain)}$"',
            *(f'{field}!="{account}{domain}"' for account in exempt_accounts),
        ]
    )


def outside_use_filter(
    project_id: str, exempt_accounts: Sequence[str], trusted_ranges: Sequence[str]
) -> str:
    """Match a service account's token being minted or used outside our network.

    A federated workload's mint is logged as made by the account it becomes. A
    user's, or another account's, is logged as made by them, with the account the
    token is for only in ``resource.labels.email_id``.

    Google logs its own infrastructure's calls with a word such as ``private`` in
    place of an address. ``ip_in_net`` is false for those, so only entries with an
    IPv4 or IPv6 address are considered.

    :raises ValueError: With no trusted ranges, which would match every call.
    """
    if not trusted_ranges:
        msg = "At least one trusted source range is required."
        raise ValueError(msg)
    caller = "protoPayload.requestMetadata.callerIp"
    trusted = " OR ".join(
        f'ip_in_net({caller}, "{cidr}")' for cidr in sorted(trusted_ranges)
    )
    used_by = workload_account_filter(project_id, exempt_accounts)
    minted_for = workload_account_filter(
        project_id, exempt_accounts, "resource.labels.email_id"
    )
    return (
        '(log_id("cloudaudit.googleapis.com/data_access")'
        ' OR log_id("cloudaudit.googleapis.com/activity"))'
        f" AND (({used_by})"
        ' OR (protoPayload.serviceName="iamcredentials.googleapis.com"'
        f" AND {minted_for}))"
        f' AND ({caller}=~"^[0-9]+\\." OR {caller}:":") AND NOT ({trusted})'
    )


def iam_change_filter(project_id: str, exempt_accounts: Sequence[str]) -> str:
    """Match an IAM change tried by a workload, or a key created by anyone.

    Refused attempts match too. No workload account holds a role that allows
    these calls, and nobody should be creating service account keys.
    """
    return (
        'log_id("cloudaudit.googleapis.com/activity") AND ('
        'protoPayload.methodName:("CreateServiceAccountKey" OR '
        '"UploadServiceAccountKey") OR ('
        '(protoPayload.serviceName=("iam.googleapis.com" OR '
        '"cloudresourcemanager.googleapis.com" OR "apikeys.googleapis.com")'
        # SetIamPolicy on a dataset, setIamPermissions on a bucket, and so on.
        ' OR protoPayload.methodName:"setIam")'
        f" AND {workload_account_filter(project_id, exempt_accounts)}))"
    )


class OLGCPProject(ComponentResource):
    """Adopt and manage the contents of an existing GCP project."""

    def __init__(
        self,
        name: str,
        config: OLGCPProjectConfig,
        opts: ResourceOptions | None = None,
    ):
        super().__init__("ol:infrastructure:gcp:Project", name, None, opts)
        child_opts = ResourceOptions(parent=self).merge(opts)

        self.project_id = config.project_id
        self.services: dict[str, gcp.projects.Service] = {}
        self.service_accounts: dict[str, gcp.serviceaccount.Account] = {}
        self.service_account_emails: dict[str, Output[str]] = {}
        self.api_keys: dict[str, gcp.projects.ApiKey] = {}
        self.recaptcha_keys: dict[str, gcp.recaptcha.EnterpriseKey] = {}
        # Keyed (account_id, role).
        self.project_role_grants: dict[tuple[str, str], gcp.projects.IAMMember] = {}
        # Keyed (member, role).
        self.project_iam_members: dict[tuple[str, str], gcp.projects.IAMMember] = {}
        # Keyed "<pool_id>/<provider_id>"; provider ids are only unique per pool.
        self.workload_identity_providers: dict[
            str, gcp.iam.WorkloadIdentityPoolProvider
        ] = {}

        for service in config.enabled_services:
            # disable_on_destroy is set explicitly rather than left to the
            # provider default: removing a service from this stack must never
            # turn the API off underneath whatever else is calling it. Nothing
            # in the legacy estate is well enough understood for that to be
            # safe, and several projects have consumers that emit no GCP-side
            # usage signal at all (reCAPTCHA classic, GCS reads).
            self.services[service] = gcp.projects.Service(
                f"{name}-service-{service.replace('.', '-')}",
                project=config.project_id,
                service=service,
                disable_on_destroy=False,
                disable_dependent_services=False,
                opts=child_opts,
            )

        pools: list[gcp.iam.WorkloadIdentityPool] = []
        for pool_config in config.workload_identity_pools:
            pool = gcp.iam.WorkloadIdentityPool(
                f"{name}-wif-pool-{pool_config.pool_id}",
                project=config.project_id,
                workload_identity_pool_id=pool_config.pool_id,
                display_name=pool_config.display_name,
                description=pool_config.description,
                opts=child_opts,
            )
            pools.append(pool)
            for provider_config in pool_config.oidc_providers:
                self.workload_identity_providers[
                    f"{pool_config.pool_id}/{provider_config.provider_id}"
                ] = gcp.iam.WorkloadIdentityPoolProvider(
                    f"{name}-wif-provider-{pool_config.pool_id}-"
                    f"{provider_config.provider_id}",
                    project=config.project_id,
                    workload_identity_pool_id=pool.workload_identity_pool_id,
                    workload_identity_pool_provider_id=provider_config.provider_id,
                    display_name=provider_config.display_name,
                    # Principals are pool-scoped, so two clusters issuing the
                    # same `sub` (system:serviceaccount:<ns>:<name>) would
                    # otherwise map to one principal, and a grant meant for
                    # production would admit the CI cluster too. Prefixing the
                    # provider id keeps each issuer's subjects distinct.
                    attribute_mapping={
                        "google.subject": (
                            f'"{provider_config.provider_id}::" + assertion.sub'
                        ),
                    },
                    attribute_condition=provider_config.attribute_condition,
                    disabled=provider_config.disabled,
                    oidc=gcp.iam.WorkloadIdentityPoolProviderOidcArgs(
                        issuer_uri=provider_config.issuer_uri,
                    ),
                    opts=child_opts.merge(ResourceOptions(parent=pool)),
                )

        account_grants: dict[str, list[gcp.serviceaccount.IAMMember]] = {}
        for account in config.service_accounts:
            account_opts = adoption_opts(child_opts, account.import_id)
            service_account = gcp.serviceaccount.Account(
                f"{name}-service-account-{account.account_id}",
                project=config.project_id,
                account_id=account.account_id,
                display_name=account.display_name,
                description=account.description,
                opts=account_opts,
            )
            self.service_accounts[account.account_id] = service_account
            self.service_account_emails[account.account_id] = service_account.email
            for role in account.project_roles:
                role_slug = role.replace("/", "-").replace(".", "-")
                self.project_role_grants[account.account_id, role] = (
                    gcp.projects.IAMMember(
                        f"{name}-{account.account_id}-{role_slug}",
                        project=config.project_id,
                        role=role,
                        member=service_account.email.apply(
                            lambda email: f"serviceAccount:{email}"
                        ),
                        opts=child_opts,
                    )
                )
            account_grants[account.account_id] = []
            for index, grant in enumerate(account.iam_members):
                grant_slug = grant.role.rsplit("/", 1)[-1].replace(".", "-")
                account_grants[account.account_id].append(
                    gcp.serviceaccount.IAMMember(
                        f"{name}-{account.account_id}-{grant_slug}-{index}",
                        service_account_id=service_account.name,
                        role=grant.role,
                        member=grant.member,
                        # A principal:// or principalSet:// member naming a pool
                        # declared here must wait for that pool to exist.
                        opts=adoption_opts(
                            child_opts.merge(ResourceOptions(depends_on=pools)),
                            grant.import_id,
                        ),
                    )
                )

        for member_grant in config.project_iam_members:
            # The whole member and role, so two grants never share a name.
            member_slug = re.sub(r"[^A-Za-z0-9-]", "-", member_grant.member)
            role_slug = re.sub(r"[^A-Za-z0-9-]", "-", member_grant.role)
            self.project_iam_members[member_grant.member, member_grant.role] = (
                gcp.projects.IAMMember(
                    f"{name}-{member_slug}-{role_slug}",
                    project=config.project_id,
                    role=member_grant.role,
                    member=member_grant.member,
                    opts=child_opts,
                )
            )

        for api_key in config.api_keys:
            target_services = [
                self.services[target["service"]]
                for target in api_key.restrictions.get("api_targets") or []
                if target["service"] in self.services
            ]
            key_opts = credential_opts(
                child_opts,
                import_id=api_key.import_id,
                protect=api_key.protect,
                # Binding a key needs roles/iam.serviceAccountUser on its account.
                # As with the reCAPTCHA role below, a new grant can take minutes
                # to propagate, so the first apply can fail and pass on a re-run.
                depends_on=[
                    *target_services,
                    *account_grants.get(api_key.service_account or "", []),
                ],
            )
            self.api_keys[api_key.key_name] = gcp.projects.ApiKey(
                f"{name}-api-key-{api_key.key_name}",
                # The number, not the id -- see project_number on the config.
                project=config.project_number,
                display_name=api_key.display_name,
                restrictions=gcp.projects.ApiKeyRestrictionsArgs(
                    **api_key.restrictions
                ),
                service_account_email=(
                    self.service_account_emails[api_key.service_account]
                    if api_key.service_account
                    else None
                ),
                opts=key_opts,
            )

        recaptcha_services = (
            [self.services[RECAPTCHA_SERVICE]]
            if RECAPTCHA_SERVICE in self.services
            else []
        )
        # The stack's own identity needs this role to create a key. Waiting on
        # the grant orders the creates, but IAM can take minutes to propagate,
        # so the apply that adds the grant can still fail on the keys and pass
        # on a re-run.
        recaptcha_admin_grants = [
            grant
            for (_, role), grant in self.project_role_grants.items()
            if role == RECAPTCHA_ADMIN_ROLE
        ]
        for recaptcha_key in config.recaptcha_keys:
            self.recaptcha_keys[recaptcha_key.key_name] = gcp.recaptcha.EnterpriseKey(
                f"{name}-recaptcha-key-{recaptcha_key.key_name}",
                # The id, unlike ApiKey: the provider keeps the configured value
                # for `project` rather than reading it back from the API, so the
                # id does not produce a diff.
                project=config.project_id,
                display_name=recaptcha_key.display_name,
                web_settings=gcp.recaptcha.EnterpriseKeyWebSettingsArgs(
                    integration_type=recaptcha_key.integration_type.value,
                    allowed_domains=recaptcha_key.allowed_domains,
                ),
                opts=credential_opts(
                    child_opts,
                    import_id=recaptcha_key.import_id,
                    protect=recaptcha_key.protect,
                    depends_on=[*recaptcha_services, *recaptcha_admin_grants],
                ),
            )

        self._create_audit_logs(name, config, child_opts)
        self._create_misuse_alerts(name, config, child_opts)

        self.register_outputs(
            {
                "project_id": config.project_id,
                "service_account_emails": self.service_account_emails,
            }
        )

    def _api_access(self, service: str, roles: Sequence[str]) -> list[Resource]:
        """Return the grants and the API that this stack's own calls depend on.

        As for reCAPTCHA keys: the stack's own identity needs these roles, and
        the apply that adds the grant can fail until IAM propagates, then pass
        on a re-run.
        """
        access: list[Resource] = [
            grant
            for (_, role), grant in self.project_role_grants.items()
            if role in roles
        ]
        if service in self.services:
            access.append(self.services[service])
        return access

    def _create_audit_logs(
        self, name: str, config: OLGCPProjectConfig, opts: ResourceOptions
    ) -> None:
        """Enable Data Access logs and copy all audit logs to a retained bucket."""
        if config.audit_logs is None:
            return
        logging_opts = opts.merge(
            ResourceOptions(
                depends_on=self._api_access(LOGGING_SERVICE, [LOGGING_CONFIG_ROLE])
            )
        )
        bucket = gcp.logging.ProjectBucketConfig(
            f"{name}-audit-log-bucket",
            project=config.project_id,
            location="global",
            bucket_id="audit-logs",
            description="Cloud Audit Logs, kept for investigations.",
            retention_days=config.audit_logs.retention_days,
            opts=logging_opts.merge(ResourceOptions(protect=True)),
        )
        # A sink to a bucket in its own project needs no writer grant.
        sink = gcp.logging.ProjectSink(
            f"{name}-audit-log-sink",
            name="audit-logs",
            project=config.project_id,
            destination=bucket.id.apply(
                lambda bucket_id: f"logging.googleapis.com/{bucket_id}"
            ),
            filter='logName:"cloudaudit.googleapis.com"',
            unique_writer_identity=True,
            opts=logging_opts,
        )
        for service in config.audit_logs.data_access_services:
            gcp.projects.IAMAuditConfig(
                f"{name}-audit-config-{service.replace('.', '-')}",
                project=config.project_id,
                service=service,
                audit_log_configs=[
                    gcp.projects.IAMAuditConfigAuditLogConfigArgs(log_type=log_type)
                    for log_type in DATA_ACCESS_LOG_TYPES
                ],
                # A sink copies only what is logged after it exists.
                opts=opts.merge(ResourceOptions(depends_on=[sink])),
            )

    def _create_misuse_alerts(
        self, name: str, config: OLGCPProjectConfig, opts: ResourceOptions
    ) -> None:
        """Page when a service account is used or changed by an outsider."""
        alerts = config.misuse_alerts
        if alerts is None:
            return
        alert_opts = opts.merge(
            ResourceOptions(
                depends_on=[
                    *self._api_access(MONITORING_SERVICE, MONITORING_ROLES),
                    *self._api_access(LOGGING_SERVICE, [LOGGING_CONFIG_ROLE]),
                ]
            )
        )
        channel = gcp.monitoring.NotificationChannel(
            f"{name}-misuse-alert-channel",
            project=config.project_id,
            display_name="Rootly",
            type="webhook_basicauth",
            labels={
                "url": alerts.webhook_url,
                "username": alerts.webhook_username,
            },
            sensitive_labels=gcp.monitoring.NotificationChannelSensitiveLabelsArgs(
                password=alerts.webhook_password
            ),
            opts=alert_opts,
        )
        policies: dict[str, tuple[str, str, Output[str] | str]] = {
            "outside-use": (
                f"{config.project_id} service account used from outside our network",
                "A service account token was issued to, or used from, an address "
                "that is not one of our clusters. The token may be stolen.",
                Output.from_input(alerts.trusted_source_ranges).apply(
                    lambda ranges: outside_use_filter(
                        config.project_id, alerts.exempt_service_accounts, ranges
                    )
                ),
            ),
            "iam-change": (
                f"{config.project_id} unexpected IAM change",
                "A workload's service account tried to change IAM, or someone "
                "created a service account key.",
                iam_change_filter(config.project_id, alerts.exempt_service_accounts),
            ),
        }
        for key, (display_name, meaning, log_filter) in policies.items():
            gcp.monitoring.AlertPolicy(
                f"{name}-misuse-alert-{key}",
                project=config.project_id,
                display_name=display_name,
                combiner="OR",
                severity="CRITICAL",
                conditions=[
                    gcp.monitoring.AlertPolicyConditionArgs(
                        display_name=display_name,
                        condition_matched_log=gcp.monitoring.AlertPolicyConditionConditionMatchedLogArgs(
                            filter=log_filter,
                            label_extractors={
                                label: f"EXTRACT(protoPayload.{field})"
                                for label, field in {
                                    "principal": "authenticationInfo.principalEmail",
                                    "caller_ip": "requestMetadata.callerIp",
                                    "method": "methodName",
                                }.items()
                            },
                        ),
                    )
                ],
                alert_strategy=gcp.monitoring.AlertPolicyAlertStrategyArgs(
                    auto_close=MISUSE_ALERT_AUTO_CLOSE,
                    notification_rate_limit=gcp.monitoring.AlertPolicyAlertStrategyNotificationRateLimitArgs(
                        period=MISUSE_ALERT_REPEAT_INTERVAL
                    ),
                ),
                documentation=gcp.monitoring.AlertPolicyDocumentationArgs(
                    content=(
                        f"{meaning}\n\n"
                        "Account: ${log.extracted_label.principal}\n"
                        "Address: ${log.extracted_label.caller_ip}\n"
                        "Call: ${log.extracted_label.method}"
                    ),
                    mime_type="text/markdown",
                ),
                notification_channels=[channel.id],
                opts=alert_opts,
            )


def credential_opts(
    opts: ResourceOptions,
    *,
    import_id: str | None,
    protect: bool,
    depends_on: Sequence[Resource],
) -> ResourceOptions:
    """Options for a key whose value a consumer holds.

    Adoption as in :func:`adoption_opts`, explicit protection for a key this
    stack created, and an edge to the services it needs. Without that edge
    Pulumi creates the key in parallel with enabling its API, and the create
    can fail on first apply. A service this stack does not enable is assumed
    to be enabled out of band.
    """
    key_opts = adoption_opts(opts, import_id)
    if protect:
        key_opts = key_opts.merge(ResourceOptions(protect=True))
    if depends_on:
        key_opts = key_opts.merge(ResourceOptions(depends_on=list(depends_on)))
    return key_opts


def adoption_opts(opts: ResourceOptions, import_id: str | None) -> ResourceOptions:
    """Add import and protection options for a resource being adopted.

    ``protect`` travels with ``import_`` on purpose. An adopted resource is one
    that predates this stack and has consumers the stack does not know about,
    so a diff that resolves to a replacement -- which for a service account or
    an API key means the credential value changes -- has to fail loudly rather
    than proceed. Drop the protection deliberately, per resource, once the
    consumers are known.
    """
    if import_id is None:
        return opts
    return opts.merge(ResourceOptions(import_=import_id, protect=True))


__all__ = [
    "APIKeyRestrictionType",
    "OLGCPAPIKeyConfig",
    "OLGCPAuditLogConfig",
    "OLGCPMisuseAlertConfig",
    "OLGCPOIDCProviderConfig",
    "OLGCPProject",
    "OLGCPProjectConfig",
    "OLGCPProjectIAMMemberConfig",
    "OLGCPRecaptchaKeyConfig",
    "OLGCPServiceAccountConfig",
    "OLGCPServiceAccountIAMMemberConfig",
    "OLGCPWorkloadIdentityPoolConfig",
    "RecaptchaIntegrationType",
    "adoption_opts",
    "credential_opts",
    "iam_change_filter",
    "outside_use_filter",
]
