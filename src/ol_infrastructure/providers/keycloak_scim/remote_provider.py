"""Pulumi dynamic provider for scim-for-keycloak remote SCIM providers.

The scim-for-keycloak enterprise plugin stores its outbound provisioning targets
in its own JPA tables, not in Keycloak's component model, so pulumi_keycloak
cannot manage them. They are only reachable through the plugin's SCIM admin
backend at ``/realms/master/scim/admin/backend/scim/v2/RemoteScimProviderConfig``.

Since plugin 4.x the backend accepts client_credentials tokens from a master
realm service account that holds the ``master-realm`` client role
``scim-admin``. Earlier releases only accepted ``admin-cli`` and
``security-admin-console`` tokens.

Requests go to the backend under the master realm, whatever realm the provider
belongs to. The plugin verifies the token in its issuer realm but then looks up
the token's client in the realm from the URL, and the service account client
only exists in master, so ``/realms/olapps/...`` returns 401. The list endpoint
under master returns providers from every realm the caller holds
``<realm>-realm`` ``scim-admin`` on.

Writes are read-modify-write: the live resource is fetched and only the
declared attributes are overlaid before the PUT. A SCIM PUT replaces the whole
resource, so sending the declared attributes alone would reset everything else
(filters, truststore, attribute mappings) to plugin defaults.
"""

from typing import Any, Literal

import pulumi
import requests
from pulumi import dynamic
from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel

from ol_infrastructure.providers.http import raise_for_status_with_body

SCIM_REMOTE_PROVIDER_SCHEMA = (
    "urn:goldfish:params:scim:schemas:core:2.0:ScimRemoteProvider"
)
SCIM_SCHEMA_ATTRIBUTE_SCHEMA = (
    "urn:goldfish:params:scim:schemas:core:2.0:KeycloakResourceSchemaAttribute"
)
SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
# Write-only commands on a provider PUT. Both replace the provider's schema
# configuration, so they are never copied from a live resource into a write.
CONFIGURATION_COMMANDS = ("useDefaultScimConfiguration", "reloadConfiguration")
# What read() reports for user_attributes when the provider has no User schema.
NO_USER_SCHEMA = "no User schema"
SCIM_CONTENT_TYPE = "application/scim+json"
REQUEST_TIMEOUT_SECONDS = 30
ADMIN_REALM = "master"
LIST_PAGE_SIZE = 100


class ScimAuthentication(BaseModel):
    """One entry of a remote provider's ``authenticationList``."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    authentication_type: str
    api_key_header_name: str | None = None
    authentication_token: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    token_endpoint: str | None = None
    scope: str | None = None


class ScimUserAttribute(BaseModel):
    """A custom attribute on the provider's User schema.

    The plugin sends a Keycloak user attribute to the target only when the
    provider's User schema has an attribute for it; the RFC 7643 default schema
    has none of ours. ``custom_attribute_name`` is the Keycloak user attribute
    it reads, ``name`` the SCIM attribute it sends (e.g. ``fullName``, which
    mitol-django-scim targets read for the user's name).
    """

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    name: str
    type: Literal["string", "integer", "boolean", "decimal", "dateTime"]
    custom_attribute_name: str


class ScimRemoteProviderSpec(BaseModel):
    """Declared attributes of a remote SCIM provider.

    Attributes left as ``None`` are not managed and keep their live value.
    Field names map to the plugin schema by camelCase alias
    (``retry_interval_in_seconds`` -> ``retryIntervalInSeconds``). Unknown keys
    are rejected so a misspelled attribute cannot be silently dropped.
    """

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    realm: str
    name: str
    base_url: str
    enabled: bool
    request_timeout: int | None = None
    connection_timeout: int | None = None
    socket_timeout: int | None = None
    hostname_verifier_on: bool | None = None
    max_patch_operations: int | None = None
    send_local_id_in_request: bool | None = None
    send_external_id_as_id_in_request: bool | None = None
    use_lower_case_in_filter_comparators: bool | None = None
    replay_on_failure: bool | None = None
    retry_interval_in_seconds: int | None = None
    retry_max_attempts: int | None = None
    # What the plugin believes the target supports, and so what it sends: with
    # patch_supported false it issues PUTs instead of PATCHes. Only the
    # reloadConfiguration command reads the target's /ServiceProviderConfig
    # (and overwrites these); loading the default configuration resets them to
    # RFC defaults. A provider created without them is less capable than the
    # live ones, which were configured through its admin console.
    filter_supported: bool | None = None
    filter_max_results: int | None = None
    sort_supported: bool | None = None
    patch_supported: bool | None = None
    change_password_supported: bool | None = None
    bulk_supported: bool | None = None
    bulk_max_operations: int | None = None
    bulk_max_payload_size: int | None = None
    etag_supported: bool | None = None
    authentication_list: list[ScimAuthentication] | None = None
    # None leaves the provider's schema configuration unmanaged. A list (empty
    # included) has Pulumi configure it: the default resource types when it has
    # none, then the listed attributes created or corrected, and any other
    # custom-mapped attribute deleted. RFC schema attributes are left alone.
    user_attributes: list[ScimUserAttribute] | None = None

    @field_validator("base_url")
    @classmethod
    def base_url_is_scim_root(cls, base_url: str) -> str:
        if not base_url.rstrip("/").endswith("/scim/v2"):
            msg = f"base_url must end with /scim/v2, got {base_url}"
            raise ValueError(msg)
        return base_url.rstrip("/")

    def to_scim(self) -> dict[str, Any]:
        """Render the non-credential attributes as a SCIM resource fragment.

        The plugin binds a provider to a realm only through ``assignedRealm`` in
        the request body; the realm in the URL is ignored, and an unbound
        provider is never loaded for provisioning.
        """
        return {
            **self.model_dump(
                by_alias=True,
                exclude_none=True,
                exclude={"realm", "authentication_list", "user_attributes"},
            ),
            "assignedRealm": {"realmName": self.realm},
        }

    def user_attributes_to_scim(self) -> list[dict[str, Any]] | None:
        """Render the declared User-schema attributes."""
        if self.user_attributes is None:
            return None
        return [
            attribute.model_dump(by_alias=True) for attribute in self.user_attributes
        ]

    def authentication_to_scim(self) -> list[dict[str, Any]] | None:
        """Render ``authenticationList``, which carries credentials."""
        if self.authentication_list is None:
            return None
        return [
            entry.model_dump(by_alias=True, exclude_none=True)
            for entry in self.authentication_list
        ]


def _session(props: dict[str, Any]) -> requests.Session:
    # TLS verification is left to requests, which means the ambient trust store
    # and REQUESTS_CA_BUNDLE. Deliberately not a resource input: refresh and
    # delete call read()/delete() with the props recorded in state, so a trust
    # setting carried as an input is the stale one on exactly the paths that
    # need it, and on the first run after it was introduced it is absent
    # entirely. local-dev points the variable at a bundle holding the mkcert
    # root; see local-dev/scripts/write-ca-bundle.sh.
    token_response = requests.post(
        f"{props['keycloak_url']}/realms/{ADMIN_REALM}/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": props["client_id"],
            "client_secret": props["client_secret"],
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    token_response.raise_for_status()
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token_response.json()['access_token']}",
            "Accept": SCIM_CONTENT_TYPE,
            "Content-Type": SCIM_CONTENT_TYPE,
        }
    )
    return session


def _backend(props: dict[str, Any], resource: str) -> str:
    return (
        f"{props['keycloak_url']}/realms/{ADMIN_REALM}"
        f"/scim/admin/backend/scim/v2/{resource}"
    )


def _endpoint(props: dict[str, Any]) -> str:
    return _backend(props, "RemoteScimProviderConfig")


def _list(
    session: requests.Session,
    props: dict[str, Any],
    resource: str,
    query: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read every page of a backend listing.

    The backend pages in no stable order unless asked to sort, so plain
    startIndex paging can return a resource twice and another never (QA's
    schema attributes came back as 263 rows, 198 distinct). A listing that
    can exceed one page passes a sortBy in query, and a listing read in more
    than one page fails loudly on a repeated id.
    """
    resources: list[dict[str, Any]] = []
    total_results = 1
    while len(resources) < total_results:
        params: dict[str, str | int] = {
            **(query or {}),
            "count": LIST_PAGE_SIZE,
            "startIndex": len(resources) + 1,
        }
        response = session.get(
            _backend(props, resource),
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        raise_for_status_with_body(response)
        page = response.json()
        page_resources = page.get("Resources", [])
        if not page_resources:
            break
        resources.extend(page_resources)
        total_results = page["totalResults"]
    # Only a listing read in more than one page can repeat a row. A single page
    # may hold resources without an id (an unsaved service provider config).
    ids = [item["id"] for item in resources] if total_results > LIST_PAGE_SIZE else []
    if len(set(ids)) != len(ids):
        msg = (
            f"{resource} paging returned {len(ids)} rows but only "
            f"{len(set(ids))} distinct ids; the listing needs a stable sortBy"
        )
        raise RuntimeError(msg)
    return resources


def _schema_attributes(
    session: requests.Session, props: dict[str, Any], schema_id: str
) -> list[dict[str, Any]]:
    """List one schema's attributes, filtered and sorted by the backend."""
    return _list(
        session,
        props,
        "KeycloakResourceSchemaAttributes",
        {"filter": f'schemaId eq "{schema_id}"', "sortBy": "name"},
    )


def _restore_ints(value: Any) -> Any:
    """Turn integral floats back into ints.

    Dynamic provider inputs cross the engine as a protobuf ``Struct``, which
    only has doubles, so ``300`` arrives as ``300.0``. The plugin rejects a
    float for its integer attributes (e.g. ``retryIntervalInSeconds``), and the
    spec declares no float attributes.
    """
    if isinstance(value, dict):
        return {key: _restore_ints(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_restore_ints(entry) for entry in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _declared(props: dict[str, Any]) -> dict[str, Any]:
    declared = dict(props["spec"])
    if props["authentication"] is not None:
        declared["authenticationList"] = props["authentication"]
    return _restore_ints(declared)


def _find_by_name(
    session: requests.Session, props: dict[str, Any]
) -> dict[str, Any] | None:
    # The list endpoint returns providers from every realm the caller is
    # authorized for, and names are not unique, so match on realm as well.
    name = props["spec"]["name"]
    matches = [
        resource
        for resource in _list(session, props, "RemoteScimProviderConfig")
        if resource["name"] == name
        and (resource.get("assignedRealm") or {}).get("realmName") == props["realm"]
    ]
    if len(matches) > 1:
        msg = (
            f"{len(matches)} remote SCIM providers in realm {props['realm']} "
            f"are named {name!r}"
        )
        raise RuntimeError(msg)
    return matches[0] if matches else None


def _get(
    session: requests.Session, props: dict[str, Any], id_: str
) -> requests.Response:
    return session.get(f"{_endpoint(props)}/{id_}", timeout=REQUEST_TIMEOUT_SECONDS)


def _overlay(live: Any, declared: Any) -> Any:
    if isinstance(live, dict) and isinstance(declared, dict):
        return {
            **live,
            **{key: _overlay(live.get(key), value) for key, value in declared.items()},
        }
    if isinstance(live, list) and isinstance(declared, list):
        return [
            _overlay(live[index] if index < len(live) else None, value)
            for index, value in enumerate(declared)
        ]
    return declared


def _project(live: Any, declared: Any) -> Any:
    """Reduce a live resource to the shape of the declared attributes.

    Unmanaged (``None``) values stay unmanaged rather than pulling live values
    (and credentials) into state. Declared keys missing from the live resource
    are omitted, and list lengths follow the live side, so both show as drift.
    """
    if declared is None:
        return None
    if isinstance(live, dict) and isinstance(declared, dict):
        return {
            key: _project(live[key], value)
            for key, value in declared.items()
            if key in live
        }
    if isinstance(live, list) and isinstance(declared, list):
        return [
            _project(entry, declared[index]) if index < len(declared) else entry
            for index, entry in enumerate(live)
        ]
    return live


def _put(
    session: requests.Session,
    props: dict[str, Any],
    live: dict[str, Any],
    commands: dict[str, bool] | None = None,
) -> dict[str, Any]:
    body = _overlay(
        {
            key: value
            for key, value in live.items()
            if key not in ("meta", *CONFIGURATION_COMMANDS)
        },
        _declared(props),
    )
    # Replace rather than merge: the plugin prefers realmId over realmName, so
    # a merged live realmId would win over the declared realm.
    body["assignedRealm"] = props["spec"]["assignedRealm"]
    body["schemas"] = [SCIM_REMOTE_PROVIDER_SCHEMA]
    response = session.put(
        f"{_endpoint(props)}/{live['id']}",
        json={**body, **(commands or {})},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    raise_for_status_with_body(response)
    return response.json()


def _provider_schemas(
    session: requests.Session, props: dict[str, Any], provider_id: str
) -> list[dict[str, Any]]:
    return [
        schema
        for schema in _list(session, props, "KeycloakResourceSchemas")
        if schema.get("scimRemoteProviderId") == provider_id
    ]


def _user_schema(schemas: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (schema for schema in schemas if schema["schemaId"] == SCIM_USER_SCHEMA),
        None,
    )


def _live_user_attributes(
    session: requests.Session, props: dict[str, Any], provider_id: str
) -> list[dict[str, Any]] | str:
    """Read the provider's custom mappings in the shape user_attributes declares.

    Declared names come first in declared order and any other live mapping
    after, sorted, so an unchanged schema compares equal to the declaration.
    A provider with no User schema reads as NO_USER_SCHEMA, which never equals
    a declared list, so a refresh schedules the repair.
    """
    schema = _user_schema(_provider_schemas(session, props, provider_id))
    if schema is None:
        return NO_USER_SCHEMA
    live = {
        attribute["name"]: {
            "name": attribute["name"],
            "type": attribute["type"],
            "customAttributeName": attribute["customAttributeName"],
        }
        for attribute in _schema_attributes(session, props, schema["id"])
        if attribute["schemaId"] == schema["id"]
        and not attribute.get("parentAttribute")
        and attribute.get("customAttributeName")
    }
    # A refresh that found no User schema left NO_USER_SCHEMA in state, which
    # is what a later refresh is handed, so it has no declared order to follow.
    declared = props["user_attributes"]
    order = (
        [attribute["name"] for attribute in declared]
        if isinstance(declared, list)
        else []
    )
    names = [name for name in order if name in live]
    names += sorted(name for name in live if name not in order)
    return [live[name] for name in names]


def _configure(
    session: requests.Session,
    props: dict[str, Any],
    provider: dict[str, Any],
    *,
    created: bool,
) -> None:
    """Make a provider that declares user_attributes able to provision.

    A provider created through the admin backend has no schemas or resource
    types, and the plugin skips one without them ("no resource-assignments for
    this provider"), so nothing is provisioned. PUTting
    useDefaultScimConfiguration loads the RFC 7643 /Users and /Groups types
    (the command is ignored on POST). reloadConfiguration would import the
    target's own ResourceTypes instead, but mitol-django-scim advertises them
    as /scim/v2/Users, which the plugin appends to base_url a second time.

    Loading defaults deletes the provider's schema configuration and resets
    its capability flags, so it runs only when the provider has no schemas at
    all (nothing to lose), and the declared attributes are put back after.
    That covers a provider this resource just created and one left behind by
    a create that failed after its POST.

    Observed on plugin 4.1.5: configuration written to a provider the plugin
    has already loaded (and skipped for having no resource types) was not used
    until Keycloak restarted, while a provider created and configured in one
    apply was. Repairing a provider that already existed therefore logs a
    warning to restart Keycloak.

    It also runs only for a provider that declares user_attributes (an empty
    list counts). A provider whose schema was set up in the admin console and
    is not declared here stays as inert as it was if Pulumi recreates it, rather
    than getting a default schema that may not match what the target expects.
    """
    declared = props.get("user_attributes")
    if declared is None:
        return
    schemas = _provider_schemas(session, props, provider["id"])
    if not schemas:
        loaded = _put(session, props, provider, {"useDefaultScimConfiguration": True})
        _put(session, props, loaded)
        schemas = _provider_schemas(session, props, provider["id"])
        if not created:
            pulumi.log.warn(
                f"Remote SCIM provider {props['spec']['name']!r} had no schemas "
                "and was given the default configuration. Restart Keycloak: the "
                "scim-for-keycloak plugin keeps skipping a provider it already "
                "loaded until it reloads its configuration."
            )
    user_schema = _user_schema(schemas)
    if user_schema is None:
        msg = (
            f"Remote SCIM provider {props['spec']['name']!r} has schemas but no "
            "User schema; fix it in the SCIM admin console"
        )
        raise RuntimeError(msg)
    _ensure_user_attributes(session, props, user_schema, declared)


def _ensure_user_attributes(
    session: requests.Session,
    props: dict[str, Any],
    schema: dict[str, Any],
    declared: list[dict[str, Any]],
) -> None:
    """Make the User schema's custom attributes exactly the declared ones.

    Declared attributes are created or corrected. A live top-level attribute
    with a customAttributeName that is not declared is deleted: those are the
    mappings added in the admin console, so the declared list is the whole set
    of custom mappings. Attributes from the RFC schema carry no
    customAttributeName and are left alone.
    """
    live = {
        attribute["name"]: attribute
        for attribute in _schema_attributes(session, props, schema["id"])
        if attribute["schemaId"] == schema["id"]
        and not attribute.get("parentAttribute")
    }
    declared_names = {attribute["name"] for attribute in declared}
    for name, attribute in live.items():
        if attribute.get("customAttributeName") and name not in declared_names:
            response = session.delete(
                f"{_backend(props, 'KeycloakResourceSchemaAttributes')}"
                f"/{attribute['id']}",
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            raise_for_status_with_body(response)
    for attribute in declared:
        existing = live.get(attribute["name"])
        if existing is None:
            response = session.post(
                _backend(props, "KeycloakResourceSchemaAttributes"),
                json={
                    "schemas": [SCIM_SCHEMA_ATTRIBUTE_SCHEMA],
                    "schemaId": schema["id"],
                    "mutability": "readWrite",
                    "returned": "default",
                    "uniqueness": "none",
                    "multiValued": False,
                    "required": False,
                    "caseExact": False,
                    **attribute,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        elif any(existing.get(key) != value for key, value in attribute.items()):
            response = session.put(
                f"{_backend(props, 'KeycloakResourceSchemaAttributes')}"
                f"/{existing['id']}",
                json={
                    **{key: value for key, value in existing.items() if key != "meta"},
                    "schemas": [SCIM_SCHEMA_ATTRIBUTE_SCHEMA],
                    **attribute,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        else:
            continue
        raise_for_status_with_body(response)


class ScimRemoteProviderProvider(dynamic.ResourceProvider):
    """CRUD for one scim-for-keycloak remote SCIM provider."""

    def create(self, props: dict[str, Any]) -> dynamic.CreateResult:
        session = _session(props)
        existing = _find_by_name(session, props)
        if existing:
            # Adopt providers that were configured by hand in the admin UI.
            pulumi.log.info(
                f"Adopting existing remote SCIM provider {existing['name']!r} "
                f"({existing['id']}) in realm {props['realm']}"
            )
            created = _put(session, props, existing)
        else:
            response = session.post(
                _endpoint(props),
                json={"schemas": [SCIM_REMOTE_PROVIDER_SCHEMA], **_declared(props)},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            raise_for_status_with_body(response)
            created = response.json()
        _configure(session, props, created, created=existing is None)
        return dynamic.CreateResult(id_=created["id"], outs=props)

    def read(self, id_: str, props: dict[str, Any]) -> dynamic.ReadResult:
        session = _session(props)
        response = _get(session, props, id_)
        if response.status_code == requests.codes.not_found:
            # An empty id tells the engine the resource is gone, so a provider
            # deleted in the admin UI drops out of state on refresh.
            return dynamic.ReadResult(id_="", outs={})
        raise_for_status_with_body(response)
        live = response.json()
        outs = {
            **props,
            "spec": _project(live, props["spec"]),
            "authentication": _project(
                live.get("authenticationList"), props["authentication"]
            ),
        }
        # Only a declared schema is read back; an undeclared one stays unmanaged.
        if props.get("user_attributes") is not None:
            outs["user_attributes"] = _live_user_attributes(session, props, id_)
        return dynamic.ReadResult(id_=id_, outs=outs)

    def diff(
        self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]
    ) -> dynamic.DiffResult:
        # realm is part of the resource name, so a realm change is already a
        # new resource; keycloak_url is only the connection endpoint.
        changed = [
            key
            for key in (
                "keycloak_url",
                "client_id",
                "client_secret",
                "spec",
                "authentication",
                "user_attributes",
            )
            if _olds.get(key) != _news.get(key)
        ]
        return dynamic.DiffResult(changes=bool(changed))

    def update(
        self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]
    ) -> dynamic.UpdateResult:
        session = _session(_news)
        response = _get(session, _news, _id)
        raise_for_status_with_body(response)
        _configure(session, _news, _put(session, _news, response.json()), created=False)
        return dynamic.UpdateResult(outs=_news)

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        session = _session(_props)
        response = session.delete(
            f"{_endpoint(_props)}/{_id}", timeout=REQUEST_TIMEOUT_SECONDS
        )
        if response.status_code == requests.codes.not_found:
            return
        raise_for_status_with_body(response)


class ScimRemoteProvider(dynamic.Resource):
    """A remote SCIM provider (outbound provisioning target) in a Keycloak realm.

    Only ``authenticationList`` is marked secret, so changes to the other
    attributes stay readable in ``pulumi preview``.

    :param name: Pulumi resource name.
    :param keycloak_url: Keycloak base URL. Must match KC_HOSTNAME because the
        admin backend runs with ``scim-admin-url-check=no-context-path``.
    :param client_id: Master realm client whose service account holds
        ``master-realm`` ``scim-admin``.
    :param client_secret: Secret for ``client_id``.
    :param spec: Declared attributes of the remote provider.
    :param opts: Resource options.
    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        keycloak_url: pulumi.Input[str],
        client_id: pulumi.Input[str],
        client_secret: pulumi.Input[str],
        spec: ScimRemoteProviderSpec,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            ScimRemoteProviderProvider(),
            name,
            {
                "keycloak_url": keycloak_url,
                "realm": spec.realm,
                "client_id": client_id,
                "client_secret": pulumi.Output.secret(client_secret),
                "spec": spec.to_scim(),
                "authentication": pulumi.Output.secret(spec.authentication_to_scim()),
                "user_attributes": spec.user_attributes_to_scim(),
            },
            pulumi.ResourceOptions.merge(
                opts,
                pulumi.ResourceOptions(
                    additional_secret_outputs=["client_secret", "authentication"]
                ),
            ),
        )
