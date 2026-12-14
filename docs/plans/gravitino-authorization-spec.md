# Authorization spec: Gravitino roles, groups and grants for the data lake catalog

Status: spec, ready for review. Two decisions need an owner (A5, A6).
Date: 2026-09-18
Project: `wp-starrocks-iceberg-rest-catalog-jwt-identity-dele-13ccbe`
Task: `tk-spec-cedar-authorization-policy-set-for-lakekeep-cf7568`, rewritten against Gravitino.
Cedar is gone (Vakamo enterprise only), and so is Lakekeeper. See
`docs/plans/iceberg-rest-catalog-evaluation.md`.
Depends on: `docs/plans/gravitino-keycloak-integration-spec.md` (identity, D4 principal, D5 groups)
and `docs/plans/gravitino-deployment-spec.md` (topology, P10 jobs).

## Scope

Which Gravitino objects exist, which roles hold which privileges on them, how humans and machines
come to hold those roles, and how the whole thing is applied and kept from drifting.

## Decisions

| # | Decision |
|---|---|
| A1 | One metalake per environment, `ol_data_platform`, one catalog, `ol_data_lake_<env>`. Schemas are the existing `ol_warehouse_<env>_<layer>` Glue databases. |
| A2 | Six Gravitino groups and six roles, one of each per governance role, named identically to the `role_keys` values. Every privilege is granted to a role and every role to a group. No user holds a role directly. |
| A3 | Grants are enumerated per layer schema, never catalog-wide, except for the two engineering roles. |
| A4 | Desired state is one data structure in `ol_infrastructure`, consumed by both this catalog and the StarRocks `GRANT`s, so the two layers cannot disagree. |
| A5 | DECISION REQUIRED: what `ol_researcher` and `ol_instructor` may read. Recommended default: nothing, until a data owner says what. |
| A6 | DECISION REQUIRED: narrow the live StarRocks grants to the same layer map at the same time. Recommended: yes. |
| A7 | Applied by a reconciler CronJob, as the service admin, through the REST API over mTLS. There is no policy file to mount. |
| A8 | The reconciler adds users to the metalake from Keycloak role membership. It never grants anything to a user. |
| A9 | Schemas are owned by the `ol_data_engineer` group, not by whoever created them. |
| A10 | `DENY` is reserved for named exceptions. None on day one. |

## What exists to grant on

The June ACL model (`tk-design-per-user-acl-model-for-iceberg-rest-catal-ae239e`) grants on
`silver_analytics`, `gold_analytics`, `gold_operations` and `silver_operations`. None of those
exist. `aws glue get-databases` in account 610119931565 on 2026-09-18 shows one Glue database per
dbt layer per environment, created by `infrastructure/aws/data_warehouse/__main__.py:197-207`:

```
ol_warehouse_<env>_raw
ol_warehouse_<env>_staging
ol_warehouse_<env>_intermediate
ol_warehouse_<env>_dimensional
ol_warehouse_<env>_mart
ol_warehouse_<env>_reporting
ol_warehouse_<env>_integrations
ol_warehouse_<env>_external
ol_warehouse_<env>_migration      (dbt-created, no Pulumi resource)
```

The same Production Glue catalog also holds dozens of per-developer dbt schemas
(`ol_warehouse_production_<name>_<layer>`, e.g. `ol_warehouse_production_tmacey_mart`) with
production-derived data in them. They are the reason for A3. A catalog-wide `SELECT_TABLE` would
hand every developer's scratch copy to every analyst.

So the model below is the June model's intent (role to namespace, no per-user grants) re-expressed
against the real layers.

## A1: object layout

```
metalake  ol_data_platform                      owner: service-account-ol-gravitino-admin
  catalog ol_data_lake_<env>                    provider lakehouse-iceberg
    schema ol_warehouse_<env>_<layer>           owner: group ol_data_engineer (A9)
      table ...
```

The Iceberg REST `warehouse` is the Gravitino catalog name (`IcebergConfigOperations.java:101-108`
at v1.3.0), so StarRocks' human-facing catalog sets `'iceberg.catalog.warehouse'='ol_data_lake_<env>'`.

## A2, A3: roles and privileges

The role-to-layer intent already exists in one place: the `+grants` blocks of
`src/ol_dbt/dbt_project.yml` in ol-data-platform, written for Trino. This table is derived from
them, dropping the Trino-only roles (`read_only_production`, `reverse_etl`, `finance`, and so on).

| Layer | `ol_data_analyst` | `ol_business_analyst` | `ol_researcher` | `ol_instructor` |
|---|---|---|---|---|
| raw | | | | |
| staging | read | | | |
| migration | read | | | |
| intermediate | read | read | | |
| dimensional | read | read | | |
| mart | read | read | | |
| reporting | read | read | | |
| integrations | read | | | |
| external | read | read | | |

`ol_platform_admin` and `ol_data_engineer` get read and write on the whole catalog, dev schemas
included. The June model gave both "ALL on ALL namespaces", and data engineers need to reach their
own dev schemas.

`raw` gets no analyst grant because dbt grants none on it. It is Airbyte's landing layer, not a
dbt model layer. `external` follows its dbt grant (`dbt_project.yml:205-210`).

In Gravitino terms, "read" on a layer is a role whose securable objects are:

```
catalog ol_data_lake_<env>                       USE_CATALOG
schema  ol_data_lake_<env>.ol_warehouse_<env>_X  USE_SCHEMA, SELECT_TABLE
```

`USE_CATALOG` and `USE_SCHEMA` are both required in addition to `SELECT_TABLE`. The spike measured
that `SELECT_TABLE` alone yields 403. `SELECT_TABLE` on the schema covers every table in it,
including ones created later, because privileges inherit downward.

The engineering roles:

```
catalog ol_data_lake_<env>   USE_CATALOG, USE_SCHEMA, CREATE_SCHEMA,
                             SELECT_TABLE, MODIFY_TABLE, CREATE_TABLE
```

Neither engineering role gets `MANAGE_GRANTS`, `MANAGE_USERS`, `MANAGE_GROUPS` or `CREATE_ROLE`.
Grants change by editing the desired state (A4), not by hand. A hand-made grant on a managed role
gets reverted on the next reconcile.

No role ever gets `REGISTER_JOB_TEMPLATE`, `RUN_JOB` or `USE_JOB_TEMPLATE`. Gravitino's job system
runs shell job templates inside the server process by default, so those privileges are code execution
in the Gravitino pod (deployment spec P8). The reconciler should refuse to apply desired state that
contains any of them.

Groups are the six `role_keys` values, which Gravitino reads through
`groupsFields = role_keys` (Keycloak spec D5). Group objects in Gravitino hold no member list; the
spike showed membership comes entirely from the token, and a Keycloak-only change moved `alice`
from 200 to 403 with no Gravitino write.

## A4: one source of truth for both layers

StarRocks `GRANT`s stay the query-time filter under any catalog, because the FE metadata cache
serves repeated reads without calling the catalog. The spike showed the two layers intersect. Alice
was authorized in Gravitino and still refused by StarRocks until StarRocks granted her `SELECT` too.
So if the two disagree, the effective permission is the narrower one and nobody can tell which layer
did the refusing.

Express the table above once, as data, e.g. `ol_infrastructure/lib/data_lake_access.py`:

```python
class LakeAccess(str, Enum):
    read = "read"
    write = "write"

GOVERNANCE_LAYER_ACCESS: dict[str, dict[str, LakeAccess]] = {
    "ol_data_analyst": {
        "staging": LakeAccess.read,
        "migration": LakeAccess.read,
        ...
    },
    ...
}
CATALOG_WIDE_WRITE_ROLES = ("ol_platform_admin", "ol_data_engineer")
```

`substructure/starrocks/__main__.py` generates its per-database `GRANT SELECT ON ALL TABLES IN
DATABASE ...` from it. The Gravitino stack serializes it with `json.dumps` into the reconciler's
ConfigMap. Neither side templates the other's syntax.

## A6: the live StarRocks grants are wider than this

`substructure/starrocks/__main__.py` (the `_iceberg_roles_sql` block, lines 343-396) grants every
governance role, `ol_researcher` and `ol_instructor` included, `SELECT ON ALL TABLES IN ALL
DATABASES` on both `ol_data_lake_qa` and `ol_data_lake_production`, dev schemas included. The code
comment there defers database-level scoping "once the Glue catalog database naming is confirmed".
It is confirmed above.

`starrocks:enable_data_lake_integration` is `"true"` in both `Pulumi.lakehouse.QA.yaml` and
`Pulumi.lakehouse.Production.yaml` (line 11 of each, in `substructure/starrocks`), so these grants are
applied in both environments. Whether any human currently holds `ol_researcher` or `ol_instructor`
was not checked, so how far the over-grant reaches in practice is unverified. Recommend landing A4's
StarRocks half before, and independently of, Gravitino. It is useful on its own and it removes the
disagreement before there is a second layer to disagree with.

## A5: researchers and instructors

No dbt grant names either role, so there is no recorded intent to derive from. The June model gave
`ol_researcher` "silver_analytics, gold_analytics" and `ol_instructor` "gold_analytics,
gold_operations", but those names map onto no real layer, and guessing that "gold" means `mart`
would hand learner-level data to anyone holding either role.

Recommend: both roles exist, both groups exist, neither holds any privilege until a data owner names
the layers or tables. A user who holds only one of these roles gets 403 on `listNamespaces`, which
is the correct failure for an undecided policy.

If the answer turns out to be "some tables in `mart`, not all", that is where table-level grants or
a schema-level grant plus a table-level `DENY` (A10) come in.

## Machine identities

| Principal | Needs | How |
|---|---|---|
| `ol-gravitino-catalog` (bootstrap, Keycloak spec D2) | Authenticate to `GET /v1/config` at StarRocks catalog creation | Nothing. The spike showed `/v1/config` requires authentication only. Not added to the metalake, and never granted anything: StarRocks commits every `INSERT` as this principal, not as the user (`gravitino-glue-backend-spike-results.md`, item 2), so a grant here is a write grant for every StarRocks user. |
| `ol-gravitino-admin` (reconciler) | Create the metalake, catalog, groups, roles, grants; add users | `gravitino.authorization.serviceAdmins`. It creates the metalake and so owns it. The only workload holding the management API's client certificate (deployment spec P7). Owning the metalake makes it able to run job templates, i.e. code execution in the Gravitino pod (deployment spec P8). |
| Pipeline writers | Write any layer | Only under deployment Option B (they then talk to the catalog). A Keycloak service-account client per writer, holding the `ol_data_engineer` client role through `ClientServiceAccountRole` (Keycloak spec M15), so it arrives as group `ol_data_engineer`. Added to the metalake like a human. |

Under deployment Option A the pipeline writers keep writing to Glue directly, and there are no
pipeline principals in Gravitino at all. The reconciler as built would not add them either: it walks
`GET /admin/realms/{realm}/users` with no filter, and Keycloak leaves service accounts out of that
list (`UsersResource.getUsers`, 26.7.4). Under Option B it also has to enumerate clients with
`serviceAccountsEnabled` and read `/clients/{id}/service-account-user` for each.

Writes through StarRocks are not part of this model. StarRocks 4.1.3 plans an `INSERT` as the user but
commits it with the catalog's bootstrap credential, so with the bootstrap principal holding nothing,
every StarRocks write to the Gravitino catalog fails. That is the intended outcome until StarRocks
commits with the user's session.

`ol-gravitino-admin` is a new Keycloak client beyond what the Keycloak spec provisions: CONFIDENTIAL,
service accounts only, secret at `secret-operations/sso/gravitino-admin`. It needs:

- An `AudienceProtocolMapper` for `ol-gravitino-catalog` with `add_to_access_token=True`, as a fourth
  entry in the Keycloak spec's mapper loop. Gravitino accepts exactly one `serviceAudience`
  (Keycloak spec M5), so without it every reconciler call is a 401.
- The `realm-management` client roles `view-users` and `view-clients` on its service account, for A8.

Its principal resolves to `service-account-ol-gravitino-admin` (34 characters, inside the STS
session-name limit in deployment spec P6) through the D4 `preferred_username` fallback. Verify that
fallback against a real token first, as the Keycloak spec already asks.

## A7: how it is applied

Gravitino has no policy file. Everything above is REST API state in the entity store. The management
API requires a client certificate from a namespace-local CA (deployment spec P7) and has no route
out of the cluster, so it cannot be applied from a Pulumi run on a Concourse worker the way the
StarRocks roles are.

`gravitino-reconcile`, a CronJob every 15 minutes in the `gravitino` namespace (deployment spec P10),
with desired state mounted from a ConfigMap that Pulumi renders. It authenticates twice: the client
certificate gets it through the TLS handshake, and the `ol-gravitino-admin` bearer token makes it the
service admin. Each run:

1. Ensures the metalake and catalog exist, with the catalog properties from the deployment spec.
2. Ensures the six groups exist.
3. For each role, computes the desired securable objects and privileges from the ConfigMap, then
   grants what is missing and revokes what is present but not desired. It only touches the six
   roles it manages. Anything else is reported but left alone, with one exception: a role listed in
   `RETIRED_ROLES` (`lib/data_lake_access.py`) is emptied and revoked from every group and user. A
   role deleted from `GOVERNANCE_ROLES` without being listed there keeps its privileges and its
   group binding. Retirement does not touch ownership (A9): step 5 takes any `ol_warehouse_<env>_*`
   schema back from a retired group, but a table or other schema someone handed to that group stays
   under its control until the owner is changed by hand.
4. Ensures each role is granted to its group, and to nothing else.
5. Sets each existing `ol_warehouse_<env>_*` schema's owner to group `ol_data_engineer` (A9).
6. Runs A8.
7. Exits non-zero on any API error, so failures reach `WorkloadJobFailed*` and a job that stops
   running trips the staleness rule.

Step 3 is what makes the ConfigMap the source of truth. Without the revoke half, a grant removed
from `GOVERNANCE_LAYER_ACCESS` would stay live forever.

A schema that does not exist yet (the dbt-created `migration`, or a new layer) is skipped with a
warning rather than failing the run. Under Option A, the grant call's `loadSchema` imports it from
Glue on first reference.

## A8: users

A user who has not been added to the metalake is denied everything, even when their groups hold
roles (`JcasbinAuthorizer.java:650-652`). Gravitino has no create-on-first-login option. So the
per-user step does not go away, but it carries no privilege decision.

The reconciler lists every user whose effective roles include any of the six `ol-starrocks-client`
client roles, computes each principal
exactly as D4 does (the `saml_uid` attribute if set, which is what `starrocks_username` is mapped
from, else `username`), and `POST`s any missing ones to `/api/metalakes/ol_data_platform/users`.

Effective, not direct. `GET /clients/{id}/roles/{role}/users` returns direct role mappings only, and
the realm hands these client roles out through composite realm roles: the shared `ol-data-analyst`,
`ol-data-engineer` and so on that also carry the Superset roles, and the StarRocks-only
`ol-starrocks-analyst`, `ol-starrocks-engineer` and so on (`substructure/keycloak/ol_data_platform.py`). Users who
hold a role that way would never be added. Walk the realm's users instead and read each one's
effective client roles from `GET /users/{id}/role-mappings/clients/{client-id}/composite`, which
expands composites and group membership. That is one request per realm user per run; check the
realm's user count before settling on the 15-minute interval. `keycloak_group_sync.py:117` has the direct-only flaw today, which is one more reason not to
share code with it.

Properties that make this sync safe where `keycloak_group_sync.py` is not:

- It fails closed. A user it has not added yet is denied, not over-granted.
- It holds no privileges. Removing someone's Keycloak role revokes their catalog access on their next
  token, whether or not the reconciler has run.
- It does not remove people. A user who lost every role holds nothing through the token. Removing
  them from the metalake would also detach anything they own, so the reconciler reports such users
  and leaves removal to a person. The exception is a stale principal (see below).

Same guard as D4: a principal containing `@` means `saml_uid` was missing and the same person may now
exist under two names. The reconciler refuses to add it and reports it.

Changed 2026-12: `starrocks_username` is now filled from the Keycloak user id for every account,
however it signs in (#7345), and the `saml_uid` attribute is gone (#7360). The reconciler adds each
holder under its user id (`usable_principal` in `reconcile_gravitino_grants.py`), so the `saml_uid`
rule and the `@` guard above describe the original design, not the current one.

The users added under `saml_uid` before that change are stale principals: no token can carry their
names any more, so nothing they own can be reached through them. As its last step each run, the
reconciler removes a metalake user that is not a role holder when its name has the Kerberos uid form
(`KERBEROS_UID_PATTERN`: lowercase, at most 8 characters, no hyphen), it holds no role, and it is not
the id of any realm user. The reconciler admits any id matching `PRINCIPAL_PATTERN`, so that last
check keeps a live user, enabled or not, whose id happens to have the same form. Removal
drops the user's owner relations (`UserMetaService.deleteUser` in Gravitino 1.3.1), leaving those
objects with no owner; the owner pass has already given the environment schemas to the engineering
group. A leftover named by a Keycloak id or a service account, or one holding any role, is still
only reported.

## A9: ownership

Tables created through the Iceberg REST service are owned by their creator
(`IcebergTableHookDispatcher.java:67-97`), and an owner holds full control of the object regardless
of grants. Left alone, that means an engineer who creates a schema through StarRocks owns it
personally, and the ownership leaves with them.

The reconciler sets the owner of every managed schema to group `ol_data_engineer`, which Gravitino
supports. The metalake owner may set the owner of any object (`JcasbinAuthorizer.hasSetOwnerPermission`,
`JcasbinAuthorizer.java:415-445`), so this works even for schemas an engineer created. Table ownership
stays with the creator.

Group ownership carries more than drop and alter. An owner, group owners included, can grant and
revoke privileges on the object and set its owner (`docs/security/access-control.md`, API table). So
every data engineer can grant privileges on every layer schema, and can hand a schema's ownership to
someone else. Their grants on the six managed roles are reverted on the next reconcile, and without
`CREATE_ROLE` they cannot make a role to grant to. Ownership changes are not reverted; step 5
reasserts group ownership each run, so a transfer lasts at most 15 minutes. Both are acceptable for
the engineering role, but they are why that group's membership is the most sensitive one here. Engineers already hold write on the whole catalog,
so creator ownership of a table adds nothing they do not have, but for the other roles it would.
That is one more reason those roles get no `CREATE_TABLE`.

## A10: DENY

Gravitino supports `DENY` with precedence over `ALLOW` at any level. Nothing needs it today.

`DENY` is per privilege and does not cascade between them: denying `SELECT_TABLE` does not stop a
holder of `MODIFY_TABLE` from reading, and denying `MODIFY_TABLE` does not stop a holder of
`SELECT_TABLE` (`docs/security/access-control.md`, "Table Privileges"). `MODIFY_TABLE` includes
reading. An exception meant to hide a table has to deny both. The reconciler should emit them as a
pair. It is
how a future "analysts read `mart` except these tables" is expressed without restructuring roles.
Add it to `GOVERNANCE_LAYER_ACCESS` as an explicit exception list, not as a hand-made grant.

One place it will be wanted: PII. OpenMetadata tags 567 tables `pii.sensitive`
(`docs/plans/iceberg-rest-catalog-evaluation.md`), and nothing enforces on those tags. A reconciler
step that reads those tags and emits table-level `DENY`s for roles without PII clearance would close
that. It is out of scope here and should be filed separately once someone decides who holds PII
clearance.

Don't emit any `DENY` on 1.3.1. apache/gravitino#13605 lets a request through when a deny role's
policies are cleared between its checks, and the fix (#13606) is on main only. Wait for a release
that carries it.

## Behaviour to expect, and to document for users

- A denied `listNamespaces` or `loadTable` is a 403 that names the object and echoes the policy
  expression. Gravitino does not hide the existence of what you cannot read.
- Inside a schema you can reach, listings are filtered to what you may read.
- On 1.3.0 the first request after `jcasbin.cacheExpirationSecs` elapsed could 403 for an
  authorized user (apache/gravitino#12169). 1.3.1, which we run, fixes it. Two related races
  can still drop a role's policies partway through a request: a reload exposing an empty policy
  state (#13363), and policies cleared between the checks of one request by TTL eviction or a
  grant or revoke on that node (#13605). Their fixes (#13364, #13606) are on main only, with no
  branch-1.3 backport as of 2026-10-26. A dropped allow role is a spurious 403 that succeeds on
  retry, which through StarRocks is a failed query. A dropped `DENY` role can let the request
  through (#13605), so `DENY` is not safe to rely on yet (A10).
- Denials audit as `UNKNOWN` with a null object. Alert on status and URI, not on operation.
- Revoking a role does not invalidate an already-vended S3 credential before it expires
  (deployment spec, default 3600s).

## Verification before this is called done

1. In QA, a user holding only `ol_data_analyst` lists the eight analyst layers and not `raw` or any
   dev schema; `loadTable` on a `mart` table is 200 and on a `raw` table is 403.
2. A user holding only `ol_business_analyst` gets 403 on `staging`.
3. A user holding only `ol_researcher` gets 403 on `listNamespaces` (A5 default).
4. Removing a privilege from `GOVERNANCE_LAYER_ACCESS` and redeploying makes it disappear from
   Gravitino after the next reconcile.
5. A grant added by hand through the API is reverted by the next reconcile.
6. The same user's StarRocks `SHOW DATABASES` on the external catalog matches (1), which is what A4
   buys.
7. A new Keycloak user given `ol-starrocks-analyst` (the composite realm role, not the client role
   directly) is denied, then allowed after one reconcile, with no other change.

## What this does not settle

- A5 and A6, above.
- Column-level access. Gravitino has no column grants. Column-level PII would need an engine-side
  layer (StarRocks column masking), not the catalog.
- The FE metadata cache. Catalog authorization is not consulted on cached reads. StarRocks `GRANT`s
  are the query-time filter; this catalog is enforcement on catalog traffic and on storage
  credentials.
