"""The postStart script that keeps notebook templates current in a user's home."""

import errno
import importlib.util
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

MODULE_PATH = (
    Path(__file__).parents[4]
    / "src/ol_infrastructure/applications/jupyterhub_data/seed_notebook_templates.py"
)
CURRENT_TEMPLATE = "engine = warehouse.engine()\n"
OLD_TEMPLATE = "conn = trino.dbapi.connect(host=os.environ['TRINO_HOST'])\n"
FIRST_START = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)
SECOND_START = datetime(2026, 12, 5, 9, 30, 0, tzinfo=UTC)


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
    (directory / "getting_started.py").write_text(CURRENT_TEMPLATE)
    (directory / "README.md").write_text("Query StarRocks.\n")
    return directory


@pytest.fixture
def notebooks(tmp_path: Path) -> Path:
    directory = tmp_path / "notebooks"
    directory.mkdir()
    return directory


def _backups(notebooks: Path) -> Path:
    return notebooks / "template-backups"


def _backup(notebooks: Path, start: datetime) -> Path:
    return _backups(notebooks) / start.strftime("%Y%m%dT%H%M%SZ")


def _manifest(notebooks: Path) -> list[str]:
    entries: dict[str, str | None] = json.loads(
        (notebooks / ".managed-templates.json").read_text()
    )
    return sorted(entries)


def test_fresh_home_gets_every_template(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    notebooks = tmp_path / "home" / "notebooks"
    seeder.seed(templates, notebooks, FIRST_START)
    assert sorted(p.name for p in notebooks.iterdir()) == [
        ".managed-templates.json",
        "README.md",
        "getting_started.py",
    ]
    assert _manifest(notebooks) == ["README.md", "getting_started.py"]


def test_changed_template_replaces_a_pre_manifest_copy_and_keeps_it(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / "getting_started.py").write_text(OLD_TEMPLATE)
    seeder.seed(templates, notebooks, FIRST_START)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    backup = _backup(notebooks, FIRST_START)
    assert (backup / "getting_started.py").read_text() == OLD_TEMPLATE
    assert sorted(p.name for p in backup.iterdir()) == ["getting_started.py"]


def test_current_copies_make_no_backup(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    seeder.seed(templates, notebooks, SECOND_START)
    assert not _backups(notebooks).exists()


def test_untouched_copy_of_an_old_template_is_replaced_without_a_backup(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (templates / "getting_started.py").write_text(OLD_TEMPLATE)
    seeder.seed(templates, notebooks, FIRST_START)
    (templates / "getting_started.py").write_text(CURRENT_TEMPLATE)
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    assert not _backups(notebooks).exists()


def test_edited_copy_is_backed_up_when_its_template_changes(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "getting_started.py").write_text("my own analysis\n")
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == "a fixed template\n"
    backup = _backup(notebooks, SECOND_START) / "getting_started.py"
    assert backup.read_text() == "my own analysis\n"


def test_each_start_backs_up_into_its_own_directory(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / "getting_started.py").write_text(OLD_TEMPLATE)
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "getting_started.py").write_text("edited after the update\n")
    seeder.seed(templates, notebooks, SECOND_START)
    first = _backup(notebooks, FIRST_START) / "getting_started.py"
    second = _backup(notebooks, SECOND_START) / "getting_started.py"
    assert first.read_text() == OLD_TEMPLATE
    assert second.read_text() == "edited after the update\n"


def test_two_starts_in_one_second_keep_both_backups(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / "getting_started.py").write_text("v1\n")
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "getting_started.py").write_text("v2\n")
    seeder.seed(templates, notebooks, FIRST_START)
    first = _backup(notebooks, FIRST_START)
    second = first.with_name(f"{first.name}-2")
    assert (first / "getting_started.py").read_text() == "v1\n"
    assert (second / "getting_started.py").read_text() == "v2\n"


def test_new_template_leaves_a_users_notebook_of_that_name_alone(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "queries.py").write_text("mine\n")
    (templates / "queries.py").write_text("a new template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "queries.py").read_text() == "mine\n"
    assert not _backups(notebooks).exists()
    assert "queries.py" not in _manifest(notebooks)


def test_new_template_does_not_take_over_an_identical_notebook(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "queries.py").write_text("a new template\n")
    (templates / "queries.py").write_text("a new template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    (templates / "queries.py").unlink()
    seeder.seed(templates, notebooks, SECOND_START.replace(hour=10))
    assert (notebooks / "queries.py").read_text() == "a new template\n"
    assert "queries.py" not in _manifest(notebooks)


def test_new_template_is_seeded_and_then_managed(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (templates / "queries.py").write_text("a new template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    (templates / "queries.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START.replace(hour=10))
    assert (notebooks / "queries.py").read_text() == "a fixed template\n"
    assert "queries.py" in _manifest(notebooks)


def test_untouched_retired_template_is_removed(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (templates / "README.md").unlink()
    seeder.seed(templates, notebooks, SECOND_START)
    assert not (notebooks / "README.md").exists()
    assert not _backups(notebooks).exists()
    assert _manifest(notebooks) == ["getting_started.py"]


def test_edited_retired_template_is_moved_to_the_backups(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "README.md").write_text("my notes\n")
    (templates / "README.md").unlink()
    seeder.seed(templates, notebooks, SECOND_START)
    assert not (notebooks / "README.md").exists()
    retired = _backup(notebooks, SECOND_START) / "README.md"
    assert retired.read_text() == "my notes\n"


def test_image_without_templates_changes_nothing(
    seeder: ModuleType, templates: Path, notebooks: Path, tmp_path: Path
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "getting_started.py").write_text("my own analysis\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    seeder.seed(empty, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == "my own analysis\n"
    assert (notebooks / "README.md").exists()
    assert not _backups(notebooks).exists()
    assert _manifest(notebooks) == ["README.md", "getting_started.py"]


def test_unreadable_manifest_falls_back_to_the_original_templates(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / ".managed-templates.json").write_text("{not json")
    (notebooks / "getting_started.py").write_text(OLD_TEMPLATE)
    seeder.seed(templates, notebooks, FIRST_START)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    assert _manifest(notebooks) == ["README.md", "getting_started.py"]


def test_other_notebooks_are_left_alone(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / "my_analysis.py").write_text("mine\n")
    seeder.seed(templates, notebooks, FIRST_START)
    assert (notebooks / "my_analysis.py").read_text() == "mine\n"


def test_directory_at_a_template_name_is_left_alone(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / "README.md").mkdir()
    seeder.seed(templates, notebooks, FIRST_START)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    assert (notebooks / "README.md").is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_error_on_one_template_does_not_stop_the_rest(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (templates / "README.md").chmod(0)
    try:
        seeder.seed(templates, notebooks, FIRST_START)
    finally:
        (templates / "README.md").chmod(0o644)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    assert not (notebooks / "README.md").exists()
    assert _manifest(notebooks) == ["README.md", "getting_started.py"]


def test_dangling_symlink_is_not_written_through(
    seeder: ModuleType, templates: Path, notebooks: Path, tmp_path: Path
) -> None:
    target = tmp_path / "shared" / "getting_started.py"
    target.parent.mkdir()
    (notebooks / "getting_started.py").symlink_to(target)
    seeder.seed(templates, notebooks, FIRST_START)
    assert not target.exists()
    assert (notebooks / "getting_started.py").is_symlink()


def test_symlinked_backup_directory_is_not_written_through(
    seeder: ModuleType, templates: Path, notebooks: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "shared"
    elsewhere.mkdir()
    _backups(notebooks).symlink_to(elsewhere)
    (notebooks / "getting_started.py").write_text("my own analysis\n")
    seeder.seed(templates, notebooks, FIRST_START)
    assert list(elsewhere.iterdir()) == []
    assert (notebooks / "getting_started.py").read_text() == "my own analysis\n"
    assert "getting_started.py" in _manifest(notebooks)


def test_symlinked_notebook_directory_is_not_seeded(
    seeder: ModuleType, templates: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "shared"
    elsewhere.mkdir()
    notebooks = tmp_path / "notebooks"
    notebooks.symlink_to(elsewhere)
    seeder.seed(templates, notebooks, FIRST_START)
    assert list(elsewhere.iterdir()) == []


def test_edit_saved_while_seeding_is_backed_up_on_a_later_start(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hardlink_to = Path.hardlink_to

    def link_then_user_saves(self: Path, target: Path) -> None:
        hardlink_to(self, target)
        if self.name == "getting_started.py":
            self.write_text("saved from a stale tab\n")

    monkeypatch.setattr(Path, "hardlink_to", link_then_user_saves)
    seeder.seed(templates, notebooks, FIRST_START)
    monkeypatch.undo()
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    backup = _backup(notebooks, SECOND_START) / "getting_started.py"
    assert backup.read_text() == "saved from a stale tab\n"


def test_failed_manifest_write_leaves_no_temporary_file(
    seeder: ModuleType, templates: Path, notebooks: Path
) -> None:
    (notebooks / ".managed-templates.json").mkdir()
    seeder.seed(templates, notebooks, FIRST_START)
    assert sorted(p.name for p in notebooks.iterdir()) == [
        ".managed-templates.json",
        "README.md",
        "getting_started.py",
    ]


def test_edit_saved_while_an_untouched_copy_is_replaced_is_backed_up(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    move = seeder.Backups.move

    def user_saves_then_move(self: Any, copy: Path) -> Path:
        copy.write_text("saved as the server started\n")
        return move(self, copy)

    monkeypatch.setattr(seeder.Backups, "move", user_saves_then_move)
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    backup = _backup(notebooks, SECOND_START) / "getting_started.py"
    assert backup.read_text() == "saved as the server started\n"
    assert (notebooks / "getting_started.py").read_text() == "a fixed template\n"


def test_unreadable_template_leaves_the_users_copy_in_place(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (notebooks / "getting_started.py").write_text("my own analysis\n")
    (templates / "getting_started.py").write_text("a fixed template\n")

    def unreadable(template: Path, _directory: Path) -> Path:
        raise PermissionError(template)

    monkeypatch.setattr(seeder, "stage", unreadable)
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == "my own analysis\n"
    assert not _backups(notebooks).exists()


def test_file_saved_after_the_move_is_not_overwritten(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    keep_if_edited = seeder.Backups.keep_if_edited

    def keep_then_user_saves(self: Any, backup: Path, digest: str | None) -> None:
        keep_if_edited(self, backup, digest)
        (notebooks / "getting_started.py").write_text("saved after the move\n")

    monkeypatch.setattr(seeder.Backups, "keep_if_edited", keep_then_user_saves)
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    monkeypatch.undo()
    assert (notebooks / "getting_started.py").read_text() == "saved after the move\n"
    seeder.seed(templates, notebooks, SECOND_START.replace(hour=10))
    backup = _backup(notebooks, SECOND_START.replace(hour=10)) / "getting_started.py"
    assert backup.read_text() == "saved after the move\n"
    assert not [p for p in notebooks.iterdir() if p.name.startswith(".getting")]


def test_filesystem_without_hard_links_still_gets_the_template(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_hard_links(_self: Path, _target: Path) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(Path, "hardlink_to", no_hard_links)
    seeder.seed(templates, notebooks, FIRST_START)
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == "a fixed template\n"
    assert not [p for p in notebooks.iterdir() if p.name.startswith(".getting")]


def test_failed_backup_cleanup_still_replaces_the_copy(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)

    def refuse(_self: Path) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(Path, "rmdir", refuse)
    (templates / "getting_started.py").write_text("a fixed template\n")
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == "a fixed template\n"


def test_failed_staging_leaves_no_temporary_file(
    seeder: ModuleType,
    templates: Path,
    notebooks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeder.seed(templates, notebooks, FIRST_START)
    (templates / "getting_started.py").write_text("a fixed template\n")

    def disk_full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(seeder.shutil, "copyfileobj", disk_full)
    seeder.seed(templates, notebooks, SECOND_START)
    assert (notebooks / "getting_started.py").read_text() == CURRENT_TEMPLATE
    assert not [p for p in notebooks.iterdir() if p.name.startswith(".getting")]
