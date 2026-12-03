#!/usr/bin/env python3
"""Sync Keycloak StarRocks client role memberships into a Kubernetes ConfigMap.

The ConfigMap is consumed by StarRocks' file-based group provider.
Format: one line per non-empty role — "role_name:user1,user2,...", where each
user is the holder's saml_uid (the starrocks_username claim).

Required environment variables:
  KEYCLOAK_ISSUER_URL    - Keycloak realm issuer URL
                           e.g. https://sso.ol.mit.edu/realms/ol-data-platform
  KEYCLOAK_CLIENT_ID     - OAuth2 client ID (ol-starrocks-client)
  KEYCLOAK_CLIENT_SECRET - OAuth2 client secret

The ol-starrocks-client service account holds view-realm and view-users on the
realm-management client (see substructure/keycloak/ol_data_platform.py), so
its client credentials are sufficient to enumerate role memberships, provided
the token request asks for the optional kc-admin-api scope (Keycloak 26.8.2
rejects admin API tokens without it).

Two ways to write the ConfigMap:
  default        kubectl apply, from the Pulumi runner (the bootstrap run).
  --in-cluster   GET and PATCH through the Kubernetes API with the pod's
                 ServiceAccount token, from the starrocks-group-sync CronJob.
                 The ConfigMap must already exist (the applications stack
                 creates it). With --changed-file, the file is created only
                 when the content changed, so the next step knows whether to
                 wait for kubelet to project the new file into the FE pods.

Writing the ConfigMap does not change what StarRocks resolves: the FE reads the
file only when the group provider is created or altered. The CronJob follows
this script with ALTER GROUP PROVIDER (see group_sync_job.py).
"""

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_GOVERNANCE_ROLES: tuple[str, ...] = (
    "ol_business_analyst",
    "ol_commerce_operations",
    "ol_data_analyst",
    "ol_data_engineer",
    "ol_instructor",
    "ol_learner_support",
    "ol_platform_admin",
    "ol_researcher",
)


_PAGE_SIZE = 100
ADMIN_API_SCOPE = "kc-admin-api"
# groups.txt is "role:user1,user2" per line, so a principal carrying ":", "," or
# a newline would corrupt the file or smuggle in a group entry.
_PRINCIPAL_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
_GROUP_FILE_KEY = "groups.txt"
_SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _api_get(url: str, headers: dict[str, str]) -> Any:
    """GET url and return the parsed JSON body; exit on HTTP or connection error."""
    req = urllib.request.Request(url, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        sys.exit(f"Keycloak API error {exc.code} for {url}: {exc.read().decode()}")
    except urllib.error.URLError as exc:
        sys.exit(f"Keycloak API unreachable at {url}: {exc.reason}")


def _api_get_all(url: str, headers: dict[str, str]) -> list[Any]:
    """GET a paginated Keycloak collection, following first/max until exhausted.

    The Keycloak Admin API caps role-membership endpoints at max=100 by default,
    so a role with more than 100 members would otherwise be silently truncated.
    """
    results: list[Any] = []
    first = 0
    sep = "&" if "?" in url else "?"
    while True:
        page = _api_get(f"{url}{sep}first={first}&max={_PAGE_SIZE}", headers)
        if not page:
            break
        results.extend(page)
        if len(page) < _PAGE_SIZE:
            break
        first += _PAGE_SIZE
    return results


def effective_role_members(
    admin_base: str, client_uuid: str, headers: dict[str, str]
) -> dict[str, set[str]]:
    """Map each governance role to the saml_uid of every user who holds it.

    GET /clients/{id}/roles/{role}/users returns direct mappings only, and the
    realm hands these roles out through composite realm roles (the shared ol-*
    roles, and ol-starrocks-*), so that endpoint misses nearly everyone. Reading
    each user's effective client role mappings covers composites and group
    membership.

    The value written is saml_uid because both security integrations set
    principal_field=starrocks_username, which Keycloak fills from saml_uid.
    Writing any other form (e.g. the Keycloak username, an email) makes the
    group provider return no groups, and permitted_groups then refuses login.

    :param admin_base: Keycloak admin API base URL for the realm.
    :param client_uuid: Internal id of the ol-starrocks-client client.
    :param headers: Authorization headers for the admin API.
    :returns: Governance role name to the set of saml_uid values holding it.
    :rtype: dict[str, set[str]]
    """
    members: dict[str, set[str]] = {role: set() for role in _GOVERNANCE_ROLES}
    users = _api_get_all(f"{admin_base}/users?briefRepresentation=false", headers)
    enabled = 0
    with_client_role = 0
    holders = 0
    skipped = 0
    for user in users:
        if not user["enabled"]:
            continue
        enabled += 1
        mapped = _api_get(
            f"{admin_base}/users/{user['id']}/role-mappings/clients/"
            f"{client_uuid}/composite",
            headers,
        )
        with_client_role += bool(mapped)
        granted = {role["name"] for role in mapped} & members.keys()
        if not granted:
            continue
        holders += 1
        saml_uid = (user.get("attributes", {}).get("saml_uid") or [""])[0]
        if not _PRINCIPAL_PATTERN.fullmatch(saml_uid):
            sys.stderr.write(
                f"Skipping {user['username']}: holds {sorted(granted)} but saml_uid "
                f"{saml_uid!r} is missing or not a valid StarRocks principal\n"
            )
            skipped += 1
            continue
        for role in granted:
            members[role].add(saml_uid)
    # The admin API omits attributes the realm's user profile doesn't expose, while
    # protocol mappers still read them. If every holder lacks saml_uid, that is the
    # likely cause, and writing an empty file would silently deny every OIDC login.
    if holders and not any(members.values()):
        sys.exit(
            f"{holders} users hold governance roles but none has a usable saml_uid; "
            "check the realm's unmanagedAttributePolicy before writing an empty file"
        )
    # An empty file is a legitimate result (nobody holds a role yet), and it is also
    # what an admin API that returns no users looks like. The counts separate those.
    # They cannot separate "nobody was assigned a role" from "role mappings came back
    # empty", since both are a 200 with [].
    sys.stdout.write(
        f"Scanned {len(users)} users ({enabled} enabled): {with_client_role} hold an "
        f"ol-starrocks-client role, {holders} hold a governance role "
        f"({skipped} skipped); "
        + ", ".join(f"{role}={len(uids)}" for role, uids in members.items())
        + "\n"
    )
    return members


def render_group_file(members: dict[str, set[str]]) -> str:
    """Render groups.txt from the role membership map.

    :param members: Governance role name to the saml_uid values holding it.
    :returns: One "role:uid1,uid2" line per role with at least one holder.
    :rtype: str
    """
    return "\n".join(
        f"{role}:{','.join(sorted(members[role]))}"
        for role in _GOVERNANCE_ROLES
        if members[role]
    )


def _refuse_to_empty(
    namespace: str, configmap: str, current: str, group_file: str
) -> None:
    """Exit rather than replace a populated group file with an empty one.

    The CronJob's reload makes an empty file live within one run, and an empty
    file refuses every OIDC login. Keycloak returning no role mappings looks the
    same as nobody holding a role, so fail and alert rather than guess. To empty
    the file on purpose, clear the ConfigMap's data by hand.
    """
    if current and not group_file:
        sys.exit(
            f"Refusing to replace the non-empty {_GROUP_FILE_KEY} in "
            f"{namespace}/{configmap} with an empty one: Keycloak returned no "
            "governance role holders"
        )


def _kubectl(args: list[str], stdin: bytes | None = None) -> str:
    """Run kubectl and return its stdout; exit on a non-zero status."""
    result = subprocess.run(  # noqa: S603
        ["kubectl", *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(
            f"kubectl {args[0]} failed (exit {result.returncode}):\n"
            f"{result.stderr.decode()}"
        )
    return result.stdout.decode()


def write_configmap_kubectl(namespace: str, configmap: str, group_file: str) -> None:
    """Apply the group file to the ConfigMap with kubectl, from the Pulumi runner.

    A changed sync script re-runs this on existing stacks, not only fresh ones,
    so it refuses an empty write over a populated file as the CronJob does. A
    ConfigMap that is missing or has no group file yet is written either way.

    :param namespace: Namespace of the ConfigMap.
    :param configmap: ConfigMap name.
    :param group_file: The rendered groups.txt.
    """
    if not group_file:
        existing = _kubectl(
            [
                "get",
                "configmap",
                configmap,
                f"--namespace={namespace}",
                "--ignore-not-found",
                "--output=json",
            ]
        )
        current = (
            (json.loads(existing).get("data") or {}).get(_GROUP_FILE_KEY, "")
            if existing.strip()
            else ""
        )
        _refuse_to_empty(namespace, configmap, current, group_file)
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": configmap, "namespace": namespace},
        "data": {_GROUP_FILE_KEY: group_file},
    }
    applied = _kubectl(
        ["apply", "--validate=false", "-f", "-"], json.dumps(manifest).encode()
    )
    sys.stdout.write(applied.strip() + "\n")


def _k8s_request(
    method: str, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Call the in-cluster Kubernetes API with the pod's ServiceAccount token.

    :param method: HTTP method.
    :param path: API path, starting with /api.
    :param body: JSON merge patch to send, for PATCH.
    :returns: The parsed response body.
    :rtype: dict[str, Any]
    """
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = os.environ["KUBERNETES_SERVICE_PORT"]
    url = f"https://{host}:{port}{path}"
    token = (_SERVICE_ACCOUNT_DIR / "token").read_text().strip()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/merge-patch+json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    context = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT_DIR / "ca.crt"))
    try:
        with urllib.request.urlopen(req, context=context) as resp:  # noqa: S310
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        sys.exit(
            f"Kubernetes API error {exc.code} for {method} {path}: "
            f"{exc.read().decode()}"
        )
    except urllib.error.URLError as exc:
        sys.exit(f"Kubernetes API unreachable at {url}: {exc.reason}")


def write_configmap_in_cluster(namespace: str, configmap: str, group_file: str) -> bool:
    """Patch the group file into an existing ConfigMap if its content differs.

    :param namespace: Namespace of the ConfigMap.
    :param configmap: ConfigMap name.
    :param group_file: The rendered groups.txt.
    :returns: Whether the ConfigMap was changed.
    :rtype: bool
    """
    path = f"/api/v1/namespaces/{namespace}/configmaps/{configmap}"
    current = (_k8s_request("GET", path).get("data") or {}).get(_GROUP_FILE_KEY, "")
    if current == group_file:
        sys.stdout.write(f"ConfigMap {namespace}/{configmap} is already current\n")
        return False
    _refuse_to_empty(namespace, configmap, current, group_file)
    _k8s_request("PATCH", path, {"data": {_GROUP_FILE_KEY: group_file}})
    sys.stdout.write(f"Updated ConfigMap {namespace}/{configmap}\n")
    return True


def _fetch_admin_token(issuer: str, client_id: str, client_secret: str) -> str:
    """Get a client_credentials token that Keycloak's Admin REST API will accept.

    Keycloak 26.8.2 answers 401 to admin API calls unless the token carries the
    built-in kc-admin-api scope. ol-starrocks-client also signs users in, so the
    scope is optional on the client and only issued when requested here.

    :param issuer: Keycloak realm issuer URL.
    :param client_id: OAuth2 client ID.
    :param client_secret: OAuth2 client secret.
    :returns: The access token.
    :rtype: str
    """
    token_body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": ADMIN_API_SCOPE,
        }
    ).encode()
    try:
        with urllib.request.urlopen(  # noqa: S310
            urllib.request.Request(  # noqa: S310
                f"{issuer}/protocol/openid-connect/token",
                data=token_body,
                method="POST",
            )
        ) as resp:
            return json.loads(resp.read())["access_token"]
    except urllib.error.HTTPError as exc:
        sys.exit(f"Token request failed: {exc.code} {exc.read().decode()}")
    except urllib.error.URLError as exc:
        sys.exit(f"Keycloak token endpoint unreachable at {issuer}: {exc.reason}")


def main() -> None:
    """Fetch Keycloak role memberships and apply them to a Kubernetes ConfigMap."""
    parser = argparse.ArgumentParser(
        description="Sync Keycloak role memberships to a StarRocks group file ConfigMap"
    )
    parser.add_argument("--namespace", default="starrocks")
    parser.add_argument("--configmap", required=True, help="ConfigMap name to write")
    parser.add_argument(
        "--in-cluster",
        action="store_true",
        help="Write through the Kubernetes API with the pod's ServiceAccount token",
    )
    parser.add_argument(
        "--changed-file",
        type=Path,
        help="With --in-cluster, create this file when the ConfigMap changed",
    )
    args = parser.parse_args()
    if args.changed_file and not args.in_cluster:
        parser.error("--changed-file requires --in-cluster")

    issuer = os.environ["KEYCLOAK_ISSUER_URL"].rstrip("/")
    client_id = os.environ["KEYCLOAK_CLIENT_ID"]
    client_secret = os.environ["KEYCLOAK_CLIENT_SECRET"]

    base_url, _, realm_path = issuer.partition("/realms/")
    realm = realm_path.rstrip("/")
    admin_base = f"{base_url}/admin/realms/{realm}"

    access_token = _fetch_admin_token(issuer, client_id, client_secret)

    headers = {"Authorization": f"Bearer {access_token}"}

    clients = _api_get(f"{admin_base}/clients?clientId=ol-starrocks-client", headers)
    if not clients:
        sys.exit("ol-starrocks-client not found in Keycloak realm")
    client_uuid = clients[0]["id"]

    group_file = render_group_file(
        effective_role_members(admin_base, client_uuid, headers)
    )

    if not args.in_cluster:
        write_configmap_kubectl(args.namespace, args.configmap, group_file)
        return
    changed = write_configmap_in_cluster(args.namespace, args.configmap, group_file)
    if changed and args.changed_file:
        args.changed_file.touch()


if __name__ == "__main__":
    main()
