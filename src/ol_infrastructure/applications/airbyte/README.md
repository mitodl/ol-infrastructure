## Built-in auth

Airbyte's own auth guards the API host. The stack config holds the instance
admin credentials as encrypted Pulumi config, under the keys
`instance_admin_client_id`, `instance_admin_client_secret`,
`instance_admin_password` and `jwt_signature_secret`. The stack writes them to the `airbyte-auth-config`
Secret, and the bootloader copies them into `airbyte-auth-secrets` on each Helm
install or upgrade. The pods read them only at start, so after changing one,
restart every Airbyte Deployment.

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
