"""Provision Azure OpenAI capacity and the workload identities that reach it.

Each environment gets one resource group holding one Cognitive Services account per
app consumer, so that usage, cost, and throttling are attributable per app. That
attribution has to come from the resource: Azure Monitor's Cognitive Services metrics
carry no stable caller dimension.

Authentication is workload identity federation. Each consumer gets a user-assigned
managed identity that trusts the OIDC issuer of the EKS cluster it runs on for exactly
one Kubernetes ServiceAccount subject, and holds `Cognitive Services OpenAI User` on
exactly one account. There is no credential to store, rotate, or revoke anywhere in
this project's output.

A consumer with Microsoft-format models (the decision model) also gets a second,
AIServices-kind account for them, and its same identity holds `Cognitive Services User`
on that account only.

Managed identities rather than app registrations is the load-bearing choice. An app
registration is an Entra directory object, and creating one needs a Microsoft Graph
app role that only a Privileged Role Administrator can consent to -- the blocker that
killed the Vault Azure secrets engine design (section 9 of
docs/plans/azure-openai-credentials-spec.md). A user-assigned managed identity is an
ARM resource, so everything here is a subscription-scope operation covered by the
Owner grant we already hold. This project performs zero Entra directory writes.
"""

import re
from pathlib import Path

import pulumi_azure_native as azure_native
from pulumi import Config, Output, ResourceOptions, export
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from bridge.secrets.sops import read_yaml_secrets
from ol_infrastructure.lib import pulumi_projects as projects
from ol_infrastructure.lib.pulumi_helper import make_stack_reference, parse_stack

stack_info = parse_stack()
azure_config = Config("azure_openai")

azure_secrets = read_yaml_secrets(
    Path(f"pulumi/azure.{stack_info.env_suffix}.yaml"),
)

# Built-in Azure role, identical in every tenant. Data-plane inference only: it grants
# no control over the account, its keys, or its deployments.
COGNITIVE_SERVICES_OPENAI_USER_ROLE_ID = "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd"
# Built-in, granted on the decision accounts only. OpenAI User's data actions are all
# under Microsoft.CognitiveServices/accounts/OpenAI/*; this role's data action is
# Microsoft.CognitiveServices/*, which includes the Microsoft-format models' inference
# path.
COGNITIVE_SERVICES_USER_ROLE_ID = "a97b65f3-24c7-4388-baec-2e87135dc908"

# Azure rejects a federated credential with any other audience count:
# "Federated identity credentials must have exactly one audience".
AZURE_TOKEN_EXCHANGE_AUDIENCE = "api://AzureADTokenExchange"  # noqa: S105

# consumer -> (EKS cluster, Kubernetes namespace, ServiceAccount the pods run under).
# Every field of a federated credential is an exact string match with no wildcards, and
# a wrong value creates successfully and fails only later at token exchange, so these
# are asserted here rather than discovered at runtime. Kept in sync with:
#   mitlearn    applications/mit_learn/__main__.py (mitlearn_service_account)
#   learn-ai    applications/learn_ai/__main__.py (learn_ai_service_account)
#   mitxonline  applications/edxapp/k8s_resources.py (edxapp_service_account_name)
#   dagster-ml  applications/dagster/__main__.py (dagster_user_code_service_account)
#
# dagster-user-code is shared by every Dagster code location, because the
# user-deployments chart names one ServiceAccount for the whole release. So the subject
# alone does not confine this identity to ml: only ml's deployment mounts the projected
# token, and that is a convention, not a boundary: any code location's deployment
# config can mount the same projected volume. Run tags can't, because
# TagRestrictedK8sRunLauncher refuses tags that add volumes, so it takes a change to
# a code location's config.
# The reach is OpenAI User on this one account, the same kind of exposure the shared
# IRSA role already has for Bedrock.
CONSUMER_SUBJECTS = {
    "mitlearn": ("applications", "mitlearn", "mitlearn-app"),
    "learn-ai": ("applications", "learn-ai", "learn-ai-admin"),
    "mitxonline": ("applications", "mitxonline-openedx", "mitxonline-edxapp-vault"),
    "dagster-ml": ("data", "dagster", "dagster-user-code"),
}

# One StackReference per cluster any consumer runs on. The issuer is indexed exactly as
# components/aws/eks.py does when it builds IRSA trust policies against the same export.
oidc_issuers = {
    cluster: make_stack_reference(projects.EKS, f"{cluster}.{stack_info.name}")
    .require_output("cluster_identities")
    .apply(lambda identities: identities[0]["oidcs"][0]["issuer"])
    for cluster in {cluster for cluster, _, _ in CONSUMER_SUBJECTS.values()}
}

location = azure_config.get("location") or "eastus"

# Consumers whose federated credential is withheld, so no token from their cluster can
# become their identity. The identity, account and role assignment stay, so restoring
# federation is removing the consumer from this list. Conditional Access for workload
# identities cannot do this job: it does not cover managed identities.
suspended_federations = set(azure_config.get_object("suspended_federations") or [])
if unknown_suspended := suspended_federations - set(CONSUMER_SUBJECTS):
    msg = (
        f"azure_openai:suspended_federations has unknown consumers "
        f"{sorted(unknown_suspended)}; expected a subset of {sorted(CONSUMER_SUBJECTS)}"
    )
    raise ValueError(msg)

# Object id of the Entra group whose members call the accounts from a laptop after
# az login. CI only: a developer's token reaching QA or Production data would make
# every member's laptop a path into those environments.
developer_group_object_id = azure_config.get("developer_group_object_id")
if developer_group_object_id and stack_info.env_suffix != "ci":
    msg = (
        "azure_openai:developer_group_object_id is for the CI stack only; "
        f"remove it from {stack_info.full_name}."
    )
    raise ValueError(msg)

# Capacity is in thousands of tokens per minute. For the GlobalStandard deployments
# below, quota is pooled per model *and version* across every region in the
# subscription -- not one pool shared by all models, and not per region. So each
# consumer's deployment of a given model in this environment competes with every other
# consumer's deployment of it in all three environments, and with nothing else.
# Ref: https://learn.microsoft.com/en-us/azure/ai-foundry/openai/quotas-limits
#
# Production has no default. The subscription's approved per-model quota is not known
# yet (see the spec's open questions), and a default that silently asks for capacity
# nobody has confirmed turns a bootstrap into a partial deploy: the account and
# identity create, then Deployment creation fails on quota. Non-production gets only
# enough to exercise the code path.
configured_capacity = azure_config.get_int("model_capacity")
if stack_info.env_suffix == "production" and configured_capacity is None:
    msg = (
        "azure_openai:model_capacity must be set explicitly for Production. "
        "Check the subscription's approved TPM quota for each model in "
        f"{location} first -- `az cognitiveservices usage list -l {location}` -- "
        "and remember the value is per model, per deployment across every "
        "environment."
    )
    raise ValueError(msg)
default_capacity = configured_capacity or 5


class ModelConfig(BaseModel):
    """Which models deploy where, from the stack's azure_openai config.

    Strict, so a mistyped value (a quoted capacity, a bare string where a list
    belongs) fails at preview instead of at the Azure API or as a surprise diff. A key
    that is set, even to an empty value, replaces its default.
    """

    model_config = ConfigDict(strict=True)

    # gpt-4o is learn-ai's current default and gpt-5.2 is what edxapp's translations
    # config already asks OpenAI for. learn-ai's other default, gpt-4o-mini, cannot be
    # deployed: its only version (2024-07-18) is Deprecating, and Azure refuses new
    # deployments of it with ServiceModelDeprecating. gpt-5-mini is its stand-in, so an
    # app moving that workload to Azure changes its model name deliberately rather than
    # silently. The gpt-5.4 family is offered to every consumer so apps can move to it
    # without an infra change. gpt-6-luna and gpt-6-sol are learn-ai's QA defaults
    # (mitodl/ol-infrastructure#7280). An app can call only the deployments on its own
    # account, so this list bounds what it can reach through Azure. README.md "Changing
    # the deployed models" covers adding or removing one.
    models: list[str] = Field(
        default_factory=lambda: [
            "gpt-4o",
            "gpt-5-mini",
            "gpt-5.2",
            "gpt-5.4",
            "gpt-5.4-mini",
            "gpt-5.4-nano",
            "gpt-5.4-pro",
            "gpt-6-luna",
            "gpt-6-sol",
        ]
    )

    # Models deployed on one consumer's account only, after the shared chat models.
    # mit-learn's dense vectors come from text-embedding-3-large (-small on CI), and a
    # vector is only comparable with vectors from the same model, so the Azure
    # deployment must be that exact model for mit-learn to switch provider without
    # reindexing Qdrant. The QA and Production stacks also give dagster-ml
    # text-embedding-3-large, for the ml code location's Learn embeddings, which have
    # to match Learn's vectors for the same reason. Setting this key in a stack
    # replaces the default, so those stacks repeat mitlearn's list.
    consumer_extra_models: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "mitlearn": ["text-embedding-3-large", "text-embedding-3-small"],
        }
    )

    # Microsoft-format models, deployed on a second, AIServices-kind account for each
    # consumer listed. Azure offers Microsoft-Decision-1.1 only on AIServices and MaaS
    # accounts, and the accounts above are kind OpenAI. Each of these models must have
    # a model_versions entry in every stack: Microsoft's own deployment example passes
    # a version, and whether Azure accepts a Microsoft-format deployment with none (and
    # auto-upgrades it) is unverified.
    consumer_decision_models: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "learn-ai": ["Microsoft-Decision-1.1"],
            "mitlearn": ["Microsoft-Decision-1.1"],
        }
    )

    # Per-model capacity overrides. Each model draws on its own quota pool, so a model
    # whose pool is smaller or larger than the chat models' can be sized on its own.
    model_capacities: dict[str, PositiveInt] = Field(default_factory=dict)

    # {consumer: {model: capacity}}, applied over model_capacities for one consumer's
    # deployment of a model. For a consumer whose load on a model differs from the
    # others' in the same environment, without resizing every account's deployment of
    # it.
    consumer_model_capacities: dict[str, dict[str, PositiveInt]] = Field(
        default_factory=dict
    )

    # Version strings are deliberately not hardcoded here -- which versions exist is a
    # property of the subscription and region, not of this code, and a wrong string
    # fails at Deployment create time rather than at preview. Left unset, Azure deploys
    # its current default version for the model and upgrades it automatically over
    # time.
    #
    # Pin them once confirmed against the target subscription with
    # `az cognitiveservices account list-models -n <account> -g <rg>`: set
    # `azure_openai:model_versions` to a {model: version} map in the stack config,
    # which also switches that model to NoAutoUpgrade so a new default version cannot
    # change model behaviour under a running application with no deploy and no diff.
    model_versions: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_names_are_deployed(self) -> "ModelConfig":
        """Reject names nothing looks up, which would otherwise be silently ignored.

        The deployment loop only reads consumers from CONSUMER_SUBJECTS and models it
        deploys, so a misspelled key (e.g. `mit-learn`) previews clean and changes
        nothing.
        """
        for field_name in (
            "consumer_extra_models",
            "consumer_decision_models",
            "consumer_model_capacities",
        ):
            unknown_consumers = set(getattr(self, field_name)) - set(CONSUMER_SUBJECTS)
            if unknown_consumers:
                msg = (
                    f"{field_name} has unknown consumers "
                    f"{sorted(unknown_consumers)}; expected a subset of "
                    f"{sorted(CONSUMER_SUBJECTS)}"
                )
                raise ValueError(msg)
        decision_models = set().union(*self.consumer_decision_models.values())
        unpinned = decision_models - set(self.model_versions)
        if unpinned:
            msg = (
                f"consumer_decision_models deploys {sorted(unpinned)} with no version; "
                "set azure_openai:model_versions for each in this stack"
            )
            raise ValueError(msg)
        deployed = set(self.models).union(
            *self.consumer_extra_models.values(), decision_models
        )
        for field_name in ("model_capacities", "model_versions"):
            undeployed = set(getattr(self, field_name)) - deployed
            if undeployed:
                msg = (
                    f"{field_name} names models that are not deployed "
                    f"{sorted(undeployed)}; deployed models are {sorted(deployed)}"
                )
                raise ValueError(msg)
        for consumer, capacities in self.consumer_model_capacities.items():
            consumer_models = {
                *self.models,
                *self.consumer_extra_models.get(consumer, []),
                *self.consumer_decision_models.get(consumer, []),
            }
            undeployed = set(capacities) - consumer_models
            if undeployed:
                msg = (
                    f"consumer_model_capacities names models that are not deployed "
                    f"on {consumer}'s accounts {sorted(undeployed)}; its models are "
                    f"{sorted(consumer_models)}"
                )
                raise ValueError(msg)
        return self


deployment_config = ModelConfig.model_validate(
    {
        key: value
        for key in ModelConfig.model_fields
        if (value := azure_config.get_object(key)) is not None
    }
)
model_names = deployment_config.models
consumer_extra_models = deployment_config.consumer_extra_models
consumer_decision_models = deployment_config.consumer_decision_models
model_capacities = deployment_config.model_capacities
consumer_model_capacities = deployment_config.consumer_model_capacities
model_versions = deployment_config.model_versions

azure_provider = azure_native.Provider(
    "azure-openai-provider",
    subscription_id=azure_secrets["subscription_id"],
    tenant_id=azure_secrets["tenant_id"],
    client_id=azure_secrets["client_id"],
    client_secret=azure_secrets["client_secret"],
    location=location,
)

azure_opts = ResourceOptions(provider=azure_provider)

resource_tags = {
    "OU": "operations",
    "Environment": stack_info.name,
    "pulumi_managed": "true",
    "pulumi_stack": stack_info.full_name,
}

resource_group = azure_native.resources.ResourceGroup(
    f"ol-openai-{stack_info.env_suffix}",
    resource_group_name=f"ol-openai-{stack_info.env_suffix}",
    location=location,
    tags=resource_tags,
    opts=azure_opts,
)


def role_definition_id(role_id: str) -> Output[str]:
    """Subscription-scoped id of a built-in Azure role."""
    return Output.concat(
        "/subscriptions/",
        azure_secrets["subscription_id"],
        "/providers/Microsoft.Authorization/roleDefinitions/",
        role_id,
    )


def create_account(
    account_name: str, kind: str, consumer: str
) -> azure_native.cognitiveservices.Account:
    """Keyless Cognitive Services account reachable only with an Entra token."""
    return azure_native.cognitiveservices.Account(
        account_name,
        account_name=account_name,
        resource_group_name=resource_group.name,
        location=location,
        kind=kind,
        sku=azure_native.cognitiveservices.SkuArgs(name="S0"),
        properties=azure_native.cognitiveservices.AccountPropertiesArgs(
            # Required for Entra ID token auth. Without a custom subdomain the
            # account only accepts API-key auth, which is exactly what this project
            # exists to stop using.
            custom_sub_domain_name=account_name,
            public_network_access="Enabled",
            # Keyless. Nothing in this design consumes an Azure account key: pods use
            # WorkloadIdentityCredential, laptops use AzureCliCredential after
            # az login, and the OPENAI_API_KEY fallback this migration preserves
            # targets openai.com rather than Azure. Leaving local auth on would
            # create two live credentials per account that bypass RBAC entirely and
            # that nothing needs.
            disable_local_auth=True,
        ),
        tags=resource_tags | {"consumer": consumer},
        opts=azure_opts,
    )


RESERVED_DEPLOYMENT_WORD = re.compile(r"-?microsoft-?", re.IGNORECASE)


def deployment_name(model_name: str) -> str:
    """Return the deployment name for a model: its name, less a reserved word.

    Azure refuses a deployment name containing "Microsoft" (400 ContainsReservedWord,
    seen creating Microsoft-Decision-1.1 in QA on 2026-11-30), so the word and a
    dash beside it are dropped wherever they appear: Microsoft-Decision-1.1 deploys
    as Decision-1.1. An app sends the deployment name as the model.

    :param model_name: Azure's name for the model.
    :returns: The deployment name.
    :rtype: str
    """
    return RESERVED_DEPLOYMENT_WORD.sub("", model_name)


def deploy_models(
    account: azure_native.cognitiveservices.Account,
    account_name: str,
    consumer: str,
    models: list[str],
    model_format: str,
) -> list[str]:
    """Deploy each model on the account, one deployment operation at a time.

    Azure allows one deployment operation per account at a time and answers a second
    with 409 RequestConflict ("Another operation is being performed on the parent
    resource"), so each deployment waits for the one before it.

    That covers creates and updates. It cannot cover deleting two models that are not
    adjacent in the chain (for the OpenAI accounts, model_names then the consumer's
    extra models) in one apply: Pulumi runs deletes of removed resources after
    everything else, batched by direct dependency only (ScheduleDeletes in
    pkg/resource/deploy/step_generator.go), so both land in the same parallel batch
    and one can 409. Remove one model per apply.

    :param account: The account the deployments belong to.
    :param account_name: Prefix of each deployment's Pulumi resource name.
    :param consumer: Key into consumer_model_capacities.
    :param models: Models to deploy, each under a deployment named after it (see
        deployment_name).
    :param model_format: Azure's model format, e.g. ``OpenAI`` or ``Microsoft``.
    :returns: The deployment names, in the order they were created.
    :rtype: list[str]
    """
    previous_deployment: azure_native.cognitiveservices.Deployment | None = None
    for model_name in models:
        pinned_version = model_versions.get(model_name)
        previous_deployment = azure_native.cognitiveservices.Deployment(
            f"{account_name}-{model_name}",
            deployment_name=deployment_name(model_name),
            account_name=account.name,
            resource_group_name=resource_group.name,
            sku=azure_native.cognitiveservices.SkuArgs(
                name="GlobalStandard",
                capacity=consumer_model_capacities.get(consumer, {}).get(
                    model_name, model_capacities.get(model_name, default_capacity)
                ),
            ),
            properties=azure_native.cognitiveservices.DeploymentPropertiesArgs(
                model=azure_native.cognitiveservices.DeploymentModelArgs(
                    format=model_format,
                    name=model_name,
                    version=pinned_version,
                ),
                version_upgrade_option=(
                    "NoAutoUpgrade"
                    if pinned_version
                    else "OnceNewDefaultVersionAvailable"
                ),
            ),
            opts=azure_opts.merge(
                ResourceOptions(
                    depends_on=[previous_deployment] if previous_deployment else []
                )
            ),
        )
    return [deployment_name(model_name) for model_name in models]


def assign_role(
    resource_name: str,
    scope: Output[str],
    principal_id: Output[str] | str,
    principal_type: str,
    role_id: str,
) -> None:
    """Grant a built-in role to one principal on one account."""
    azure_native.authorization.RoleAssignment(
        resource_name,
        scope=scope,
        principal_id=principal_id,
        principal_type=principal_type,
        role_definition_id=role_definition_id(role_id),
        opts=azure_opts,
    )


cognitive_accounts: dict[str, azure_native.cognitiveservices.Account] = {}
deployment_names: dict[str, list[str]] = {}
decision_accounts: dict[str, azure_native.cognitiveservices.Account] = {}
decision_deployment_names: dict[str, list[str]] = {}
workload_identities: dict[str, azure_native.managedidentity.UserAssignedIdentity] = {}

for consumer, (cluster, namespace, service_account) in CONSUMER_SUBJECTS.items():
    account_name = f"ol-openai-{consumer}-{stack_info.env_suffix}"
    account = create_account(account_name, "OpenAI", consumer)
    cognitive_accounts[consumer] = account
    deployment_names[consumer] = deploy_models(
        account,
        account_name,
        consumer,
        [*model_names, *consumer_extra_models.get(consumer, [])],
        "OpenAI",
    )

    identity = azure_native.managedidentity.UserAssignedIdentity(
        account_name,
        resource_name_=account_name,
        resource_group_name=resource_group.name,
        location=location,
        tags=resource_tags | {"consumer": consumer},
        opts=azure_opts,
    )
    workload_identities[consumer] = identity

    # One credential per identity. Azure returns 409 on concurrent writes under the
    # same identity, which cannot bite at one apiece; a second would need depends_on.
    # Issuer, subject and audience must all match exactly, so only that ServiceAccount's
    # tokens are accepted. A stolen one still works from anywhere until it expires.
    if consumer not in suspended_federations:
        azure_native.managedidentity.FederatedIdentityCredential(
            f"{account_name}-federated-credential",
            federated_identity_credential_resource_name="eks-workload-identity",
            resource_name_=identity.name,
            resource_group_name=resource_group.name,
            issuer=oidc_issuers[cluster],
            subject=f"system:serviceaccount:{namespace}:{service_account}",
            audiences=[AZURE_TOKEN_EXCHANGE_AUDIENCE],
            opts=azure_opts,
        )

    # Account scope, not resource-group scope. This scoping is the whole reason each
    # consumer gets its own account: it is what stops one app's identity from reaching
    # another app's endpoint.
    #
    # principal_type is asserted rather than looked up, because a freshly created
    # identity that has not yet replicated fails the assignment with PrincipalNotFound
    # otherwise.
    assign_role(
        f"{account_name}-openai-user",
        account.id,
        identity.principal_id,
        "ServicePrincipal",
        COGNITIVE_SERVICES_OPENAI_USER_ROLE_ID,
    )
    if developer_group_object_id:
        assign_role(
            f"{account_name}-developer-openai-user",
            account.id,
            developer_group_object_id,
            "Group",
            COGNITIVE_SERVICES_OPENAI_USER_ROLE_ID,
        )

    decision_models = consumer_decision_models.get(consumer, [])
    if not decision_models:
        continue
    # A second account rather than a change of kind on the first, because changing an
    # account's kind replaces it, and the consumer's GPT deployments are live on it.
    # The same identity reaches both, so the pods need no second federated credential.
    decision_account_name = f"ol-decision-{consumer}-{stack_info.env_suffix}"
    decision_account = create_account(decision_account_name, "AIServices", consumer)
    decision_accounts[consumer] = decision_account
    decision_deployment_names[consumer] = deploy_models(
        decision_account,
        decision_account_name,
        consumer,
        decision_models,
        "Microsoft",
    )
    assign_role(
        f"{decision_account_name}-cognitive-services-user",
        decision_account.id,
        identity.principal_id,
        "ServicePrincipal",
        COGNITIVE_SERVICES_USER_ROLE_ID,
    )
    if developer_group_object_id:
        assign_role(
            f"{decision_account_name}-developer-cognitive-services-user",
            decision_account.id,
            developer_group_object_id,
            "Group",
            COGNITIVE_SERVICES_USER_ROLE_ID,
        )

export("resource_group_id", resource_group.id)
export("resource_group_name", resource_group.name)
export("location", location)
export(
    "cognitive_accounts",
    {
        consumer: {
            "id": account.id,
            "endpoint": account.properties.endpoint,
        }
        for consumer, account in cognitive_accounts.items()
    },
)
export("model_deployments", deployment_names)
export(
    "decision_accounts",
    {
        consumer: {
            "id": account.id,
            "endpoint": account.properties.endpoint,
        }
        for consumer, account in decision_accounts.items()
    },
)
export("decision_model_deployments", decision_deployment_names)
export(
    "workload_identities",
    {
        consumer: {
            "client_id": identity.client_id,
            "principal_id": identity.principal_id,
        }
        for consumer, identity in workload_identities.items()
    },
)
export("tenant_id", azure_secrets["tenant_id"])
export("subscription_id", azure_secrets["subscription_id"])
