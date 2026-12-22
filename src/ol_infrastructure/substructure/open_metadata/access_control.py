"""OpenMetadata access policies, roles and teams, declared once.

The stack creates these with the access-control providers
(ol_infrastructure.providers.openmetadata.access_control), and the team sync
CronJob mirrors the teams into Keycloak groups.

A user's own roles come from the `roles` claim that Keycloak sends at login
(authorizer useRolesFromProvider in applications/open_metadata, mapping in
substructure/keycloak ol_data_platform.py OPEN_METADATA_ROLE_BY_REALM_ROLE):
ol-platform-admin and ol-data-engineer -> DataEngineer, ol-researcher ->
DataContributor, the two analyst roles and every other user -> DataConsumer.
No realm role maps to Admin; admins come from initialAdmins.  The claim
replaces the roles a user holds at login, and the team-keycloak-sync job
applies the same mapping every hour, so roles assigned in the UI to anyone but
an admin or a user with no Keycloak account do not survive the next run.  On
top of their own roles every user inherits the DataConsumer role and the
ORGANIZATION_POLICIES below from the Organization team, and a team's members
inherit its defaultRoles.

DataEngineer and DataContributor are the custom roles the claim names.  They
grant only what DataConsumer does not: DataConsumer already lets everyone
view everything and edit descriptions, tags, glossary terms, tier and
certification.
"""

from ol_infrastructure.providers.openmetadata.access_control import (
    OpenMetadataPolicyRule,
    OpenMetadataPolicySpec,
    OpenMetadataRoleSpec,
    OpenMetadataTeamSpec,
)

# Entity types that hold warehouse and BI metadata, as opposed to governance
# entities (glossaries, teams, policies).
_DATA_ASSET_RESOURCES: list[str] = [
    "apiEndpoint",
    "chart",
    "container",
    "dashboard",
    "dashboardDataModel",
    "database",
    "databaseSchema",
    "metric",
    "mlmodel",
    "pipeline",
    "searchIndex",
    "storedProcedure",
    "table",
    "topic",
]

# Entity types that hold a connection: credentials and a host the ingestion
# pods reach.
_SERVICE_RESOURCES: list[str] = [
    "apiService",
    "dashboardService",
    "databaseService",
    "driveService",
    "llmService",
    "mcpService",
    "messagingService",
    "metadataService",
    "mlmodelService",
    "pipelineService",
    "searchService",
    "securityService",
    "storageService",
]

# The roles OpenMetadata 2.1.2 seeds for bots (json/data/role/*Bot*Role.json).
# Bots skip their own teams' policies, but when a team owns the resource the
# server still applies that team's deny rules, up through Organization, to any
# caller outside the team (SubjectContext.getPolicies), bots included. No rule
# function tests whether the caller is a bot (isBotUser() tests the resource),
# and the seeded bots carry only their own role, so name them all. The bots
# this repo creates get DefaultBotRole from the server. A bot role added
# upstream fails closed: that bot gets 403 on team-owned resources.
_BOT_ROLES: list[str] = [
    "ApplicationBotImpersonationRole",
    "ApplicationBotRole",
    "AutoClassificationBotRole",
    "BotImpersonationRole",
    "BotNonAdminImpersonationRole",
    "DataQualityBotRole",
    "DefaultBotRole",
    "GovernanceBotRole",
    "IngestionBotRole",
    "LineageBotRole",
    "ProfilerBotRole",
    "QualityBotRole",
    "ScimBotRole",
    "UsageBotRole",
]
_NOT_A_BOT = "!hasAnyRole({})".format(", ".join(f"'{role}'" for role in _BOT_ROLES))

POLICIES: list[OpenMetadataPolicySpec] = [
    # The default policies give everyone ViewAll on every resource, and an
    # alert's Slack webhook URL lets anyone who has it post to the alert
    # channel.  A deny rule wins over every allow and admins skip policy
    # evaluation, so denying All leaves only admins able to read, edit or
    # create alerts through /v1/events/subscriptions.  It also blocks the
    # description edit the default DataConsumerPolicy allows.
    #
    # Through 2.0.x the URL was returned unmasked (EventSubscriptionRepository
    # only masked it on /testDestination), and two reads no policy can close
    # exposed it: an empty PATCH, which is authorized only for the operations it
    # touches (JsonPatchUtils.getMetadataOperations) and so passes for any user,
    # returned the whole alert; and the change-event feed (GET /v1/events),
    # which is not permission-checked, keeps each alert's create and update.
    # 2.1 masks the URL in the subscription API's GET, create, update and PATCH
    # responses (DestinationSecrets.mask), which closes the PATCH read.
    # Whether it also masks the change-event feed is unverified, so the deny
    # stays.
    OpenMetadataPolicySpec(
        name="HideAlertDestinationsPolicy",
        display_name="Hide Alert Destinations Policy",
        description=(
            "Keeps alerts and notifications, whose Slack webhook URLs let "
            "anyone post to the alert channel, out of the alerts API for every "
            "user but admins."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="HideAlertDestinationsPolicy-EventSubscriptions",
                description="Deny every operation on alerts and notifications.",
                effect="deny",
                resources=["eventsubscription"],
                operations=["All"],
            ),
        ],
    ),
    # A test-connection workflow, an ingestion pipeline or an app run is a pod,
    # under the ingestion service account and its IRSA role, that connects to
    # whatever host its config names. Trigger authorizes a test connection with
    # EditAll on the named service (WorkflowResource.authorizeTestConnection),
    # and OrganizationPolicy's isOwner() rule grants All on anything a user's team
    # owns, including a new pipeline, whose create inherits its service's owners
    # (CreateResourceContext.getOwners). So team ownership of a service was
    # enough to write a pipeline and run it. Workflows, services, apps and bots
    # have no parent, so creating them is already admin-only; the rules keep it
    # so if ownership or the defaults change.
    #
    # In a deny, EditAll matches every Edit operation, so non-admins also lose
    # description, tag and owner edits on services and pipelines, and enabling
    # or disabling a pipeline. A connection PATCH is authorized as EditAll, so
    # there is no narrower rule. Stewards keep Trigger, which runs a pipeline or
    # app as an admin defined it.
    OpenMetadataPolicySpec(
        name="AdminOnlyConnectionsPolicy",
        display_name="Admin Only Connections Policy",
        description=(
            "Leaves services, ingestion pipeline definitions, apps, automation "
            "workflows and bots to admins, because each runs a pod that "
            "connects wherever its config points."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="AdminOnlyConnectionsPolicy-Workflows",
                description=(
                    "Deny every operation on automation workflows such as test "
                    "connections."
                ),
                effect="deny",
                condition=_NOT_A_BOT,
                resources=["workflow"],
                operations=["All"],
            ),
            OpenMetadataPolicyRule(
                name="AdminOnlyConnectionsPolicy-Bots",
                description=(
                    "Deny every operation on bots. Their tokens are authorized "
                    "on the bot's user, which only admins can edit."
                ),
                effect="deny",
                condition=_NOT_A_BOT,
                resources=["bot"],
                operations=["All"],
            ),
            OpenMetadataPolicyRule(
                name="AdminOnlyConnectionsPolicy-Services",
                description="Deny creating, changing or deleting a service.",
                effect="deny",
                condition=_NOT_A_BOT,
                resources=_SERVICE_RESOURCES,
                operations=["Create", "Delete", "EditAll"],
            ),
            OpenMetadataPolicyRule(
                name="AdminOnlyConnectionsPolicy-IngestionPipelines",
                description=(
                    "Deny creating, changing, deploying or deleting an ingestion "
                    "pipeline."
                ),
                effect="deny",
                condition=_NOT_A_BOT,
                resources=["ingestionPipeline"],
                # An Automator pipeline is created with its own operation
                # (IngestionPipelineResource.getOperationForPipelineType).
                operations=[
                    "BulkCreate",
                    "Create",
                    "CreateIngestionPipelineAutomator",
                    "Delete",
                    "Deploy",
                    "EditAll",
                ],
            ),
            OpenMetadataPolicyRule(
                name="AdminOnlyConnectionsPolicy-Apps",
                description=(
                    "Deny installing, configuring, deploying or removing an app."
                ),
                effect="deny",
                condition=_NOT_A_BOT,
                resources=["app"],
                operations=["Create", "Delete", "Deploy", "EditAll"],
            ),
        ],
    ),
    OpenMetadataPolicySpec(
        name="DataEngineerPolicy",
        display_name="Data Engineer Policy",
        description=(
            "Technical metadata, lineage and data quality tests on data assets."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="DataEngineerPolicy-TechnicalMetadata",
                description="Edit technical metadata and lineage of data assets.",
                effect="allow",
                resources=_DATA_ASSET_RESOURCES,
                operations=[
                    "EditCustomFields",
                    "EditDescription",
                    "EditDisplayName",
                    "EditLineage",
                    "EditTags",
                ],
            ),
            OpenMetadataPolicyRule(
                name="DataEngineerPolicy-DataQuality",
                description=(
                    "Add and edit the tests on a table, and triage their failures."
                ),
                effect="allow",
                resources=["table", "testCase", "testSuite"],
                operations=["CreateTests", "EditTests"],
            ),
            OpenMetadataPolicyRule(
                name="DataEngineerPolicy-TestCases",
                description="Create and edit test cases and test suites.",
                effect="allow",
                resources=["testCase", "testSuite"],
                operations=["Create", "EditAll"],
            ),
        ],
    ),
    OpenMetadataPolicySpec(
        name="DataContributorPolicy",
        display_name="Data Contributor Policy",
        description="Save queries against data assets.",
        rules=[
            # A saved query is owned by its author, so OrganizationPolicy's
            # owner rule covers editing and deleting it afterwards.
            OpenMetadataPolicyRule(
                name="DataContributorPolicy-Queries",
                description="Save SQL queries to data assets.",
                effect="allow",
                resources=["query"],
                operations=["Create"],
            ),
        ],
    ),
    # Exactly what ol-data-platform's asset_check_openmetadata_sensor (lakehouse
    # code location) needs: GET and, when missing, PUT the
    # dagsterAssetCheck test definition (ViewBasic, Create); GET and POST a test
    # case (ViewTests, CreateTests on its table); POST its results (EditTests on
    # the table).  Bots inherit no team policies.  OpenMetadata also gives every
    # bot DefaultBotRole, which cannot be removed, so the token can still view
    # everything and edit descriptions, tags, glossary terms, tier and
    # certification on any entity, and file tasks, through its
    # DataConsumerPolicy.
    OpenMetadataPolicySpec(
        name="DagsterBotPolicy",
        display_name="Dagster Bot Policy",
        description=(
            "Lets Dagster write its asset check results as test cases on tables."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="DagsterBotRule-TestDefinition",
                description=(
                    "Read test definitions and create the one Dagster's checks "
                    "use when it is missing."
                ),
                effect="allow",
                resources=["testDefinition"],
                operations=["Create", "ViewBasic"],
            ),
            OpenMetadataPolicyRule(
                name="DagsterBotRule-TableTests",
                description=(
                    "Read and create test cases on tables and add their results."
                ),
                effect="allow",
                resources=["table"],
                operations=["CreateTests", "EditTests", "ViewTests"],
            ),
        ],
    ),
    # What ol-data-platform's `ol-dbt metrics sync` needs on top of
    # DefaultBotRole's ViewAll: PUT a metric (Create when it is new; a PUT to an
    # existing one is authorized as EditAll, EntityUtil.createOrUpdateOperation),
    # PATCH its description, owners, reviewers, tags, status and
    # extension.metricFileSha256 (covered by EditAll; /entityStatus maps to no
    # narrower operation), and PUT a lineage edge from each implemented_by
    # entity, which checks EditLineage on both ends (LineageResource.addLineage).
    # EditAll on metric covers the metric's end; the lineage rule lists every
    # entity type an implemented_by entry can name (ol-data-platform
    # ENTITY_COLLECTIONS).  DefaultBotPolicy's EditDisplayName deny does not
    # block the EditAll PUT, but EntityUpdater.updateDisplayName then keeps the
    # stored non-empty displayName for any bot it denies, so the sync can set a
    # metric's displayName only on create or where the metric has none.
    OpenMetadataPolicySpec(
        name="MetricsSyncBotPolicy",
        display_name="Metrics Sync Bot Policy",
        description=(
            "Lets ol-dbt metrics sync create and update Metric entities and add "
            "lineage to them from the entities that implement them."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="MetricsSyncBotRule-Metrics",
                description="Create metrics and edit any field of them.",
                effect="allow",
                resources=["metric"],
                operations=["Create", "EditAll"],
            ),
            OpenMetadataPolicyRule(
                name="MetricsSyncBotRule-Lineage",
                description=(
                    "Add lineage edges to metrics from the entities that "
                    "implement them."
                ),
                effect="allow",
                resources=[
                    "table",
                    "topic",
                    "apiEndpoint",
                    "dashboardDataModel",
                    "container",
                ],
                operations=["EditLineage"],
            ),
        ],
    ),
    # What ol-data-platform's `ol-dbt glossary sync` needs to do what the
    # om_server_config Job did for the glossary: read the data-platform team to
    # own and review a new glossary; POST the glossary and its terms (Create
    # only: the owners, reviewers, parent and relatedTerms in a create body are
    # not authorized separately, EntityResource.create); PATCH the glossary's
    # description (EditDescription); and PATCH a term's description, synonyms,
    # references and relatedTerms.  Only description maps to a narrower
    # operation, so a term PATCH is authorized as EditAll
    # (JsonPatchUtils.getMetadataOperation, ResourceRegistry).  Reads are also
    # covered by DefaultBotRole's ViewAll, which every bot holds.
    #
    # EditAll on glossaryTerm also covers /entityStatus, which maps to no
    # narrower operation, so no rule can grant the term edits and withhold
    # status changes.  What keeps the bot from approving its own terms is that
    # it is not a reviewer: OpenMetadata refuses a non-reviewer's move from In
    # Review to Approved or Rejected (EntityRepository.updateEntityStatus).
    # That check does not cover a term still in Draft.  DefaultBotPolicy denies
    # EditDisplayName, so a displayName is set only on create.
    OpenMetadataPolicySpec(
        name="GlossarySyncBotPolicy",
        display_name="Glossary Sync Bot Policy",
        description=(
            "Lets ol-dbt glossary sync create the business glossary and its "
            "terms and keep their descriptions, synonyms, references and "
            "related terms as declared."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="GlossarySyncBotRule-Glossary",
                description="Read and create glossaries and edit their description.",
                effect="allow",
                resources=["glossary"],
                operations=["Create", "EditDescription", "ViewBasic"],
            ),
            OpenMetadataPolicyRule(
                name="GlossarySyncBotRule-Terms",
                description="Read, create and edit glossary terms.",
                effect="allow",
                resources=["glossaryTerm"],
                operations=["Create", "EditAll", "ViewBasic"],
            ),
            OpenMetadataPolicyRule(
                name="GlossarySyncBotRule-Teams",
                description="Read the team that owns and reviews the glossary.",
                effect="allow",
                resources=["team"],
                operations=["ViewBasic"],
            ),
        ],
    ),
    # What ol-data-platform's `ol-dbt articles sync` needs: read the team that
    # owns each article, POST a missing Context Center page (Create), and PATCH
    # an existing one's description and relatedEntities (EditAll covers
    # both).  It patches rather than
    # PUTs because a bot's PUT keeps a stored description
    # (EntityUpdater.keepsStoredDescription).  The page's relatedEntities are
    # stored as a relationship from each table to the page, which the server
    # does not authorize against the table (KnowledgePageRepository), so the
    # bot needs nothing on tables beyond DefaultBotRole's ViewAll for the
    # lookups.
    OpenMetadataPolicySpec(
        name="ArticlesSyncBotPolicy",
        display_name="Articles Sync Bot Policy",
        description=(
            "Lets ol-dbt articles sync publish ol-data-platform's articles/ as "
            "Context Center articles."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="ArticlesSyncBotRule-Pages",
                description="Read, create and rewrite Context Center pages.",
                effect="allow",
                resources=["page"],
                operations=["Create", "EditAll", "ViewBasic"],
            ),
            OpenMetadataPolicyRule(
                name="ArticlesSyncBotRule-Teams",
                description="Read the teams that own the articles.",
                effect="allow",
                resources=["team"],
                operations=["ViewBasic"],
            ),
        ],
    ),
    # What ol-data-platform's `ol-dbt pii sync` needs: PATCH a table's
    # /columns/<n>/tags to set or replace its PII label.  A patch of tags maps
    # to EditTags (JsonPatchUtils.getMetadataOperation), and the table reads
    # are covered by DefaultBotRole's ViewAll.
    OpenMetadataPolicySpec(
        name="PiiSyncBotPolicy",
        display_name="PII Sync Bot Policy",
        description=(
            "Lets ol-dbt pii sync write the PII tags declared in ol-data-platform "
            "and carried through dbt lineage onto table columns."
        ),
        rules=[
            OpenMetadataPolicyRule(
                name="PiiSyncBotRule-Tables",
                description="Edit the tags of tables and their columns.",
                effect="allow",
                resources=["table"],
                operations=["EditTags"],
            ),
        ],
    ),
]

# These names are the values Keycloak sends in the `roles` claim, so renaming
# one here without renaming its Keycloak client role leaves its holders with no
# role.
ROLES: list[OpenMetadataRoleSpec] = [
    OpenMetadataRoleSpec(
        name="DataEngineer",
        display_name="Data Engineer",
        description=(
            "Maintains technical metadata, lineage and data quality tests. "
            "Granted by the ol-data-engineer and ol-platform-admin Keycloak "
            "roles."
        ),
        policies=["DataEngineerPolicy"],
    ),
    OpenMetadataRoleSpec(
        name="DataContributor",
        display_name="Data Contributor",
        description=(
            "Documents data assets and saves queries against them. Granted by "
            "the ol-researcher Keycloak role."
        ),
        policies=["DataContributorPolicy"],
    ),
    # Bots inherit no team policies, so these, whose tokens live outside
    # OpenMetadata's own deployment, carry the deny themselves.
    OpenMetadataRoleSpec(
        name="DagsterBotRole",
        display_name="Dagster Bot Role",
        description="Role of dagster-bot.",
        policies=["DagsterBotPolicy", "HideAlertDestinationsPolicy"],
    ),
    OpenMetadataRoleSpec(
        name="MetricsSyncBotRole",
        display_name="Metrics Sync Bot Role",
        description="Role of metrics-sync-bot.",
        policies=["HideAlertDestinationsPolicy", "MetricsSyncBotPolicy"],
    ),
    OpenMetadataRoleSpec(
        name="GlossarySyncBotRole",
        display_name="Glossary Sync Bot Role",
        description="Role of glossary-sync-bot.",
        policies=["GlossarySyncBotPolicy", "HideAlertDestinationsPolicy"],
    ),
    OpenMetadataRoleSpec(
        name="ArticlesSyncBotRole",
        display_name="Articles Sync Bot Role",
        description="Role of articles-sync-bot.",
        policies=["ArticlesSyncBotPolicy", "HideAlertDestinationsPolicy"],
    ),
    OpenMetadataRoleSpec(
        name="PiiSyncBotRole",
        display_name="PII Sync Bot Role",
        description="Role of pii-sync-bot.",
        policies=["HideAlertDestinationsPolicy", "PiiSyncBotPolicy"],
    ),
]

# Every user inherits the Organization team's policies.  OrganizationPolicy is
# the one the server seeds there (owner-based edit rights); it stays.
ORGANIZATION_POLICIES: list[str] = [
    "AdminOnlyConnectionsPolicy",
    "HideAlertDestinationsPolicy",
    "OrganizationPolicy",
]

# Each is a Group (the only team type that can own assets and hold users) under
# Organization.  Asset ownership and alert routing refer to these names, so
# renaming one orphans what it owns.  Membership is assigned in the
# OpenMetadata UI.
#
# data-platform members are the stewards: DataSteward adds owners, display
# names, lineage and running ingestion to what DataConsumer allows.  The team is
# also who reviews data contracts, but in ol-data-platform pull requests:
# contracts are synced to OpenMetadata already Approved, so OpenMetadata's own
# approval step (an In Review contract that only its `reviewers` can approve) is
# not used.  The other teams' default roles are left as they are.
TEAMS: list[OpenMetadataTeamSpec] = [
    OpenMetadataTeamSpec(
        name="data-platform",
        display_name="Data Platform",
        description=(
            "Builds and operates the data platform. Default owner of warehouse assets."
        ),
        default_roles=["DataSteward"],
    ),
    OpenMetadataTeamSpec(
        name="analytics",
        display_name="Analytics",
        description="Analysts who work with the warehouse.",
    ),
    OpenMetadataTeamSpec(
        name="b2b",
        display_name="B2B",
        description=(
            "Reviews the B2B business metrics and partner dashboard definitions."
        ),
    ),
]
