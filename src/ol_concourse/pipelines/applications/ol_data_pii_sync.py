import sys

from ol_concourse.pipelines.applications.ol_dbt_openmetadata_sync import (
    ol_dbt_openmetadata_sync_pipeline,
)
from ol_concourse.pipelines.pipeline_output import pipeline_json_with_user_data

# Writes the PII tags declared on ol-data-platform's dbt sources, and carried
# through each model's compiled SQL, onto the columns of production
# OpenMetadata's tables. The declarations and the SQL both come from the
# production manifest, so a declaration merged today takes effect in the run
# after the next nightly manifest upload; a commit does not trigger a build.
#
# A table OpenMetadata has not catalogued yet is skipped and tagged by a later
# run. A table OpenMetadata refuses to patch is reported and fails the build,
# while the others still sync.
#
# The job's only trigger is the daily time resource, which has no version until
# its first 05:00-06:00 UTC window, so the first build runs in the first window
# after the pipeline is unpaused, not when it is set, and writes to production.
#
# The bot credentials are written to Vault by the open_metadata substructure
# Pulumi stack (secret-concourse/infrastructure/openmetadata_pii_bot), for
# pii-sync-bot.
sync_pipeline = ol_dbt_openmetadata_sync_pipeline(
    watched_dir=None,
    job_name="sync-pii-tags-to-openmetadata",
    task_name="ol-dbt-pii-sync",
    sync_command="""\
uv run --frozen --package ol-dbt-cli ol-dbt pii sync \\
    --service "Starburst Galaxy" \\
    --manifest /tmp/manifest.json \\
    --catalog /tmp/catalog.json
""",
    bot_credentials="openmetadata_pii_bot",
    download_catalog=True,
)

if __name__ == "__main__":
    output = pipeline_json_with_user_data(
        sync_pipeline,
        user_data={
            "description": (
                "Writes the PII tags declared on `ol-data-platform`'s dbt "
                "sources, and propagated through dbt lineage, onto production "
                "OpenMetadata's table columns with `ol-dbt pii sync`, as "
                "pii-sync-bot."
            ),
            "team": "infrastructure",
            "category": "data-platform",
        },
    )
    with open("definition.json", "w") as definition:  # noqa: PTH123
        definition.write(output)
    sys.stdout.write(output)
    sys.stdout.write(
        "\nfly -t <target> set-pipeline -p ol-data-pii-sync -c definition.json\n"
    )
