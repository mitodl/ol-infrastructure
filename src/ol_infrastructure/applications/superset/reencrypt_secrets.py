"""Re-encrypt the credentials Superset stores after its SECRET_KEY changes.

Runs in the init job with the new key in SECRET_KEY and the old one in
PREVIOUS_SECRET_KEY. `superset re-encrypt-secrets` can't be used: in 6.1.0 it looks
for encrypted columns in `db.metadata`, which has no tables, so it changes nothing
and still reports success.
"""

import os

from superset.app import create_app

# A Secret synced before Vault has the old key renders it as an empty string.
previous_secret_key = os.environ["PREVIOUS_SECRET_KEY"]
if not previous_secret_key:
    msg = "PREVIOUS_SECRET_KEY is empty"
    raise ValueError(msg)

app = create_app()
with app.app_context():
    from flask_appbuilder import Model
    from superset.utils.encrypt import EncryptedType, SecretsMigrator

    class ModelSecretsMigrator(SecretsMigrator):
        """Find encrypted columns on the metadata Superset's models use."""

        def discover_encrypted_fields(self) -> dict[str, dict[str, EncryptedType]]:
            """Return the encrypted columns of each table that has any."""
            encrypted_fields = {
                table.name: columns
                for table in Model.metadata.tables.values()
                if (
                    columns := {
                        column.name: column.type
                        for column in table.columns
                        if isinstance(column.type, EncryptedType)
                    }
                )
            }
            if "dbs" not in encrypted_fields:
                msg = "Found no encrypted columns on Superset's dbs table"
                raise RuntimeError(msg)
            return encrypted_fields

    ModelSecretsMigrator(previous_secret_key).run()
