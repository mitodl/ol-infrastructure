# The lakehouse StarRocksResource's only role (vault_role defaults to admin).
path "database-starrocks/creds/admin" {
  capabilities = ["read"]
}

# Only the two secret-global entries a code location reads: the MIT Learn
# webhook HMAC (delivery and openedx LearnApiClientFactory) and the Mailgun key
# (ol_dlt mailgun source). Both are kv-v2 reads. The rest of secret-global holds
# other applications' credentials.
path "secret-global/data/shared_hmac" {
  capabilities = ["read"]
}
path "secret-global/data/mailgun" {
  capabilities = ["read"]
}
path "secret-operations/sso/dagster" {
  capabilities = ["read"]
}
# Keycloak client-credentials for Opik, read by the ml code location at
# OPIK_KEYCLOAK_VAULT_MOUNT/OPIK_KEYCLOAK_VAULT_PATH: dagster-ml's own client.
path "secret-opik/sdk-dagster-ml" {
  capabilities = ["read"]
}
path "mariadb-xpro/creds/readonly/*" {
  capabilities = ["read"]
}
path "mariadb-xpro/creds/readonly" {
  capabilities = ["read"]
}
path "mariadb-mitx/creds/readonly/*" {
  capabilities = ["read"]
}
path "mariadb-mitx/creds/readonly" {
  capabilities = ["read"]
}
path "mariadb-mitxonline/creds/readonly/*" {
  capabilities = ["read"]
}
path "mariadb-mitxonline/creds/readonly" {
  capabilities = ["read"]
}
path "postgres-dagster/creds/app/*" {
  capabilities = ["read"]
}
path "postgres-dagster/creds/app" {
  capabilities = ["read"]
}
# Read-only credentials for the sql_exporter deployment, which reads the Dagster
# metadata tables directly rather than through PgBouncer. SELECT is all it needs.
path "postgres-dagster/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-dagster/creds/readonly" {
  capabilities = ["read"]
}
# VSO's revoke_on_delete for dagster_db_secret calls sys/leases/revoke, which
# requires an explicit grant beyond the default policy's sys/leases/renew.
# Ref: https://github.com/hashicorp/vault-secrets-operator/blob/main/CHANGELOG.md
# The lakehouse StarRocksResource revokes each database-starrocks admin login
# when the step that took it ends. Those leases run 3 months, so without this
# every connect left a StarRocks user behind until then. Vault doesn't check
# who owns a lease on revoke, so this names only the role the resource uses.
path "sys/leases/revoke" {
  capabilities = ["update"]
  allowed_parameters = {
    "lease_id" = ["postgres-dagster/creds/app/*", "database-starrocks/creds/admin/*"]
  }
}
path "postgres-dagster-data-production/creds/app/*" {
  capabilities = ["read"]
}
path "postgres-dagster-data-production/creds/app" {
  capabilities = ["read"]
}
path "postgresql-micromasters/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgresql-micromasters/creds/readonly" {
  capabilities = ["read"]
}
path "postgres-micromasters/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-micromasters/creds/readonly" {
  capabilities = ["read"]
}
# Keycloak identity tables, ingested by the data_loading dlt pipeline.
path "postgres-keycloak/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-keycloak/creds/readonly" {
  capabilities = ["read"]
}
# Superset metadata database (usage log, assets, users), ingested by the
# data_loading superset_app dlt pipeline for usage monitoring.
path "postgres-superset/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-superset/creds/readonly" {
  capabilities = ["read"]
}
# MITx Online application database, ingested by the data_loading dlt pipeline
# (RFC 12711 step 8). Distinct from mariadb-mitxonline above, which is the
# Open edX MySQL database for the same deployment.
path "postgres-mitxonline/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-mitxonline/creds/readonly" {
  capabilities = ["read"]
}
# xPro application database, ingested by the data_loading dlt pipeline
# (RFC 12711).
path "postgres-xpro/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-xpro/creds/readonly" {
  capabilities = ["read"]
}
# Application databases for upcoming data_loading dlt sources. In production the
# loaders connect to each database's read replica; the dynamic user is created on
# the primary and reaches the replica by physical replication.
path "postgres-mitlearn/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-mitlearn/creds/readonly" {
  capabilities = ["read"]
}
path "postgres-odl-video-service/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-odl-video-service/creds/readonly" {
  capabilities = ["read"]
}
path "postgres-learn-ai/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-learn-ai/creds/readonly" {
  capabilities = ["read"]
}
# OCW Studio's mount carries the environment in its name, and this policy file is
# shared by every Dagster stack, so both environments are listed.
path "postgres-ocw-studio-applications-qa/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-ocw-studio-applications-qa/creds/readonly" {
  capabilities = ["read"]
}
path "postgres-ocw-studio-applications-production/creds/readonly/*" {
  capabilities = ["read"]
}
path "postgres-ocw-studio-applications-production/creds/readonly" {
  capabilities = ["read"]
}
path "secret-data/" {
  capabilities = ["list"]
}
path "secret-data/dagster/*" {
  capabilities = ["read"]
}
path "secret-data/dagster" {
  capabilities = ["read"]
}
path "secret-data/pipelines/*" {
  capabilities = ["read"]
}
path "secret-data/pipelines" {
  capabilities = ["read"]
}
path "secret-data/superset_service_account" {
  capabilities = ["read"]
}
path "secret-data/dagster-http-auth-password" {
  capabilities = ["read"]
}
path "secret-data/dagster-dbt-creds" {
  capabilities = ["read"]
}
path "secret-mitx/mongodb-forum/*" {
  capabilities = ["read"]
}
path "secret-mitx/mongodb-forum" {
  capabilities = ["read"]
}
path "secret-mitxonline/mongodb-forum/*" {
  capabilities = ["read"]
}
path "secret-mitxonline/mongodb-forum" {
  capabilities = ["read"]
}
path "secret-xpro/mongodb-forum/*" {
  capabilities = ["read"]
}
path "secret-xpro/mongodb-forum" {
  capabilities = ["read"]
}
# X-Access-Token for the Tika service, needed by the openedx code location's
# course_document_text asset and the OCW and Canvas dlt sources. This flat path
# is the canonical one: the tika stack writes it from the same `x_access_token`
# SOPS value it inlines as `expected` in the APISIX serverless-pre-function
# guarding both tika-<env>.ol.mit.edu (MIT Learn's) and
# tika-platform-<env>.ol.mit.edu (the platform's, which Dagster calls), so a
# token read here always matches the gateway.
# Do not point a consumer at secret-operations/{production,rc}-apps/tika/
# access-token -- tika_server_policy.hcl still grants those legacy env-scoped
# paths, but applications/tika/__main__.py stopped writing them, so a reader
# there gets a stale token and a 401 from APISIX.
path "secret-operations/tika/access-token" {
  capabilities = ["read"]
}
path "sys/leases/renew" {
  capabilities = ["update"]
}
