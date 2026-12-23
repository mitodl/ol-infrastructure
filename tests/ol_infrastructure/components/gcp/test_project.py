"""Tests for the OLGCPProject component and its configuration models.

The invariants under test are the ones the credential inventory in
``docs/plans/gcp-service-account-consumer-map.md`` showed the legacy estate
violating: unrestricted API keys, and services that could be disabled out from
under a consumer that emits no measurable traffic.
"""

from typing import Any

import pulumi
import pulumi_gcp as gcp
import pytest

from ol_infrastructure.components.gcp.project import (
    OLGCPAPIKeyConfig,
    OLGCPAuditLogConfig,
    OLGCPMisuseAlertConfig,
    OLGCPOIDCProviderConfig,
    OLGCPProject,
    OLGCPProjectConfig,
    OLGCPProjectIAMMemberConfig,
    OLGCPRecaptchaKeyConfig,
    OLGCPServiceAccountConfig,
    OLGCPServiceAccountIAMMemberConfig,
    OLGCPWorkloadIdentityPoolConfig,
    adoption_opts,
    iam_change_filter,
    outside_use_filter,
)
from ol_infrastructure.lib.ol_types import GCPBase


def valid_labels() -> dict[str, str]:
    return {"ou": "operations", "environment": "qa"}


class TestGCPBaseLabels:
    """GCP labels have a much narrower character set than AWS tags."""

    def test_required_labels_enforced(self):
        with pytest.raises(ValueError, match="Missing labels"):
            GCPBase(project_id="test-project", labels={"ou": "operations"})

    def test_invalid_business_unit_rejected(self):
        with pytest.raises(ValueError, match="not a valid business unit"):
            GCPBase(
                project_id="test-project",
                labels={"ou": "not-a-real-unit", "environment": "qa"},
            )

    def test_keys_and_values_are_lowercased(self):
        """``OU``/``Production`` are valid AWS tags but invalid GCP labels."""
        config = GCPBase(
            project_id="test-project",
            labels={"OU": "operations", "Environment": "Production"},
        )
        assert config.labels["ou"] == "operations"
        assert config.labels["environment"] == "production"

    def test_invalid_label_value_rejected(self):
        with pytest.raises(ValueError, match="not a valid GCP label value"):
            GCPBase(
                project_id="test-project",
                labels={
                    "ou": "operations",
                    "environment": "qa",
                    "owner": "person@mit.edu",
                },
            )

    def test_pulumi_managed_label_added(self):
        config = GCPBase(project_id="test-project", labels=valid_labels())
        assert config.labels["pulumi_managed"] == "true"

    def test_merged_labels_normalizes_additions(self):
        config = GCPBase(project_id="test-project", labels=valid_labels())
        merged = config.merged_labels({"Application": "OCW-Studio"})
        assert merged["application"] == "ocw-studio"
        assert merged["ou"] == "operations"

    def test_merged_labels_rejects_invalid_additions(self):
        """Additions bypass the constructor, so merging has to re-validate."""
        config = GCPBase(project_id="test-project", labels=valid_labels())
        with pytest.raises(ValueError, match="not a valid GCP label value"):
            config.merged_labels({"owner": "person@mit.edu"})
        with pytest.raises(ValueError, match="not a valid GCP label key"):
            config.merged_labels({"9lives": "cat"})


class TestAPIKeyRestrictions:
    """An API key with no restriction is a config error, not a default."""

    def test_unrestricted_key_rejected(self):
        with pytest.raises(ValueError, match="declares no restrictions"):
            OLGCPAPIKeyConfig(
                key_name="server-key-1",
                display_name="Server key 1",
                restrictions={},
            )

    def test_empty_restriction_values_count_as_unrestricted(self):
        with pytest.raises(ValueError, match="declares no restrictions"):
            OLGCPAPIKeyConfig(
                key_name="server-key-1",
                display_name="Server key 1",
                restrictions={"api_targets": [], "browser_key_restrictions": None},
            )

    def test_unknown_restriction_rejected(self):
        with pytest.raises(ValueError, match="Unknown API key restriction"):
            OLGCPAPIKeyConfig(
                key_name="youtube-key",
                display_name="YouTube key",
                restrictions={"referrer_restrictions": ["mit.edu"]},
            )

    def test_empty_unknown_restriction_still_rejected(self):
        """A misspelled key with no value must not slip past to the provider."""
        with pytest.raises(ValueError, match="Unknown API key restriction"):
            OLGCPAPIKeyConfig(
                key_name="youtube-key",
                display_name="YouTube key",
                restrictions={
                    "api_targets": [{"service": "youtube.googleapis.com"}],
                    "brower_key_restrictions": None,
                },
            )

    def test_api_target_restriction_accepted(self):
        config = OLGCPAPIKeyConfig(
            key_name="youtube-key",
            display_name="MIT Open Youtube API Key - Production",
            restrictions={"api_targets": [{"service": "youtube.googleapis.com"}]},
        )
        assert config.restrictions["api_targets"][0]["service"] == (
            "youtube.googleapis.com"
        )


class TestAPIKeyProjectNumber:
    """API keys are addressed by project NUMBER, and the id silently rotates them.

    gcp.projects.ApiKey reads back `project` as the project number. Declaring
    the id instead produces a permanent diff on a replacement-forcing field,
    which for an API key means a new key string and a broken consumer. Observed
    live against mitol01 on 2026-08-19: `~ project: "32631020496" => "mitol01"`
    planned a replace of all three learn-ai keys.
    """

    def test_api_keys_without_project_number_rejected(self):
        with pytest.raises(ValueError, match="declares api_keys but no project_number"):
            OLGCPProjectConfig(
                project_id="mitol01",
                labels=valid_labels(),
                api_keys=[
                    OLGCPAPIKeyConfig(
                        key_name="learn-ai-production",
                        display_name="Learn AI Production",
                        restrictions={
                            "api_targets": [
                                {"service": "generativelanguage.googleapis.com"}
                            ]
                        },
                    )
                ],
            )

    def test_no_api_keys_needs_no_project_number(self):
        config = OLGCPProjectConfig(
            project_id="mitol01",
            labels=valid_labels(),
            enabled_services=["iam.googleapis.com"],
        )
        assert config.project_number is None

    @pulumi.runtime.test
    def test_api_key_is_created_against_the_number(self):
        component = OLGCPProject(
            "test-number",
            OLGCPProjectConfig(
                project_id="mitol01",
                project_number="32631020496",
                labels=valid_labels(),
                api_keys=[
                    OLGCPAPIKeyConfig(
                        key_name="learn-ai-production",
                        display_name="Learn AI Production",
                        restrictions={
                            "api_targets": [
                                {"service": "generativelanguage.googleapis.com"}
                            ]
                        },
                    )
                ],
            ),
        )

        def check(project):
            assert project == "32631020496"

        return component.api_keys["learn-ai-production"].project.apply(check)


class TestAPIKeyServiceAccount:
    """A key can be bound to a service account the stack declares."""

    @staticmethod
    def build_config(service_account: str | None) -> OLGCPProjectConfig:
        return OLGCPProjectConfig(
            project_id="mitol01",
            project_number="32631020496",
            labels=valid_labels(),
            service_accounts=[
                OLGCPServiceAccountConfig(
                    account_id="edxapp-gemini-qa",
                    display_name="edxapp Gemini QA",
                    iam_members=[
                        OLGCPServiceAccountIAMMemberConfig(
                            role="roles/iam.serviceAccountUser",
                            member="serviceAccount:pulumi-gcp@mitol01.iam.gserviceaccount.com",
                        )
                    ],
                )
            ],
            api_keys=[
                OLGCPAPIKeyConfig(
                    key_name="edxapp-gemini-qa",
                    display_name="edxapp Gemini QA",
                    restrictions={
                        "api_targets": [
                            {"service": "generativelanguage.googleapis.com"}
                        ]
                    },
                    service_account=service_account,
                )
            ],
        )

    def test_misspelled_field_rejected(self):
        with pytest.raises(ValueError, match="service_acount"):
            OLGCPAPIKeyConfig.model_validate(
                {
                    "key_name": "k",
                    "display_name": "k",
                    "restrictions": {
                        "api_targets": [{"service": "youtube.googleapis.com"}]
                    },
                    "service_acount": "edxapp-gemini-qa",
                }
            )

    def test_key_waits_for_the_grants_on_its_account(self, monkeypatch):
        captured: dict[str, pulumi.ResourceOptions] = {}
        original = gcp.projects.ApiKey

        def capture(name, *args, **kwargs):
            captured[name] = kwargs["opts"]
            return original(name, *args, **kwargs)

        monkeypatch.setattr(gcp.projects, "ApiKey", capture)
        OLGCPProject("test-grants", self.build_config("edxapp-gemini-qa"))
        opts = captured["test-grants-api-key-edxapp-gemini-qa"]
        assert any(
            isinstance(dependency, gcp.serviceaccount.IAMMember)
            for dependency in opts.depends_on
        )

    def test_undeclared_account_rejected(self):
        with pytest.raises(ValueError, match="service_accounts does not declare"):
            self.build_config("someone-else")

    @pytest.mark.parametrize(
        ("service_account", "email"),
        [
            (
                "edxapp-gemini-qa",
                "edxapp-gemini-qa@mitol01.iam.gserviceaccount.com",
            ),
            (None, None),
        ],
    )
    @pulumi.runtime.test
    def test_key_carries_the_accounts_email(self, service_account, email):
        component = OLGCPProject("test-bound-key", self.build_config(service_account))

        def check(actual):
            assert actual == email

        return component.api_keys["edxapp-gemini-qa"].service_account_email.apply(check)


class TestOLGCPProject:
    """Resource-level behaviour, checked through Pulumi mocks."""

    @staticmethod
    def build_component() -> OLGCPProject:
        return OLGCPProject(
            "test-gcp-project",
            OLGCPProjectConfig(
                project_id="test-project",
                project_number="123456789012",
                labels=valid_labels(),
                enabled_services=["youtube.googleapis.com", "drive.googleapis.com"],
                service_accounts=[
                    OLGCPServiceAccountConfig(
                        account_id="ocw-studio-production",
                        display_name="OCW Studio Production",
                        project_roles=["roles/storage.objectViewer"],
                    )
                ],
                api_keys=[
                    OLGCPAPIKeyConfig(
                        key_name="youtube",
                        display_name="YouTube key",
                        restrictions={
                            "api_targets": [{"service": "youtube.googleapis.com"}]
                        },
                    )
                ],
            ),
        )

    @pulumi.runtime.test
    def test_services_are_never_disabled_on_destroy(self):
        component = self.build_component()

        def check(disable_on_destroy):
            # Removing a service from this stack must not turn the API off for
            # consumers the stack does not know about.
            assert disable_on_destroy is False

        return pulumi.Output.all(
            *[service.disable_on_destroy for service in component.services.values()]
        ).apply(lambda values: [check(value) for value in values])

    @pulumi.runtime.test
    def test_service_account_email_exported(self):
        component = self.build_component()

        def check(email):
            assert email == (
                "ocw-studio-production@test-project.iam.gserviceaccount.com"
            )

        return component.service_account_emails["ocw-studio-production"].apply(check)

    def test_all_declared_resources_are_created(self):
        component = self.build_component()
        assert set(component.services) == {
            "youtube.googleapis.com",
            "drive.googleapis.com",
        }
        assert set(component.service_accounts) == {"ocw-studio-production"}
        assert set(component.api_keys) == {"youtube"}

    @pulumi.runtime.test
    def test_api_key_depends_on_its_target_services(self, monkeypatch):
        """A key must not race the enablement of the service it targets."""
        # depends_on is consumed at registration and not kept on the resource,
        # so capture the options the component passes in.
        key_opts: list[pulumi.ResourceOptions] = []
        real_api_key = gcp.projects.ApiKey

        def recording_api_key(*args, opts, **kwargs):
            key_opts.append(opts)
            return real_api_key(*args, opts=opts, **kwargs)

        monkeypatch.setattr(gcp.projects, "ApiKey", recording_api_key)
        component = self.build_component()
        (opts,) = key_opts
        depends_on = opts.depends_on
        assert component.services["youtube.googleapis.com"] in depends_on
        assert component.services["drive.googleapis.com"] not in depends_on

    @pulumi.runtime.test
    def test_project_iam_member_granted_as_declared(self):
        member = "serviceAccount:search-console-data-export@system.gserviceaccount.com"
        component = OLGCPProject(
            "test-gcp-project-grants",
            OLGCPProjectConfig(
                project_id="test-project",
                labels=valid_labels(),
                project_iam_members=[
                    OLGCPProjectIAMMemberConfig(
                        role="roles/bigquery.jobUser", member=member
                    ),
                    OLGCPProjectIAMMemberConfig(
                        role="roles/bigquery.dataEditor", member=member
                    ),
                ],
            ),
        )
        roles = ["roles/bigquery.jobUser", "roles/bigquery.dataEditor"]
        assert set(component.project_iam_members) == {(member, role) for role in roles}

        def check(values):
            assert values == [
                value for role in roles for value in ("test-project", role, member)
            ]

        return pulumi.Output.all(
            *[
                output
                for role in roles
                for grant in [component.project_iam_members[member, role]]
                for output in (grant.project, grant.role, grant.member)
            ]
        ).apply(check)


class TestAdoption:
    """The invariant the whole design rests on: adopt, never recreate.

    A resource carrying an ``import_id`` predates this stack and has consumers
    the stack does not know about, so it must be imported rather than created,
    and protected so that a diff resolving to a replacement -- which for a
    service account or an API key means the credential value changes -- fails
    loudly instead of proceeding.
    """

    SA_IMPORT_ID = (
        "projects/test-project/serviceAccounts/"
        "legacy-sa@test-project.iam.gserviceaccount.com"
    )
    KEY_IMPORT_ID = "projects/123456789/locations/global/keys/legacy-key-name"

    def test_import_id_sets_both_import_and_protect(self):
        opts = adoption_opts(pulumi.ResourceOptions(), self.SA_IMPORT_ID)
        assert opts.import_ == self.SA_IMPORT_ID
        assert opts.protect is True

    def test_no_import_id_leaves_options_untouched(self):
        base = pulumi.ResourceOptions()
        opts = adoption_opts(base, None)
        assert opts is base
        assert opts.import_ is None
        assert opts.protect is None

    @staticmethod
    def build_component(*, adopt: bool) -> OLGCPProject:
        return OLGCPProject(
            f"test-adopt-{adopt}",
            OLGCPProjectConfig(
                project_id="test-project",
                project_number="123456789012",
                labels=valid_labels(),
                service_accounts=[
                    OLGCPServiceAccountConfig(
                        account_id="legacy-sa",
                        display_name="Legacy SA",
                        import_id=TestAdoption.SA_IMPORT_ID if adopt else None,
                    )
                ],
                api_keys=[
                    OLGCPAPIKeyConfig(
                        key_name="legacy-key",
                        display_name="Legacy key",
                        restrictions={
                            "api_targets": [{"service": "youtube.googleapis.com"}]
                        },
                        import_id=TestAdoption.KEY_IMPORT_ID if adopt else None,
                    )
                ],
            ),
        )

    @pulumi.runtime.test
    def test_adopted_resources_are_protected(self):
        component = self.build_component(adopt=True)
        # _protect is where Pulumi stores ResourceOptions.protect on the
        # resource; import_ is consumed by the engine and not retained, which
        # is why it is asserted against adoption_opts above.
        assert component.service_accounts["legacy-sa"]._protect is True
        assert component.api_keys["legacy-key"]._protect is True

    @pulumi.runtime.test
    def test_newly_created_resources_are_not_protected(self):
        component = self.build_component(adopt=False)
        assert component.service_accounts["legacy-sa"]._protect is not True
        assert component.api_keys["legacy-key"]._protect is not True

    @pulumi.runtime.test
    def test_created_api_key_can_be_protected(self):
        component = OLGCPProject(
            "test-protect-created-key",
            OLGCPProjectConfig(
                project_id="test-project",
                project_number="123456789012",
                labels=valid_labels(),
                # Enabled so the key takes the depends_on merge, as in the stack.
                enabled_services=["youtube.googleapis.com"],
                api_keys=[
                    OLGCPAPIKeyConfig(
                        key_name="created-key",
                        display_name="Created key",
                        restrictions={
                            "api_targets": [{"service": "youtube.googleapis.com"}]
                        },
                        protect=True,
                    )
                ],
            ),
        )
        assert component.api_keys["created-key"]._protect is True


class TestRecaptchaKeys:
    """Web keys for classic reCAPTCHA integrations."""

    @staticmethod
    def key_config(**overrides) -> OLGCPRecaptchaKeyConfig:
        settings: dict[str, Any] = {
            "key_name": "learn-rc",
            "display_name": "Learn RC and CI",
            "integration_type": "CHECKBOX",
            "allowed_domains": ["rc.learn.mit.edu", "ci.learn.mit.edu"],
            **overrides,
        }
        return OLGCPRecaptchaKeyConfig(**settings)

    def test_key_without_domains_rejected(self):
        # A site key is public; without a domain list it works on any site.
        with pytest.raises(ValueError, match="at least one allowed domain"):
            self.key_config(allowed_domains=[])

    @pytest.mark.parametrize(
        "domain",
        ["https://rc.learn.mit.edu", "rc.learn.mit.edu/", "*.mit.edu", "RC.mit.edu"],
    )
    def test_non_bare_domain_rejected(self, domain):
        with pytest.raises(ValueError, match="Invalid reCAPTCHA domain"):
            self.key_config(allowed_domains=[domain])

    def test_unknown_integration_type_rejected(self):
        with pytest.raises(ValueError, match="integration_type"):
            self.key_config(integration_type="POLICY_BASED_CHALLENGE")

    @staticmethod
    def build_component(**overrides) -> OLGCPProject:
        return OLGCPProject(
            "test-recaptcha",
            OLGCPProjectConfig(
                project_id="mitol01",
                labels=valid_labels(),
                enabled_services=["recaptchaenterprise.googleapis.com"],
                recaptcha_keys=[TestRecaptchaKeys.key_config(**overrides)],
            ),
        )

    @pulumi.runtime.test
    def test_key_is_a_web_key_in_the_project(self):
        component = self.build_component()
        key = component.recaptcha_keys["learn-rc"]

        def check(args):
            project, web_settings = args
            assert project == "mitol01"
            assert web_settings["integration_type"] == "CHECKBOX"
            assert web_settings["allowed_domains"] == [
                "rc.learn.mit.edu",
                "ci.learn.mit.edu",
            ]

        return pulumi.Output.all(key.project, key.web_settings).apply(check)

    @pulumi.runtime.test
    def test_key_depends_on_the_recaptcha_service(self, monkeypatch):
        key_opts: list[pulumi.ResourceOptions] = []
        real_key: Any = gcp.recaptcha.EnterpriseKey

        def recording_key(*args, opts, **kwargs):
            key_opts.append(opts)
            return real_key(*args, opts=opts, **kwargs)

        monkeypatch.setattr(gcp.recaptcha, "EnterpriseKey", recording_key)
        component = self.build_component()
        (opts,) = key_opts
        assert isinstance(opts.depends_on, list)
        assert component.services["recaptchaenterprise.googleapis.com"] in (
            opts.depends_on
        )

    @pulumi.runtime.test
    def test_key_depends_on_the_recaptcha_admin_grant(self, monkeypatch):
        # Creating the key in parallel with the grant can fail with a 403.
        key_opts: list[pulumi.ResourceOptions] = []
        real_key: Any = gcp.recaptcha.EnterpriseKey

        def recording_key(*args, opts, **kwargs):
            key_opts.append(opts)
            return real_key(*args, opts=opts, **kwargs)

        monkeypatch.setattr(gcp.recaptcha, "EnterpriseKey", recording_key)
        component = OLGCPProject(
            "test-recaptcha-grant",
            OLGCPProjectConfig(
                project_id="mitol01",
                labels=valid_labels(),
                enabled_services=["recaptchaenterprise.googleapis.com"],
                service_accounts=[
                    OLGCPServiceAccountConfig(
                        account_id="pulumi-gcp",
                        display_name="Pulumi GCP provider",
                        project_roles=[
                            "roles/recaptchaenterprise.admin",
                            "roles/aiplatform.user",
                        ],
                    )
                ],
                recaptcha_keys=[TestRecaptchaKeys.key_config()],
            ),
        )
        (opts,) = key_opts
        assert isinstance(opts.depends_on, list)
        grants = component.project_role_grants
        assert grants["pulumi-gcp", "roles/recaptchaenterprise.admin"] in (
            opts.depends_on
        )
        assert grants["pulumi-gcp", "roles/aiplatform.user"] not in opts.depends_on

    @pulumi.runtime.test
    def test_created_key_unprotected_until_asked(self):
        assert self.build_component().recaptcha_keys["learn-rc"]._protect is not True
        protected = self.build_component(protect=True)
        assert protected.recaptcha_keys["learn-rc"]._protect is True


DAGSTER_SUBJECT = "system:serviceaccount:dagster:dagster-user-code"


class TestWorkloadIdentityPools:
    """Federation from EKS clusters into one pool."""

    @staticmethod
    def build_component() -> OLGCPProject:
        return OLGCPProject(
            "test-wif",
            OLGCPProjectConfig(
                project_id="test-project",
                labels=valid_labels(),
                workload_identity_pools=[
                    OLGCPWorkloadIdentityPoolConfig(
                        pool_id="eks-workloads",
                        display_name="EKS workloads",
                        oidc_providers=[
                            OLGCPOIDCProviderConfig(
                                provider_id=provider_id,
                                display_name=provider_id,
                                issuer_uri=pulumi.Output.from_input(
                                    f"https://oidc.example.com/id/{provider_id}"
                                ),
                                allowed_subjects=[DAGSTER_SUBJECT],
                                disabled=provider_id == "data-production",
                            )
                            for provider_id in ("data-production", "data-ci")
                        ],
                    )
                ],
            ),
        )

    def test_providers_keyed_by_pool_and_provider(self):
        component = self.build_component()
        assert set(component.workload_identity_providers) == {
            "eks-workloads/data-production",
            "eks-workloads/data-ci",
        }

    @pulumi.runtime.test
    def test_subjects_are_prefixed_per_provider(self):
        component = self.build_component()
        providers = component.workload_identity_providers

        def check(mappings):
            # Two clusters issue identical `sub` claims for the same namespace
            # and service account; without the prefix they would map to one
            # principal and a production grant would admit CI.
            production, ci = mappings
            assert production["google.subject"] == (
                '"data-production::" + assertion.sub'
            )
            assert ci["google.subject"] == '"data-ci::" + assertion.sub'

        return pulumi.Output.all(
            providers["eks-workloads/data-production"].attribute_mapping,
            providers["eks-workloads/data-ci"].attribute_mapping,
        ).apply(check)

    @pytest.mark.parametrize("bad_id", ["abc", "x" * 33, "ABCD", "data_ci", "gcp-test"])
    def test_invalid_ids_rejected(self, bad_id):
        # 4-32 lowercase letters, digits or hyphens; "gcp-" is reserved.
        with pytest.raises(ValueError, match="pool_id"):
            OLGCPWorkloadIdentityPoolConfig(pool_id=bad_id, display_name="x")
        with pytest.raises(ValueError, match="provider_id"):
            OLGCPOIDCProviderConfig(
                provider_id=bad_id,
                display_name="x",
                issuer_uri="https://x",
                allowed_subjects=[DAGSTER_SUBJECT],
            )

    def test_provider_requires_subjects(self):
        # An unconditioned provider exchanges every service account's token.
        provider = {"provider_id": "data-ci", "display_name": "x", "issuer_uri": "x"}
        with pytest.raises(ValueError, match="allowed_subjects"):
            OLGCPOIDCProviderConfig.model_validate(provider)
        with pytest.raises(ValueError, match="allowed_subjects"):
            OLGCPOIDCProviderConfig.model_validate(provider | {"allowed_subjects": []})

    @pytest.mark.parametrize(
        ("member", "level", "error"),
        [
            ("1/eks-workloads/data-ci", "account", None),
            ("1/eks-workloads/data-ci", "project", None),
            ("1/eks-workloads/data-cl", "account", "does not declare"),
            ("1/eks-workload/data-ci", "account", "does not declare"),
            ("1/eks-workload/data-ci", "project", "does not declare"),
            # Another project's pool is not this config's to check.
            ("2/eks-workload/data-ci", "account", None),
        ],
    )
    @pytest.mark.parametrize(
        "subject", [DAGSTER_SUBJECT, "system:serviceaccount:dagster:other"]
    )
    def test_binding_must_name_an_allowed_subject(self, member, level, error, subject):
        # A binding the provider's condition refuses would fail only at exchange.
        project_number, pool_id, provider_id = member.split("/")
        principal = (
            f"principal://iam.googleapis.com/projects/{project_number}/locations/"
            f"global/workloadIdentityPools/{pool_id}/subject/{provider_id}::{subject}"
        )
        if error is None and subject != DAGSTER_SUBJECT and project_number == "1":
            error = "allowed_subjects"
        role = "roles/iam.workloadIdentityUser"

        def build():
            OLGCPProjectConfig(
                project_id="test-project",
                project_number="1",
                labels=valid_labels(),
                service_accounts=[
                    OLGCPServiceAccountConfig(
                        account_id="dagster-ml-ci",
                        display_name="x",
                        iam_members=[
                            OLGCPServiceAccountIAMMemberConfig(
                                role=role, member=principal
                            )
                        ]
                        if level == "account"
                        else [],
                    )
                ],
                project_iam_members=[
                    OLGCPProjectIAMMemberConfig(role=role, member=principal)
                ]
                if level == "project"
                else [],
                workload_identity_pools=[
                    OLGCPWorkloadIdentityPoolConfig(
                        pool_id="eks-workloads",
                        display_name="x",
                        oidc_providers=[
                            OLGCPOIDCProviderConfig(
                                provider_id="data-ci",
                                display_name="x",
                                issuer_uri="https://x",
                                allowed_subjects=[DAGSTER_SUBJECT],
                            )
                        ],
                    )
                ],
            )

        if error is None:
            build()
        else:
            with pytest.raises(ValueError, match=error):
                build()

    @pulumi.runtime.test
    def test_condition_admits_only_allowed_subjects(self):
        component = self.build_component()
        provider = component.workload_identity_providers["eks-workloads/data-ci"]

        def check(condition):
            assert condition == f'assertion.sub in ["{DAGSTER_SUBJECT}"]'

        return provider.attribute_condition.apply(check)

    @pulumi.runtime.test
    def test_disabled_flag_reaches_provider(self):
        providers = self.build_component().workload_identity_providers

        def check(flags):
            assert flags == [True, False]

        return pulumi.Output.all(
            providers["eks-workloads/data-production"].disabled,
            providers["eks-workloads/data-ci"].disabled,
        ).apply(check)


class TestAuditLogs:
    """Data Access logs are off by default and kept 30 days when on."""

    @pulumi.runtime.test
    def test_each_service_logs_every_type_to_the_retained_bucket(self, monkeypatch):
        created: dict[str, dict[str, Any]] = {}
        for resource in (
            gcp.projects.IAMAuditConfig,
            gcp.logging.ProjectBucketConfig,
            gcp.logging.ProjectSink,
        ):
            original = resource.__init__

            def record(self, resource_name, *args, _original=original, **kwargs):
                created[resource_name] = {**kwargs, "resource": self}
                _original(self, resource_name, *args, **kwargs)

            monkeypatch.setattr(resource, "__init__", record)

        OLGCPProject(
            "test",
            OLGCPProjectConfig(
                project_id="test-project",
                labels=valid_labels(),
                audit_logs=OLGCPAuditLogConfig(
                    data_access_services=["sts.googleapis.com"], retention_days=365
                ),
            ),
        )

        audit_config = created["test-audit-config-sts-googleapis-com"]
        assert audit_config["service"] == "sts.googleapis.com"
        assert {
            log_config.log_type for log_config in audit_config["audit_log_configs"]
        } == {"ADMIN_READ", "DATA_READ", "DATA_WRITE"}
        sink = created["test-audit-log-sink"]
        assert sink["filter"] == 'logName:"cloudaudit.googleapis.com"'
        assert sink["resource"] in audit_config["opts"].depends_on
        bucket = created["test-audit-log-bucket"]
        assert bucket["retention_days"] == 365
        assert bucket["opts"].protect is True

        def check(destination):
            # The mocks make up the part after the slash. The real id is
            # projects/<project>/locations/global/buckets/audit-logs.
            assert destination == "logging.googleapis.com/test-audit-log-bucket_id"

        return sink["destination"].apply(check)

    def test_retention_must_exceed_the_default_buckets(self):
        with pytest.raises(ValueError, match="greater than 30"):
            OLGCPAuditLogConfig(
                data_access_services=["sts.googleapis.com"], retention_days=30
            )


class TestMisuseAlerts:
    """Someone using a workload's service account from elsewhere pages on-call."""

    @staticmethod
    def alert_config() -> OLGCPMisuseAlertConfig:
        return OLGCPMisuseAlertConfig(
            trusted_source_ranges=["192.0.2.1/32", "2001:db8::/56"],
            exempt_service_accounts=["automation"],
            webhook_url="https://alerts.example.com",
            webhook_username="rootly",
            webhook_password="unused",  # pragma: allowlist secret
        )

    def test_outside_use_filter(self):
        principal = "protoPayload.authenticationInfo.principalEmail"
        target = "resource.labels.email_id"
        caller = "protoPayload.requestMetadata.callerIp"
        assert outside_use_filter(
            "proj", ["automation"], ["2001:db8::/56", "192.0.2.1/32"]
        ) == (
            '(log_id("cloudaudit.googleapis.com/data_access")'
            ' OR log_id("cloudaudit.googleapis.com/activity"))'
            f' AND (({principal}=~"@proj\\.iam\\.gserviceaccount\\.com$"'
            f' AND {principal}!="automation@proj.iam.gserviceaccount.com")'
            ' OR (protoPayload.serviceName="iamcredentials.googleapis.com"'
            f' AND {target}=~"@proj\\.iam\\.gserviceaccount\\.com$"'
            f' AND {target}!="automation@proj.iam.gserviceaccount.com"))'
            f' AND ({caller}=~"^[0-9]+\\." OR {caller}:":")'
            f' AND NOT (ip_in_net({caller}, "192.0.2.1/32")'
            f' OR ip_in_net({caller}, "2001:db8::/56"))'
        )

    def test_outside_use_filter_needs_a_trusted_range(self):
        with pytest.raises(ValueError, match="trusted source range"):
            outside_use_filter("proj", [], [])

    def test_exemption_does_not_cover_key_creation(self):
        key_clause, workload_clause = iam_change_filter("proj", ["automation"]).split(
            " OR (", 1
        )
        assert "CreateServiceAccountKey" in key_clause
        assert "UploadServiceAccountKey" in key_clause
        assert "automation" not in key_clause
        assert '!="automation@proj.iam.gserviceaccount.com"' in workload_clause

    def test_alerts_need_audit_logs(self):
        with pytest.raises(ValueError, match="audit_logs must be set"):
            OLGCPProjectConfig(
                project_id="test-project",
                labels=valid_labels(),
                misuse_alerts=self.alert_config(),
            )

    @pulumi.runtime.test
    def test_policies_notify_the_channel(self, monkeypatch):
        policies: dict[str, dict[str, Any]] = {}
        original = gcp.monitoring.AlertPolicy.__init__

        def record(self, resource_name, *args, **kwargs):
            policies[resource_name] = kwargs
            original(self, resource_name, *args, **kwargs)

        monkeypatch.setattr(gcp.monitoring.AlertPolicy, "__init__", record)
        OLGCPProject(
            "test",
            OLGCPProjectConfig(
                project_id="test-project",
                labels=valid_labels(),
                audit_logs=OLGCPAuditLogConfig(
                    data_access_services=["iam.googleapis.com"], retention_days=365
                ),
                misuse_alerts=self.alert_config(),
            ),
        )
        assert set(policies) == {
            "test-misuse-alert-outside-use",
            "test-misuse-alert-iam-change",
        }

        def check(channels):
            assert channels == ["test-misuse-alert-channel_id"] * len(policies)

        return pulumi.Output.all(
            *(policy["notification_channels"][0] for policy in policies.values())
        ).apply(check)
