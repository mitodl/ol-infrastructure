## Built-in auth

Airbyte's own auth guards the API host. The stack config holds the instance
admin credentials as encrypted Pulumi config, under the keys
`instance_admin_client_id`, `instance_admin_client_secret`,
`instance_admin_password` and `jwt_signature_secret`. The stack writes them to the `airbyte-auth-config`
Secret, and the bootloader copies them into `airbyte-auth-secrets` on each Helm
install or upgrade. A hash of the values sits on the bootloader pod's
annotations, so changing one changes the release and the bootloader runs again.
The other pods read the values only at start, so after that apply, restart
every Airbyte Deployment (`kubectl -n airbyte rollout restart deployment`).

The dataplane credentials in `airbyte-auth-secrets` are not among these values.
The bootloader keeps them for as long as they match a service account in the
database.

The web UI asks for the instance admin password after the OIDC login. The
email is the default organization's email, set when the instance was first
configured.

## Secret Layout

```
secret-airbyte/dagster-api-client :
{
  "client_id": "",
  "client_secret": ""
}
```

## Descriptions

- `dagster-api-client`: The instance admin client credential, written by this
  stack for Dagster to read. Community edition has no other API application.
