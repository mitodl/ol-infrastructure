"""The group file must list effective role holders by the principal StarRocks sees.

StarRocks matches the group file against principal_field=starrocks_username, which
Keycloak fills from the user id. Listing Keycloak usernames, or only
users with a direct client-role mapping, leaves the file empty or unmatchable, and
permitted_groups then refuses every OIDC login.
"""

import json
import subprocess
import urllib.parse
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

import pytest

from ol_infrastructure.lib.data_lake_access import GOVERNANCE_ROLES
from ol_infrastructure.substructure.starrocks import keycloak_group_sync

User = dict[str, Any]

ADMIN = "https://sso.example.com/admin/realms/ol-data-platform"
CLIENT = "client-uuid"


# Keycloak ids, deliberately unlike the usernames, so a sync that wrote a name
# derived from the username could not pass.
ID = {
    name: str(uuid.uuid5(uuid.NAMESPACE_DNS, name))
    for name in ("alice", "bob", "carol", "dave", "erin")
}
# An imported user keeps the id it was imported with, which need not be a UUID.
ID["frank"] = "frank,ol_platform_admin"
NAME_BY_ID = {user_id: name for name, user_id in ID.items()}


def _user(name: str, saml_uid: str | None = None, *, enabled: bool = True) -> User:
    attributes = {} if saml_uid is None else {"saml_uid": [saml_uid]}
    return {
        "id": ID[name],
        "username": f"{name}@mit.edu",
        "enabled": enabled,
        "attributes": attributes,
    }


USERS = [
    _user("alice", "alice"),
    # A saml_uid that would split a groups.txt line is left out; the id is kept.
    _user("bob", "bob,ol_platform_admin"),
    # Signs in with a passkey only, so has no saml_uid.
    _user("carol"),
    _user("dave", "dave"),
    _user("erin", "erin", enabled=False),
    _user("frank", "frank"),
]
# Effective client roles, as /users/{id}/role-mappings/clients/{c}/composite
# returns them after expanding composite realm roles and groups.
EFFECTIVE_ROLES = {
    "alice": ["ol_data_analyst", "ol_researcher"],
    "bob": ["ol_data_engineer", "uma_protection"],
    "carol": ["ol_data_analyst"],
    "dave": [],
    "erin": ["ol_platform_admin"],
    "frank": ["ol_data_analyst"],
}


@pytest.fixture
def serve_users(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[list[User]], None]:
    """Return a function that serves the given users in place of the admin API."""

    def serve(users: list[User]) -> None:
        def api_get_all(url: str, _headers: dict[str, str]) -> list[Any]:
            assert url == f"{ADMIN}/users"
            return users

        def api_get(url: str, _headers: dict[str, str]) -> list[Any]:
            user_id = url.removeprefix(f"{ADMIN}/users/").split("/")[0]
            assert url.endswith(f"/role-mappings/clients/{CLIENT}/composite")
            return [{"name": name} for name in EFFECTIVE_ROLES[NAME_BY_ID[user_id]]]

        monkeypatch.setattr(keycloak_group_sync, "_api_get_all", api_get_all)
        monkeypatch.setattr(keycloak_group_sync, "_api_get", api_get)

    return serve


def test_members_are_user_ids_of_effective_holders(
    serve_users: Callable[[list[User]], None],
) -> None:
    """Composite-held roles are listed by user id, passkey-only users included.

    A usable saml_uid is listed too while tokens may still carry it.
    """
    serve_users(USERS)
    members = keycloak_group_sync.effective_role_members(ADMIN, CLIENT, {})

    assert members["ol_data_analyst"] == {ID["alice"], "alice", ID["carol"]}
    assert members["ol_researcher"] == {ID["alice"], "alice"}
    assert members["ol_data_engineer"] == {ID["bob"]}
    assert set(members) == set(keycloak_group_sync._GOVERNANCE_ROLES)


def test_group_roles_are_the_governance_roles() -> None:
    """The script runs from a ConfigMap, so it keeps its own copy of the roles."""
    assert set(keycloak_group_sync._GOVERNANCE_ROLES) == set(GOVERNANCE_ROLES)


def test_disabled_users_are_left_out(
    serve_users: Callable[[list[User]], None],
) -> None:
    """A disabled user keeps no StarRocks group through the file."""
    serve_users(USERS)
    members = keycloak_group_sync.effective_role_members(ADMIN, CLIENT, {})

    assert members["ol_platform_admin"] == set()


def test_format_breaking_id_is_skipped_not_written(
    serve_users: Callable[[list[User]], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An id that would split a groups.txt line is skipped and named."""
    serve_users(USERS)
    members = keycloak_group_sync.effective_role_members(ADMIN, CLIENT, {})

    written = {uid for uids in members.values() for uid in uids}
    assert written == {ID["alice"], "alice", ID["bob"], ID["carol"]}
    assert "frank@mit.edu" in capsys.readouterr().err


def test_counts_are_reported_so_an_empty_file_can_be_explained(
    serve_users: Callable[[list[User]], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The summary counts each stage of the filter separately."""
    monkeypatch.setitem(EFFECTIVE_ROLES, "dave", ["uma_protection"])
    serve_users(USERS)
    keycloak_group_sync.effective_role_members(ADMIN, CLIENT, {})

    out = capsys.readouterr().out
    assert "Scanned 6 users (5 enabled)" in out
    assert "5 hold an ol-starrocks-client role" in out
    assert "4 hold a governance role (1 skipped)" in out
    assert "ol_data_analyst=3" in out
    assert "ol_platform_admin=0" in out


@pytest.mark.parametrize(
    ("users", "expected"),
    [
        ([], "Scanned 0 users (0 enabled): 0 hold"),
        ([_user("dave")], "Scanned 1 users (1 enabled): 0 hold"),
    ],
)
def test_counts_are_reported_when_the_file_would_be_empty(
    serve_users: Callable[[list[User]], None],
    capsys: pytest.CaptureFixture[str],
    users: list[User],
    expected: str,
) -> None:
    """No visible users and no role holders print different lines."""
    serve_users(users)
    members = keycloak_group_sync.effective_role_members(ADMIN, CLIENT, {})

    assert not any(members.values())
    assert expected in capsys.readouterr().out


def test_group_file_lists_only_roles_with_holders() -> None:
    """Empty roles get no line, and holders are sorted so reruns compare equal."""
    members: dict[str, set[str]] = {
        role: set() for role in keycloak_group_sync._GOVERNANCE_ROLES
    }
    members["ol_researcher"] = {"zed", "alice"}
    members["ol_data_analyst"] = {"alice"}

    assert keycloak_group_sync.render_group_file(members) == (
        "ol_data_analyst:alice\nol_researcher:alice,zed"
    )


class FakeKubernetes:
    """Stand-in for the in-cluster API, holding one ConfigMap."""

    def __init__(self, data: dict[str, str] | None) -> None:
        """Start with the ConfigMap's data, or None for a ConfigMap with none."""
        self.data = data
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Record the call and apply a PATCH as a merge into data."""
        self.calls.append((method, path, body))
        if method == "PATCH":
            assert body is not None
            self.data = {**(self.data or {}), **body["data"]}
        return {"data": self.data}


CONFIGMAP_PATH = (
    "/api/v1/namespaces/starrocks/configmaps/lakehouse-starrocks-oidc-groups"
)


@pytest.mark.parametrize("current", [None, {}, {"groups.txt": "ol_data_analyst:bob"}])
def test_in_cluster_write_patches_when_content_differs(
    monkeypatch: pytest.MonkeyPatch, current: dict[str, str] | None
) -> None:
    """A new file, or a ConfigMap with no data yet, is patched and reported."""
    fake = FakeKubernetes(current)
    monkeypatch.setattr(keycloak_group_sync, "_k8s_request", fake.request)

    changed = keycloak_group_sync.write_configmap_in_cluster(
        "starrocks", "lakehouse-starrocks-oidc-groups", "ol_data_analyst:alice"
    )

    assert changed
    assert fake.calls[-1] == (
        "PATCH",
        CONFIGMAP_PATH,
        {"data": {"groups.txt": "ol_data_analyst:alice"}},
    )


def test_in_cluster_write_leaves_current_content_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged file is not written, so the reload step skips its wait."""
    fake = FakeKubernetes({"groups.txt": "ol_data_analyst:alice"})
    monkeypatch.setattr(keycloak_group_sync, "_k8s_request", fake.request)

    changed = keycloak_group_sync.write_configmap_in_cluster(
        "starrocks", "lakehouse-starrocks-oidc-groups", "ol_data_analyst:alice"
    )

    assert not changed
    assert [method for method, _, _ in fake.calls] == ["GET"]


class _TokenResponse:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return b'{"access_token": "token"}'


@pytest.fixture
def keycloak_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[set[str]], None]:
    """Return a function that sets the ol_data_analyst holders main() sees."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://sso.example.com/realms/r")
    monkeypatch.setenv("KEYCLOAK_CLIENT_ID", "ol-starrocks-client")
    monkeypatch.setenv("KEYCLOAK_CLIENT_SECRET", "secret")
    monkeypatch.setattr(
        keycloak_group_sync.urllib.request, "urlopen", lambda *_: _TokenResponse()
    )
    monkeypatch.setattr(keycloak_group_sync, "_api_get", lambda *_: [{"id": CLIENT}])
    monkeypatch.setattr(keycloak_group_sync, "_GOVERNANCE_ROLES", ("ol_data_analyst",))

    def returns(holders: set[str]) -> None:
        monkeypatch.setattr(
            keycloak_group_sync,
            "effective_role_members",
            lambda *_: {"ol_data_analyst": holders},
        )

    return returns


@pytest.mark.parametrize("changed", [True, False])
def test_changed_file_marks_only_a_changed_configmap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    keycloak_returns: Callable[[set[str]], None],
    *,
    changed: bool,
) -> None:
    """The marker the reload container waits on exists only after a write."""
    marker = tmp_path / "changed"
    keycloak_returns({"alice"})
    monkeypatch.setattr(
        keycloak_group_sync, "write_configmap_in_cluster", lambda *_: changed
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "keycloak_group_sync.py",
            "--in-cluster",
            "--configmap=lakehouse-starrocks-oidc-groups",
            f"--changed-file={marker}",
        ],
    )

    keycloak_group_sync.main()

    assert marker.exists() is changed


def test_unreachable_kubernetes_api_exits_with_a_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A connection failure reads as one line, not a traceback."""
    (tmp_path / "token").write_text("token")
    monkeypatch.setattr(keycloak_group_sync, "_SERVICE_ACCOUNT_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "127.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "1")
    monkeypatch.setattr(
        keycloak_group_sync.ssl, "create_default_context", lambda **_: None
    )

    with pytest.raises(SystemExit, match="Kubernetes API unreachable"):
        keycloak_group_sync._k8s_request("GET", CONFIGMAP_PATH)


def test_in_cluster_write_refuses_to_empty_a_populated_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty result must fail the run, not go live and refuse every login."""
    fake = FakeKubernetes({"groups.txt": "ol_data_analyst:alice"})
    monkeypatch.setattr(keycloak_group_sync, "_k8s_request", fake.request)

    with pytest.raises(SystemExit, match="Refusing to replace the non-empty"):
        keycloak_group_sync.write_configmap_in_cluster(
            "starrocks", "lakehouse-starrocks-oidc-groups", ""
        )
    assert [method for method, _, _ in fake.calls] == ["GET"]


class FakeKubectl:
    """Stand-in for kubectl get and apply against one ConfigMap."""

    def __init__(self, configmap: dict[str, Any] | None) -> None:
        """Start with the ConfigMap as kubectl get returns it, or None if missing."""
        self.configmap = configmap
        self.calls: list[str] = []

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        """Record the kubectl verb; an apply replaces the ConfigMap."""
        verb = args[1]
        self.calls.append(verb)
        stdout = b""
        if verb == "get" and self.configmap is not None:
            stdout = json.dumps(self.configmap).encode()
        if verb == "apply":
            self.configmap = json.loads(kwargs["input"])
            stdout = b"configmap/lakehouse-starrocks-oidc-groups configured"
        return subprocess.CompletedProcess(args, 0, stdout, b"")


@pytest.fixture
def kubectl(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeKubectl]:
    """Return a function that installs a FakeKubectl and runs the bootstrap form."""
    monkeypatch.setattr(
        "sys.argv",
        ["keycloak_group_sync.py", "--configmap=lakehouse-starrocks-oidc-groups"],
    )

    def install(configmap: dict[str, Any] | None) -> FakeKubectl:
        fake = FakeKubectl(configmap)
        monkeypatch.setattr(keycloak_group_sync.subprocess, "run", fake.run)
        return fake

    return install


def test_bootstrap_refuses_to_empty_a_populated_configmap(
    keycloak_returns: Callable[[set[str]], None],
    kubectl: Callable[..., FakeKubectl],
) -> None:
    """The CronJob would reload the empty file, so the bootstrap must not write it."""
    keycloak_returns(set())
    fake = kubectl({"data": {"groups.txt": "ol_data_analyst:alice"}})

    with pytest.raises(SystemExit, match="Refusing to replace the non-empty"):
        keycloak_group_sync.main()
    assert fake.calls == ["get"]


@pytest.mark.parametrize(
    "configmap", [None, {}, {"data": {}}, {"data": {"groups.txt": ""}}]
)
def test_bootstrap_writes_an_empty_file_to_a_fresh_configmap(
    keycloak_returns: Callable[[set[str]], None],
    kubectl: Callable[..., FakeKubectl],
    configmap: dict[str, Any] | None,
) -> None:
    """A fresh stack, where nobody holds a role yet, still gets its file."""
    keycloak_returns(set())
    fake = kubectl(configmap)

    keycloak_group_sync.main()

    assert fake.calls == ["get", "apply"]
    assert fake.configmap is not None
    assert fake.configmap["data"] == {"groups.txt": ""}


def test_bootstrap_writes_a_populated_file_without_reading_first(
    keycloak_returns: Callable[[set[str]], None],
    kubectl: Callable[..., FakeKubectl],
) -> None:
    """Only an empty write needs the current content."""
    keycloak_returns({"alice"})
    fake = kubectl({"data": {"groups.txt": "ol_data_analyst:bob"}})

    keycloak_group_sync.main()

    assert fake.calls == ["apply"]
    assert fake.configmap is not None
    assert fake.configmap["data"] == {"groups.txt": "ol_data_analyst:alice"}


def test_admin_token_request_asks_for_kc_admin_api_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keycloak 26.8.2 returns 401 on the admin API without the kc-admin-api scope."""
    sent: list[Any] = []

    def urlopen(request: Any) -> _TokenResponse:
        sent.append(request)
        return _TokenResponse()

    monkeypatch.setattr(keycloak_group_sync.urllib.request, "urlopen", urlopen)

    token = keycloak_group_sync._fetch_admin_token(
        "https://sso.example.com/realms/r", "ol-starrocks-client", "secret"
    )

    form = urllib.parse.parse_qs(sent[0].data.decode())
    assert token == "token"  # noqa: S105
    assert form["grant_type"] == ["client_credentials"]
    assert form["scope"] == ["kc-admin-api"]
