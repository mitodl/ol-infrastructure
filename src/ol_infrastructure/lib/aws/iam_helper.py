import json
import re
from collections.abc import Sequence
from typing import Any, Literal

from parliament import analyze_policy_string
from parliament.finding import Finding

IAM_POLICY_VERSION = "2012-10-17"

ADMINISTRATOR_ACCESS_POLICY_ARN = "arn:aws:iam::aws:policy/AdministratorAccess"
READ_ONLY_ACCESS_POLICY_ARN = "arn:aws:iam::aws:policy/ReadOnlyAccess"
# Groups and policies for console users that infrastructure/aws/iam creates.
# Under /ol-infrastructure/ so the Concourse infra worker can manage them.
CONSOLE_GROUP_PATH = "/ol-infrastructure/console/"
CONSOLE_REQUIRE_MFA_POLICY_NAME = "console-require-mfa"

# All users with admin access to AWS
ADMIN_USERNAMES = [
    "cpatti",
    "dansubak",
    "ferdial",
    "ichuang",
    "mas48",
    "pdpinch",
    "qhoque",
    "shaidar",
    "tmacey",
]

# DevOps team members
DEVOPS_ADMIN_USERNAMES = [
    "cpatti",
    "mas48",
    "qhoque",
    "shaidar",
    "tmacey",
]

# DevOps team members plus some special extras
EKS_ADMIN_USERNAMES = [
    "cpatti",
    "dansubak",
    "mas48",
    "qhoque",
    "shaidar",
    "tmacey",
]

# Unused
EKS_DEVELOPER_USERNAMES = [
    "ambady",
    "abeglova",
    "jkachel",
    "rlougee",
]

# Every IAM user with an AWS console password. They all get the ReadOnly group
# as their baseline, so add a user here when giving them a console password and
# remove them when it's deleted.
CONSOLE_USERNAMES = sorted(
    {
        *ADMIN_USERNAMES,
        "abeglova",
        "ambady",
        "ptylkin",
        "rlougee",
    }
)


def _is_parliament_finding_filtered(
    finding: Finding, parliament_config: dict[str, Any]
) -> bool:
    issue_match = finding.issue in parliament_config
    if not issue_match:
        return False
    action_matches = []
    for location in parliament_config[finding.issue].get("ignore_locations", []):
        for action in location.get("actions", []):
            matches = [
                re.findall(action, finding_action, re.IGNORECASE)
                for finding_action in finding.location["actions"]
            ]
            action_matches.append(any(matches))
    else:  # noqa: PLW0120
        action_matches.append("all")
    return any(action_matches)


def lint_iam_policy(
    policy_document: str | dict[str, Any],
    stringify: bool = False,  # noqa: FBT001, FBT002
    parliament_config: dict[str, Any] | None = None,
) -> str | dict[str, Any]:
    """Lint the contents of an IAM policy and abort execution if issues are found.

    :param policy_document: An IAM policy document represented as a JSON encoded string
        or a dictionary
    :type policy_document: Union[Text, dict[Text, Any]]

    :param stringify: If set to true then the dictionary of the policy document will be
        returned as a JSON string.
    :type stringify: bool

    :param parliament_config: A configuration object to customize the strictness and
        error checking of the Parliament library.
    :type parliament_config: dict

    :raises Exception: If there are linting violations detected then a bare exception is
        raised with the findings.

    :returns: The contents of the policy document that is passed to the function.

    :rtype: Union[Text, dict[Text, Any]]
    """
    stringified_document = None
    if not isinstance(policy_document, str):
        stringified_document = json.dumps(policy_document)
    findings = analyze_policy_string(
        stringified_document or policy_document,
        include_community_auditors=True,
        config=parliament_config,
    ).findings
    findings = [
        finding
        for finding in findings
        if not _is_parliament_finding_filtered(finding, parliament_config or {})
    ]
    if findings:
        msg = "Potential issues found with IAM policy document"
        raise Exception(msg, findings)  # noqa: TRY002
    return (
        stringified_document if stringify and stringified_document else policy_document
    )


def _json_byte_size(document: dict[str, Any]) -> int:
    """Return the UTF-8 byte size of a document's compact JSON serialization.

    IAM's policy size quota is enforced on the document's byte size, not its
    character count -- these differ once any non-ASCII character appears.
    """
    return len(json.dumps(document).encode("utf-8"))


def _split_statement_by_action(
    base: dict[str, Any],
    actions: list[str],
    action_budget: int,
    max_bytes: int,
) -> list[dict[str, Any]]:
    """Split one statement's Action list into pieces that fit action_budget.

    Each returned piece is base (Effect/Resource/Condition) plus a slice of
    actions, small enough to serialize within action_budget on its own.

    :raises ValueError: If a single action, together with base, is too large
        to fit on its own -- there's no further way to split it.
    """
    pieces: list[dict[str, Any]] = []
    current: list[str] = []
    for action in actions:
        candidate = [*current, action]
        if _json_byte_size({**base, "Action": candidate}) <= action_budget:
            current = candidate
            continue
        if current:
            pieces.append({**base, "Action": current})
            current = []
        single_size = _json_byte_size({**base, "Action": [action]})
        if single_size > action_budget:
            msg = (
                f"IAM action {action!r} alone (with its statement's "
                f"Effect/Resource/Condition) is {single_size} bytes, which "
                f"exceeds the {action_budget}-byte per-statement budget "
                f"under max_bytes={max_bytes}; it cannot be split further."
            )
            raise ValueError(msg)
        current = [action]
    if current:
        pieces.append({**base, "Action": current})
    return pieces


def split_iam_policy_by_size(
    policy_definition: dict[str, Any],
    max_bytes: int = 6144,
) -> list[dict[str, Any]]:
    """Split a policy document into multiple documents that each fit max_bytes.

    IAM enforces a hard, non-adjustable 6,144 byte cap on a single managed
    policy document. A role can have several managed policies attached, so a
    document that would exceed the cap can instead be split into siblings that
    are all attached to the same role, each carrying its own copy of a
    statement's Effect/Resource/Condition and a slice of its Action list.

    :param policy_definition: An IAM policy document (Version + Statement).
    :param max_bytes: The per-document size ceiling to split against.

    :raises ValueError: If a single action, together with its statement's
        Effect/Resource/Condition, is too large to fit in any document on its
        own -- there's no further way to split it.

    :returns: One or more policy documents, each within max_bytes when
        JSON-serialized, that together grant everything policy_definition does.
    """
    version = policy_definition["Version"]
    envelope_size = _json_byte_size({"Version": version, "Statement": []})
    action_budget = max_bytes - envelope_size

    pieces: list[dict[str, Any]] = []
    for statement in policy_definition["Statement"]:
        actions = statement["Action"]
        if isinstance(actions, str):
            actions = [actions]
        base = {key: value for key, value in statement.items() if key != "Action"}
        pieces.extend(
            _split_statement_by_action(base, actions, action_budget, max_bytes)
        )

    documents: list[list[dict[str, Any]]] = []
    for piece in pieces:
        for document_statements in documents:
            candidate_size = _json_byte_size(
                {"Version": version, "Statement": [*document_statements, piece]}
            )
            if candidate_size <= max_bytes:
                document_statements.append(piece)
                break
        else:
            documents.append([piece])

    return [
        {"Version": version, "Statement": document_statements}
        for document_statements in documents
    ]


def route53_policy_template(zone_id: str | list[str]) -> dict[str, Any]:
    """Policy definition granting write access to one or more Route53 zones.

    This provides the permissions necessary to modify Route53 records, for example in a
    Caddy configuration that is using the DNS authorization method for Let's Encrypt.

    :param zone_id: The ID, or list of IDs, of the DNS zone(s) the policy is being
        generated for.
    :type zone_id: str | list[str]

    :returns: A dictionary object representing a policy document to allow access to
              modify records in a Route53 zone.
    """
    zone_ids = [zone_id] if isinstance(zone_id, str) else zone_id
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "route53:ListResourceRecordSets",
                    "route53:GetChange",
                    "route53:ChangeResourceRecordSets",
                ],
                "Resource": [f"arn:aws:route53:::hostedzone/{zid}" for zid in zone_ids]
                + ["arn:aws:route53:::change/*"],
            },
            {
                "Effect": "Allow",
                "Action": ["route53:ListHostedZonesByName", "route53:ListHostedZones"],
                "Resource": "*",
            },
        ],
    }


def oidc_trust_policy_template(
    oidc_identifier: str,
    account_id: str,
    k8s_service_account_identifier: str | list[str],
    operator: Literal["StringLike", "StringEquals"],
) -> dict[str, Any]:
    """Policy definition to allow EBS CSI driver installed into a EKS cluster
    to provision EBS resources

    :param oidc_identifier: The OIDC identifier from the cluster output prefixed
     with 'https://'
    :type oidc_identifier: str
    :param account_id: The numerical account identifier
    :type account_id: str
    :param k8s_service_account_identifier: The service account identifier(s) to apply
     to the :sub condition. Can be a single string or a list of strings.
    :type k8s_service_account_identifier: str | list[str]
    :param operator: Which string operator to use inside the conditional expression.
     vaild choices are "StringLike" and "StringEquals"
    :type operator: str

    :returns: A dictionary object representing a policy document to allow an EBS
     CSI driver installed into an EKS cluster to provision storage.
    """
    stripped_oidc_identifier = oidc_identifier.replace("https://", "")

    # Convert single identifier to list for uniform handling
    identifiers = (
        [k8s_service_account_identifier]
        if isinstance(k8s_service_account_identifier, str)
        else k8s_service_account_identifier
    )

    # For multiple identifiers, create separate statements
    statements = [
        {
            "Effect": "Allow",
            "Principal": {
                "Federated": f"arn:aws:iam::{account_id}:oidc-provider/{stripped_oidc_identifier}"  # noqa: E501
            },
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {
                f"{operator}": {
                    f"{stripped_oidc_identifier}:aud": "sts.amazonaws.com",
                    f"{stripped_oidc_identifier}:sub": f"{identifier}",
                }
            },
        }
        for identifier in identifiers
    ]

    return {
        "Version": IAM_POLICY_VERSION,
        "Statement": statements,
    }


# Downloads only. Leaving presigned uploads open from outside the VPC would let
# a stolen credential overwrite the objects too.
EKS_PRESIGNED_S3_ACTIONS = (
    "s3:GetObject",
    "s3:GetObjectVersion",
)
# Parliament's community auditors crash expanding Action "*" (they meet an AWS
# Config resource type missing from their service data) and report the crash as
# EXCEPTION. Its condition-key data lacks the global aws:ViaAWSService key, so
# it reports UNKNOWN_CONDITION_FOR_ACTION on every action the key applies to.
# Malformed statements are still reported.
EKS_NETWORK_PERIMETER_PARLIAMENT_CONFIG: dict[str, Any] = {
    "EXCEPTION": {"ignore_locations": []},
    "UNKNOWN_CONDITION_FOR_ACTION": {"ignore_locations": []},
}


def eks_network_perimeter_policy_name(cluster_name: str) -> str:
    return f"{cluster_name}-network-perimeter"


def eks_network_perimeter_policy_arn(account_id: str, cluster_name: str) -> str:
    """ARN of the perimeter policy that the cluster's EKS stack creates.

    :param account_id: The numerical account identifier.
    :param cluster_name: The EKS cluster name, e.g. ``data-production``.
    :returns: The policy ARN.
    :rtype: str
    """
    return (
        f"arn:aws:iam::{account_id}:policy/ol-infrastructure/eks/{cluster_name}/"
        f"{eks_network_perimeter_policy_name(cluster_name)}"
    )


def eks_network_perimeter_policy_document(
    source_ips: Sequence[str],
    vpc_id: str,
    presigned_s3_object_arns: Sequence[str] = (),
) -> dict[str, Any]:
    """Deny every call that does not come from the cluster's VPC.

    A call passes if it leaves through one of the VPC's NAT gateways, arrives
    through a VPC endpoint in the cluster's own VPC, or is made by an AWS
    service on the role's behalf. Matching ``aws:SourceVpc`` against the
    cluster's VPC, rather than only requiring that it is set, keeps a stolen
    credential from passing through a VPC endpoint in someone else's VPC.

    A presigned S3 URL is signed with the issuing role's credentials but sent by
    the browser that receives it, so S3 sees the browser's address. For a role
    that hands out presigned download URLs, ``presigned_s3_object_arns`` leaves
    object reads on those objects usable from anywhere.

    :param source_ips: The VPC's NAT gateway addresses and IPv6 range.
    :param vpc_id: The cluster's VPC.
    :param presigned_s3_object_arns: Objects the role presigns URLs for, e.g.
        ``arn:aws:s3:::bucket/*``.
    :returns: The policy document.
    :rtype: dict[str, Any]
    """
    condition = {
        "NotIpAddressIfExists": {"aws:SourceIp": list(source_ips)},
        "StringNotEqualsIfExists": {"aws:SourceVpc": vpc_id},
        "BoolIfExists": {"aws:ViaAWSService": "false"},
    }
    if not presigned_s3_object_arns:
        statements: list[dict[str, Any]] = [
            {
                "Sid": "DenyOutsideClusterVpc",
                "Effect": "Deny",
                "Action": "*",
                "Resource": "*",
                "Condition": condition,
            }
        ]
    else:
        statements = [
            {
                "Sid": "DenyOutsideClusterVpc",
                "Effect": "Deny",
                "NotAction": list(EKS_PRESIGNED_S3_ACTIONS),
                "Resource": "*",
                "Condition": condition,
            },
            {
                "Sid": "DenyUnpresignedObjectsOutsideClusterVpc",
                "Effect": "Deny",
                "Action": list(EKS_PRESIGNED_S3_ACTIONS),
                "NotResource": list(presigned_s3_object_arns),
                "Condition": condition,
            },
        ]
    document = {"Version": IAM_POLICY_VERSION, "Statement": statements}
    lint_iam_policy(document, parliament_config=EKS_NETWORK_PERIMETER_PARLIAMENT_CONFIG)
    return document


# Glue database naming conventions for the OL data lake, per environment.
#
# Anchored on purpose. These were previously a bare substring match --
# ``database/*{env_suffix}*`` -- which grants an environment access to any
# database whose name happens to contain its own name anywhere. That is not a
# scoping rule, it is a coincidence of naming: the QA identities reached
# ``ol_warehouse_production_qa_{external,intermediate,mart,staging}``, dbt
# developer schemas in the *production* namespace, one of them registered under
# ``s3://ol-data-lake-staging-production/``.
#
# "ci" makes the same failure far likelier than "qa" does, being two characters
# that appear inside ordinary words: a future
# ``ol_warehouse_production_pricing_mart`` would be reachable by the CI
# identities.
DATA_LAKE_GLUE_NAMESPACES = (
    # dbt writes ol_warehouse_{env}_{layer}, plus ol_warehouse_{env}_{user}_{layer}
    # for developer and branch schemas.
    "ol_warehouse_{env_suffix}",
    "ol_warehouse_{env_suffix}_*",
    # The raw landing databases exist in both separator styles.
    "ol_data_lake_*_{env_suffix}",
    "ol-data-lake-*-{env_suffix}",
)

# Environments that lower environments must never reach into, whatever the Allow
# statements happen to say. Deliberately one-directional: the risk being managed
# is QA or CI writing to production, not the reverse, and denying the production
# identities access to QA would break developers whose DAGSTER_ENV=dev targets
# the production dbt profile.
PROTECTED_DATA_LAKE_ENVIRONMENTS = ("production",)

# Environments with a data lake of their own, i.e. a Glue catalog a query engine
# can register.
DATA_LAKE_ENVIRONMENTS = ("ci", "qa", "production")

DataLakeAccess = Literal["read", "write"]

# Lakes a query engine registers besides its own, and what it may do in them.
# Production writes QA's because ol-data-platform's QA mirror runs on the
# production cluster and writes into it. CI reads QA's so slim data CI can defer
# unchanged upstream models to QA relations, and must not write there. Nothing
# registers CI's lake but CI. An entry here must also survive
# cross_environment_glue_denial for the engine's environment, or the catalog only
# advertises access that fails at query time.
_FOREIGN_DATA_LAKE_ACCESS: dict[str, dict[str, DataLakeAccess]] = {
    "production": {"qa": "write"},
    "ci": {"qa": "read"},
}

# The layer buckets each environment's lake keeps Iceberg tables in, as
# ol-data-lake-<stage>-<env>. The Airbyte landing zone,
# ol-data-lake-landing-zone-<env>, is deliberately not one of them.
DATA_LAKE_STAGES = (
    "raw",
    "staging",
    "intermediate",
    "mart",
    "integrations",
    "external",
    "dimensional",
    "reporting",
    "history",
)

# Layers a rebuild from raw cannot reproduce. ``history`` holds dbt snapshots:
# one row per version of a raw record, written run by run, so a lost table
# loses every version the source has since overwritten or deleted.
UNREBUILDABLE_DATA_LAKE_STAGES = ("raw", "history")

# Glue resource types the data lake identities act on, with the suffix each ARN
# needs after the database name.
_GLUE_RESOURCE_SUFFIXES = {
    "database": "",
    "table": "/*",
    "userDefinedFunction": "/*",
}


def data_lake_glue_namespaces(env_suffix: str) -> list[str]:
    """Database-name patterns belonging to one environment's data lake.

    :param env_suffix: The environment being scoped, e.g. ``qa``.
    :type env_suffix: str

    :returns: Glue database name patterns, anchored so that another
              environment's namespace cannot match.

    :rtype: list[str]
    """
    return [
        namespace.format(env_suffix=env_suffix)
        for namespace in DATA_LAKE_GLUE_NAMESPACES
    ]


def data_lake_glue_resources(
    env_suffix: str,
    resource_types: tuple[str, ...] = ("database", "table"),
) -> list[str]:
    """Glue ARNs scoped to one environment's data lake namespaces.

    :param env_suffix: The environment being scoped, e.g. ``qa``.
    :type env_suffix: str

    :param resource_types: Which Glue resource types to emit ARNs for. Defaults
        to databases and tables; the query engine passes
        ``userDefinedFunction`` as well, because it manages those too.
    :type resource_types: tuple[str, ...]

    :returns: A resource list for an IAM statement, including the catalog ARN
              that every Glue call needs.

    :rtype: list[str]
    """
    namespaces = data_lake_glue_namespaces(env_suffix)
    return ["arn:aws:glue:*:*:catalog"] + [
        f"arn:aws:glue:*:*:{resource_type}/{namespace}"
        f"{_GLUE_RESOURCE_SUFFIXES[resource_type]}"
        for resource_type in resource_types
        for namespace in namespaces
    ]


def data_lake_bucket_arns(env_suffix: str) -> list[str]:
    """S3 ARNs for one environment's lake layer buckets and their objects.

    :param env_suffix: The environment being scoped, e.g. ``qa``.
    :type env_suffix: str

    :returns: Bucket ARNs followed by their object ARNs, excluding the landing
              zone bucket.

    :rtype: list[str]
    """
    buckets = [
        f"arn:aws:s3:::ol-data-lake-{stage}-{env_suffix}" for stage in DATA_LAKE_STAGES
    ]
    return buckets + [f"{bucket}/*" for bucket in buckets]


def cross_environment_glue_denial(env_suffix: str) -> list[dict[str, Any]]:
    """Deny a lower environment any Glue action on a protected environment.

    Defence in depth rather than the primary control -- ``data_lake_glue_resources``
    already declines to grant it. This exists because an explicit Deny cannot be
    undone by a later Allow, and widening a grant for some unrelated reason is
    the way this would realistically regress.

    Attach the result to the principal being constrained, and never to a policy
    that is shared across environments. A Deny applies to whichever principal
    holds the document, not to the environment that generated it, so a shared
    policy carries it onto every role it is attached to. That is how the
    production StarRocks role ended up holding QA's "deny production" statement
    and losing the production Glue catalog: an explicit Deny cannot be undone by
    the Allow in the production policy attached beside it.

    Ship it as a dedicated managed policy attached to those principals, not as an
    inline ``iam.RolePolicy``. The Concourse deploy role is granted
    ``iam:CreatePolicy``, ``iam:CreatePolicyVersion`` and ``iam:AttachRolePolicy``
    but not ``iam:PutRolePolicy``, so an inline policy fails from CI with
    AccessDenied while the surrounding managed-policy update succeeds -- which
    publishes the Allow and strands the environment without the Deny. Nothing
    local catches this: a ``pulumi preview`` performs no writes, so it cannot
    surface a write-permission gap, and a developer applying by hand would not
    hit it either, since developer credentials do carry ``iam:PutRolePolicy``.
    Check what the deploy role can actually do before reaching for a new IAM
    resource type here.

    ``arn:aws:glue:*:*:catalog`` is deliberately absent, and must stay absent.
    Every Glue operation requires permission on the catalog, so denying it would
    deny every Glue call these identities make -- including the ones against
    their own databases -- rather than hardening anything. Confirmed with the
    IAM policy simulator: adding it turns ``glue:GetTable`` on the catalog from
    ``allowed`` into ``explicitDeny``. The catalog belongs in the Allow, which is
    where ``data_lake_glue_resources`` puts it.

    :param env_suffix: The environment the policy is being generated for.
    :type env_suffix: str

    :returns: A single Deny statement, or an empty list when the environment is
              itself protected and so has nothing to be kept out of.

    :rtype: list[dict[str, Any]]
    """
    protected = [
        environment
        for environment in PROTECTED_DATA_LAKE_ENVIRONMENTS
        if environment != env_suffix
    ]
    if not protected:
        return []
    return [
        {
            "Sid": "DenyCrossEnvironmentGlueAccess",
            "Effect": "Deny",
            "Action": "glue:*",
            # Built from the same namespaces the Allow is built from, so the two
            # cannot fall out of step. Denying only ``ol_warehouse_production*``
            # would leave the raw landing databases -- ``ol_data_lake_*_production``
            # and ``ol-data-lake-*-production`` -- uncovered, which is exactly the
            # gap this statement exists to close.
            "Resource": [
                f"arn:aws:glue:*:*:{resource_type}/{namespace}{suffix}"
                for environment in protected
                for namespace in data_lake_glue_namespaces(environment)
                for resource_type, suffix in _GLUE_RESOURCE_SUFFIXES.items()
            ],
        }
    ]


def query_engine_lake_access(env_suffix: str) -> dict[str, DataLakeAccess]:
    """Map each data lake a query engine in ``env_suffix`` registers to its access.

    Its own lake, which it writes, plus the foreign lakes granted in
    ``_FOREIGN_DATA_LAKE_ACCESS``. Callers attach the matching query-engine policy
    (read/write or read-only) from each lake's data_warehouse stack and register
    a catalog for it.

    :param env_suffix: The query engine's environment, e.g. ``qa``.
    :type env_suffix: str

    :returns: ``"read"`` or ``"write"`` keyed by environment suffix, in
              ``DATA_LAKE_ENVIRONMENTS`` order.

    :rtype: dict[str, DataLakeAccess]
    """
    foreign = _FOREIGN_DATA_LAKE_ACCESS.get(env_suffix, {})
    return {
        environment: "write" if environment == env_suffix else foreign[environment]
        for environment in DATA_LAKE_ENVIRONMENTS
        if environment == env_suffix or environment in foreign
    }


# Parliament's RESOURCE_MISMATCH flags bedrock:InvokeModel* for not also covering
# every resource type the action accepts (custom-model-deployment,
# provisioned-model, ...). Only foundation models and inference profiles are
# invoked. It has to be a blanket suppression: RESOURCE_MISMATCH findings carry
# no "actions" location, which _is_parliament_finding_filtered indexes.
BEDROCK_PARLIAMENT_CONFIG: dict[str, Any] = {"RESOURCE_MISMATCH": {}}

# A system-defined inference profile ID: a Region-group prefix (us, eu, apac, jp,
# us-gov, global, ...; AWS adds more) and then the model ID, <vendor>.<model>. No
# * or ?, since IAM would read either as a wildcard in the resource ARN.
_INFERENCE_PROFILE_ID = re.compile(r"[a-z-]+\.[a-z0-9-]+\.[A-Za-z0-9.:_-]+")
# A model family: vendor and model name without a version, e.g.
# anthropic.claude-haiku. No wildcards; the helper adds them.
_MODEL_FAMILY = re.compile(r"[a-z0-9]+\.[a-z0-9]+(?:-[a-z0-9]+)*")
# An application inference profile ARN. AWS assigns the trailing ID, so it is
# only known once the profile exists.
_APPLICATION_INFERENCE_PROFILE_ARN = re.compile(
    r"arn:aws[a-z-]*:bedrock:[a-z0-9-]+:\d{12}:application-inference-profile/[a-z0-9]+"
)


def bedrock_invoke_statements(
    account_id: str,
    vendor: str | None = None,
    inference_profiles: Sequence[str] | None = None,
    application_inference_profile_arns: Sequence[str] = (),
    model_families: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Statements that let a principal invoke Bedrock models on demand.

    Newer models (e.g. Claude Sonnet 5) can only be invoked on demand through a
    cross-Region inference profile, and granting a profile also requires the
    underlying foundation model in every Region the profile routes to. The
    Region wildcard covers that without pinning a destination list AWS can
    change. The Converse and ConverseStream APIs authorize against these same
    two InvokeModel actions.

    No aws-marketplace permissions. Invoking a Marketplace-backed model (e.g.
    Anthropic's) that the account hasn't enabled yet makes Bedrock start an
    account-wide subscription in the background, which needs the caller's
    aws-marketplace permissions. Without them the subscription fails, and calls
    return AccessDeniedException once the up-to-15-minute setup window closes.
    Calls can succeed during that window, so this is not a hard block on
    first use. Blocking a model outright takes an explicit Deny on invoking it.
    Once a model is enabled, invoking it needs no Marketplace permissions, so
    enabling a new third-party model stays an administrator's one-time step.
    Models not sold through Marketplace (Amazon, Meta, Mistral, ...) need no
    enablement.
    https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html

    Lint the policy with ``BEDROCK_PARLIAMENT_CONFIG``.

    :param account_id: The AWS account that owns the inference profiles.
    :type account_id: str

    :param vendor: Restrict to one model provider's models and profiles (e.g.
        ``anthropic``). ``None`` allows every provider, so switching vendor is
        a configuration change rather than an infrastructure one.
    :type vendor: str | None

    :param inference_profiles: Restrict to these system-defined inference
        profiles (e.g. ``us.anthropic.claude-sonnet-5``) and the model each one
        routes to, instead of a whole vendor. A global profile routes to the
        foundation model with an empty Region, which the Region wildcard also
        matches.
    :type inference_profiles: Sequence[str] | None

    :param model_families: Restrict to every version of these model families
        (e.g. ``anthropic.claude-haiku``), and their cross-Region profiles, so a
        workload can move to a newer version without a policy change while
        costlier families stay out of reach.
    :type model_families: Sequence[str] | None

    :param application_inference_profile_arns: Application inference profiles
        (tagged copies of a model or system-defined profile, for cost
        attribution) to allow as well. Invoking one also needs the model it
        copies, so ``vendor`` or ``inference_profiles`` must still cover that.
    :type application_inference_profile_arns: Sequence[str]

    :raises ValueError: If more than one of ``vendor``, ``inference_profiles``
        and ``model_families`` is given, or ``model_families`` is empty or
        names something other than ``vendor.family``, or ``inference_profiles``
        is empty or names something other than a system-defined profile ID, or
        an application inference profile is not named by its full ARN.

    :returns: The invoke statement.

    :rtype: list[dict[str, Any]]
    """
    scopes = (vendor, inference_profiles, model_families)
    if sum(scope is not None for scope in scopes) > 1:
        msg = "Pass one of vendor, inference_profiles or model_families, not both"
        raise ValueError(msg)
    if model_families is not None:
        if not model_families:
            # Falling through to the unscoped globs would allow every model.
            msg = "model_families is empty; name at least one family"
            raise ValueError(msg)
        invalid = [f for f in model_families if not _MODEL_FAMILY.fullmatch(f)]
        if invalid:
            msg = f"Not vendor.family names: {invalid}"
            raise ValueError(msg)
        # "-*" so anthropic.claude-haiku doesn't also match a longer family name
        # that merely starts with it.
        model_globs = [f"{family}-*" for family in model_families]
        profile_globs = [f"*.{family}-*" for family in model_families]
    elif inference_profiles is not None:
        if not inference_profiles:
            # Falling through to the unscoped globs would allow every model.
            msg = "inference_profiles is empty; name at least one profile"
            raise ValueError(msg)
        invalid = [
            profile
            for profile in inference_profiles
            if not _INFERENCE_PROFILE_ID.fullmatch(profile)
        ]
        if invalid:
            msg = f"Not system-defined inference profile IDs: {invalid}"
            raise ValueError(msg)
        # A system-defined profile ID is the model ID behind a Region-group
        # prefix: global.anthropic.claude-haiku-4-5-... routes to
        # anthropic.claude-haiku-4-5-...
        model_globs = [profile.split(".", 1)[1] for profile in inference_profiles]
        profile_globs = list(inference_profiles)
    else:
        model_globs = [f"{vendor}.*" if vendor else "*"]
        profile_globs = [f"*{vendor}*" if vendor else "*"]
    invalid_arns = [
        arn
        for arn in application_inference_profile_arns
        if not _APPLICATION_INFERENCE_PROFILE_ARN.fullmatch(arn)
    ]
    if invalid_arns:
        msg = f"Not application inference profile ARNs: {invalid_arns}"
        raise ValueError(msg)
    return [
        {
            "Effect": "Allow",
            "Action": [
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
            ],
            "Resource": [
                f"arn:aws:bedrock:*::foundation-model/{model_glob}"
                for model_glob in model_globs
            ]
            + [
                f"arn:aws:bedrock:*:{account_id}:inference-profile/{profile_glob}"
                for profile_glob in profile_globs
            ]
            + list(application_inference_profile_arns),
        },
    ]
