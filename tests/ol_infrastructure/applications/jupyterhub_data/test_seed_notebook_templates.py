"""The postStart script that seeds notebook templates into a user's home."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

MODULE_PATH = (
    Path(__file__).parents[4]
    / "src/ol_infrastructure/applications/jupyterhub_data/seed_notebook_templates.py"
)
STARROCKS_TEMPLATE = "engine = warehouse.engine()\n"
GALAXY_TEMPLATE = "conn = trino.dbapi.connect(host=os.environ['TRINO_HOST'])\n"


@pytest.fixture
def seeder() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "seed_notebook_templates", MODULE_PATH
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def templates(tmp_path: Path) -> Path:
    directory = tmp_path / "templates"
    directory.mkdir()
    (directory / "getting_started.py").write_text(STARROCKS_TEMPLATE)
    (directory / "README.md").write_text("Query StarRocks.\n")
    return directory


def test_fresh_home_gets_every_template(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "home" / "notebooks"
    seeder.seed(templates, notebooks)
    assert sorted(p.name for p in notebooks.iterdir()) == [
        "README.md",
        "getting_started.py",
    ]


def test_edited_starrocks_copy_is_kept(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    notebooks.mkdir()
    (notebooks / "getting_started.py").write_text("my own analysis\n")
    seeder.seed(templates, notebooks)
    assert (notebooks / "getting_started.py").read_text() == "my own analysis\n"
    assert not list(notebooks.glob("*.galaxy*"))


def test_galaxy_copy_is_moved_aside(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    notebooks.mkdir()
    (notebooks / "getting_started.py").write_text(GALAXY_TEMPLATE)
    (notebooks / "getting_started.galaxy.py").write_text("an earlier move\n")
    seeder.seed(templates, notebooks)
    assert (notebooks / "getting_started.py").read_text() == STARROCKS_TEMPLATE
    assert (notebooks / "getting_started.galaxy.py").read_text() == "an earlier move\n"
    assert (notebooks / "getting_started.galaxy-2.py").read_text() == GALAXY_TEMPLATE


def test_second_start_changes_nothing(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    notebooks.mkdir()
    (notebooks / "getting_started.py").write_text(GALAXY_TEMPLATE)
    seeder.seed(templates, notebooks)
    seeder.seed(templates, notebooks)
    assert sorted(p.name for p in notebooks.iterdir()) == [
        "README.md",
        "getting_started.galaxy.py",
        "getting_started.py",
    ]


def test_bad_entry_does_not_stop_the_rest(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    (notebooks / "README.md").mkdir(parents=True)
    seeder.seed(templates, notebooks)
    assert (notebooks / "getting_started.py").read_text() == STARROCKS_TEMPLATE
    assert (notebooks / "README.md").is_dir()


def test_dangling_symlink_is_not_written_through(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    notebooks.mkdir()
    target = tmp_path / "shared" / "getting_started.py"
    target.parent.mkdir()
    (notebooks / "getting_started.py").symlink_to(target)
    seeder.seed(templates, notebooks)
    assert not target.exists()
    assert (notebooks / "getting_started.py").is_symlink()


def test_move_aside_skips_a_dangling_symlink_name(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "notebooks"
    notebooks.mkdir()
    (notebooks / "getting_started.py").write_text(GALAXY_TEMPLATE)
    (notebooks / "getting_started.galaxy.py").symlink_to(tmp_path / "gone.py")
    seeder.seed(templates, notebooks)
    assert (notebooks / "getting_started.galaxy.py").is_symlink()
    assert (notebooks / "getting_started.galaxy-2.py").read_text() == GALAXY_TEMPLATE
