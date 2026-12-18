"""The postStart script that merges platform defaults into a user's marimo config."""

import importlib.util
import json
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

MODULE_PATH = (
    Path(__file__).parents[4]
    / "src/ol_infrastructure/applications/jupyterhub_data/marimo_ai_defaults.py"
)
SERVER = {"command": "ol-notebook", "args": ["openmetadata-mcp"]}


def _defaults(model: str, server: dict[str, Any] = SERVER) -> dict[str, Any]:
    return {
        "ai": {"models": {"chat_model": model, "custom_models": [model]}},
        "mcp": {"mcpServers": {"openmetadata": server}},
    }


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    path = tmp_path / ".config/marimo/marimo.toml"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def seed(config: Path, tmp_path: Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Run the script with some defaults and return the config it leaves."""
    spec = importlib.util.spec_from_file_location("marimo_ai_defaults", MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(defaults: dict[str, Any]) -> dict[str, Any]:
        defaults_path = tmp_path / "defaults.json"
        defaults_path.write_text(json.dumps(defaults))
        module.main(defaults_path)
        return tomllib.loads(config.read_text())

    return run


@pytest.mark.parametrize(
    "existing",
    [
        "",
        "[mcp]\npresets = []\n",
        "[mcp]\nmcpServers = {}\n",
        "mcp = {}\n",
        "[mcp.mcpServers]\n",
    ],
)
def test_a_user_without_the_server_gets_it(
    config: Path, seed: Callable[..., dict[str, Any]], existing: str
) -> None:
    config.write_text(existing)
    seeded = seed(_defaults("bedrock/a"))
    assert seeded["mcp"]["mcpServers"] == {"openmetadata": SERVER}
    assert seeded["ai"]["models"]["chat_model"] == "bedrock/a"


@pytest.mark.parametrize(
    "own",
    [
        'url = "https://example.com/mcp"\nheaders = { X = "1" }\n',
        'command = "uvx"\nargs = ["mine"]\n',
    ],
)
def test_a_server_the_user_wrote_under_the_same_name_is_left_alone(
    config: Path, seed: Callable[..., dict[str, Any]], own: str
) -> None:
    config.write_text(f"[mcp.mcpServers.openmetadata]\n{own}")
    assert seed(_defaults("bedrock/a"))["mcp"]["mcpServers"] == {
        "openmetadata": tomllib.loads(own)
    }


def test_the_users_other_servers_are_kept(
    config: Path, seed: Callable[..., dict[str, Any]]
) -> None:
    config.write_text('[mcp.mcpServers.docs]\nurl = "https://example.com/mcp"\n')
    assert seed(_defaults("bedrock/a"))["mcp"]["mcpServers"] == {
        "docs": {"url": "https://example.com/mcp"},
        "openmetadata": SERVER,
    }


def test_an_untouched_server_follows_a_changed_default(
    seed: Callable[..., dict[str, Any]],
) -> None:
    seed(_defaults("bedrock/a"))
    moved = {"command": "ol-notebook", "args": ["openmetadata-mcp", "--new"]}
    assert (
        seed(_defaults("bedrock/a", moved))["mcp"]["mcpServers"]["openmetadata"]
        == moved
    )


def test_a_server_the_user_disabled_or_deleted_stays_that_way(
    config: Path, seed: Callable[..., dict[str, Any]]
) -> None:
    seed(_defaults("bedrock/a"))
    seeded = config.read_text()

    config.write_text(
        seeded.replace(
            'command = "ol-notebook"', 'command = "ol-notebook"\ndisabled = true'
        )
    )
    servers = seed(_defaults("bedrock/b"))["mcp"]["mcpServers"]
    assert servers["openmetadata"] == {**SERVER, "disabled": True}

    config.write_text(seeded[: seeded.index("[mcp")])
    after = seed(_defaults("bedrock/c"))
    assert "openmetadata" not in after.get("mcp", {}).get("mcpServers", {})


def test_a_model_is_seeded_when_the_ai_tables_are_out_of_order(
    config: Path, seed: Callable[..., dict[str, Any]]
) -> None:
    config.write_text(
        '[ai]\nmax_tokens = 1\n\n[display]\ntheme = "dark"\n\n'
        '[ai.open_ai]\nbase_url = "https://example.com"\n'
    )
    assert seed(_defaults("bedrock/a")) == {
        **_defaults("bedrock/a"),
        "ai": {
            "max_tokens": 1,
            "open_ai": {"base_url": "https://example.com"},
            **_defaults("bedrock/a")["ai"],
        },
        "display": {"theme": "dark"},
    }


@pytest.mark.parametrize(
    "existing",
    [
        'mcp.presets = ["context7"]\ndisplay.theme = "dark"\n\n[ai.models]\n',
        '[mcp]\nmcpServers.docs.url = "https://example.com/mcp"\n',
    ],
)
def test_a_config_tomlkit_would_damage_is_left_alone(
    config: Path, seed: Callable[..., dict[str, Any]], existing: str
) -> None:
    config.write_text(existing)
    with pytest.raises(ValueError, match="without damaging it"):
        seed(_defaults("bedrock/a"))
    assert config.read_text() == existing
    assert [path.name for path in config.parent.iterdir()] == [config.name]
