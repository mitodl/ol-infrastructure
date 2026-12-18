# ol-dbt ci (ol-data-platform) builds a pull request's changed dbt models on CI
# StarRocks as admin, which creates and drops the PR's schemas in
# ol_data_lake_ci.
path "database-starrocks/creds/admin" {
  capabilities = ["read"]
}
