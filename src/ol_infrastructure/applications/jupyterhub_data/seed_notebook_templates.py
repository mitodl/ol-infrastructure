"""Keep the image's notebook templates current in a user's home at server start.

Shipped into single-user pods and run from the postStart hook, not imported by
the Pulumi program. The templates in ~/notebooks are managed copies: on every
start each one is made to match the template the image ships, so a template
fix reaches everyone on their next server start, and a template the image no
longer ships is taken away. A copy the user edited is first moved to
``<notebooks>/template-backups/<UTC timestamp>/``, which the file browser
shows, so nothing is lost.

``<notebooks>/.managed-templates.json`` records each name this script placed
and the SHA-256 of what it wrote there. Only those names are managed, so a new
template whose name matches a different notebook the user already has leaves
that notebook alone, and a copy still matching its recorded hash is replaced
without a backup. Where the record is missing or unreadable, the templates
every home got before it existed stand in, with unknown hashes, so any copy of
them that differs is backed up.

The copies stay at ``~/notebooks/<name>``, the paths the image builds the
templates' uv environments at (images/marimo-jupyterlab in ol-data-platform).
"""

import contextlib
import filecmp
import hashlib
import json
import shutil
import sys
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

BACKUP_DIR_NAME = "template-backups"
MANIFEST_NAME = ".managed-templates.json"
# Seeded into every home before the manifest existed: the managed names for a
# home with no readable manifest.
PRE_MANIFEST_TEMPLATES: tuple[str, ...] = ("README.md", "demo.py", "getting_started.py")

# Name -> SHA-256 of the file this script placed, or None when not known.
Manifest = dict[str, str | None]


class Backups:
    """The backup directory for one start, created on first use.

    Its name is the start time; a second start in the same second gets a
    ``-<n>`` suffix rather than sharing the directory, where a rename could
    replace the first start's backup.
    """

    def __init__(self, root: Path, now: datetime) -> None:
        """Name the backup directory for a start at ``now`` under ``root``."""
        self.root = root
        self.stamp = now.strftime("%Y%m%dT%H%M%SZ")
        self.directory: Path | None = None

    def move(self, copy: Path) -> Path:
        """Move ``copy`` into this start's backup directory.

        :param copy: A file in the user's notebook directory.
        :type copy: Path

        :returns: Where the file now is.
        :rtype: Path
        """
        if self.directory is None:
            self.directory = self._create()
        return copy.rename(self.directory / copy.name)

    def keep_if_edited(self, backup: Path, digest: str | None) -> None:
        """Delete ``backup`` if it is what this script placed, else keep it.

        The copy is hashed after it has been moved here, not before: an edit
        saved between a hash of the copy in place and its move would otherwise
        be judged untouched and deleted.

        :param backup: A file this start moved into its backup directory.
        :type backup: Path

        :param digest: The SHA-256 of what this script placed, if known.
        :type digest: str | None
        """
        if sha256(backup) != digest:
            return
        backup.unlink()
        # Tidying up empty backup directories; failing to is harmless and must
        # not stop the new copy being put in place.
        if self.directory is not None and not any(self.directory.iterdir()):
            with contextlib.suppress(OSError):
                self.directory.rmdir()
                self.directory = None
                self.root.rmdir()

    def _create(self) -> Path:
        if self.root.is_symlink():
            msg = f"{self.root} is a symlink; not writing backups through it"
            raise OSError(msg)
        self.root.mkdir(exist_ok=True)
        candidate = self.root / self.stamp
        counter = 2
        while True:
            try:
                candidate.mkdir()
            except FileExistsError:
                candidate = self.root / f"{self.stamp}-{counter}"
                counter += 1
            else:
                return candidate


def seed(templates: Path, notebooks: Path, now: datetime | None = None) -> None:
    """Make the managed copies in ``notebooks`` match ``templates``.

    :param templates: The image's template directory.
    :type templates: Path

    :param notebooks: The user's notebook directory.
    :type notebooks: Path

    :param now: The time that names this start's backup directory.
    :type now: datetime | None
    """
    shipped = {t.name: t for t in sorted(templates.iterdir()) if t.is_file()}
    # An image without templates is a broken build, not a retirement of all of
    # them; acting on it would move every user's copies aside.
    if not shipped:
        sys.stderr.write(f"Not seeding templates: {templates} has none\n")
        return
    if notebooks.is_symlink():
        sys.stderr.write(f"Not seeding templates: {notebooks} is a symlink\n")
        return
    notebooks.mkdir(parents=True, exist_ok=True)
    backups = Backups(notebooks / BACKUP_DIR_NAME, now or datetime.now(tz=UTC))
    manifest = notebooks / MANIFEST_NAME
    recorded = read_manifest(manifest)
    if recorded is None:
        recorded = dict.fromkeys(PRE_MANIFEST_TEMPLATES)
    placed: Manifest = {}
    for name, template in shipped.items():
        try:
            digest = seed_one(template, notebooks / name, backups, recorded)
        except OSError as error:
            sys.stderr.write(f"Not seeding {name}: {error}\n")
            # Still managed, so the next start tries again.
            if name in recorded:
                placed[name] = recorded[name]
        else:
            if digest is not None:
                placed[name] = digest
    placed |= retire_all(notebooks, backups, recorded, shipped.keys())
    write_manifest(manifest, placed)


def retire_all(
    notebooks: Path, backups: Backups, recorded: Manifest, shipped: Iterable[str]
) -> Manifest:
    """Take away the managed copies of templates the image no longer ships.

    :param notebooks: The user's notebook directory.
    :type notebooks: Path

    :param backups: Where this start moves edited copies.
    :type backups: Backups

    :param recorded: The names placed on earlier starts and their hashes.
    :type recorded: Manifest

    :param shipped: The names of the image's templates.
    :type shipped: Iterable[str]

    :returns: The retired names still managed because taking them away failed.
    :rtype: Manifest
    """
    kept: Manifest = {}
    for name in sorted(recorded.keys() - set(shipped)):
        try:
            retire(notebooks / name, backups, recorded[name])
        except OSError as error:
            sys.stderr.write(f"Not removing retired template {name}: {error}\n")
            kept[name] = recorded[name]
    return kept


def seed_one(
    template: Path, copy: Path, backups: Backups, recorded: Manifest
) -> str | None:
    """Make ``copy`` match ``template``, backing up a copy the user edited.

    A symlink at ``copy``, even a dangling one, and anything that isn't a
    regular file are left alone: writing through a symlink could create a file
    on the shared volume, and a directory there is the user's. So is any file
    this script didn't place, even one that matches the template.

    :param template: One file from the image's template directory.
    :type template: Path

    :param copy: Where it goes in the user's notebook directory.
    :type copy: Path

    :param backups: Where this start moves edited copies.
    :type backups: Backups

    :param recorded: The names placed on earlier starts and their hashes.
    :type recorded: Manifest

    :returns: The SHA-256 of the managed copy now at ``copy``, or None when
        ``copy`` isn't managed.
    :rtype: str | None
    """
    if copy.is_symlink():
        return None
    managed = copy.name in recorded
    if copy.exists():
        # A file this script didn't place is the user's, even one identical to
        # the template: managing it would let a later retirement delete it.
        if not copy.is_file() or not managed:
            return None
        # Record the template's hash, not one read back from the copy: an
        # edit saved while this runs would otherwise be recorded as untouched
        # and replaced without a backup on a later start.
        if filecmp.cmp(template, copy, shallow=False):
            return sha256(template)
    # Staged before the copy is moved aside, so a template that can't be read
    # leaves the user's copy where it is.
    staged = stage(template, copy.parent)
    try:
        if copy.exists():
            backups.keep_if_edited(backups.move(copy), recorded[copy.name])
        publish(staged, copy)
    finally:
        staged.unlink(missing_ok=True)
    return sha256(template)


def publish(staged: Path, copy: Path) -> None:
    """Put ``staged`` at ``copy`` unless a file has appeared there.

    A file saved at ``copy`` since the old one was moved aside is left in
    place; it won't match the template hash recorded for it, so the next start
    backs it up.

    :param staged: The new copy, written in full.
    :type staged: Path

    :param copy: Where it goes in the user's notebook directory.
    :type copy: Path
    """
    try:
        # A link, unlike a rename, never replaces an existing file, and the
        # copy appears with all of its content at once.
        copy.hardlink_to(staged)
    except FileExistsError:
        return
    except OSError:
        # A filesystem without hard links: an exclusive create keeps the
        # never-replace guarantee, at the cost of a partly written copy
        # being visible while it is written.
        with (
            contextlib.suppress(FileExistsError),
            staged.open("rb") as source,
            copy.open("xb") as target,
        ):
            shutil.copyfileobj(source, target)


def stage(template: Path, directory: Path) -> Path:
    """Copy ``template`` to a hidden temporary file in ``directory``.

    :param template: One file from the image's template directory.
    :type template: Path

    :param directory: The user's notebook directory.
    :type directory: Path

    :returns: The temporary file, which the caller removes.
    :rtype: Path
    """
    staged: Path | None = None
    try:
        with (
            template.open("rb") as source,
            tempfile.NamedTemporaryFile(
                dir=directory, prefix=f".{template.name}.", delete=False
            ) as handle,
        ):
            staged = Path(handle.name)
            shutil.copyfileobj(source, handle)
    except OSError:
        # Including an error on close, which is when NFS reports a failed write.
        if staged is not None:
            staged.unlink(missing_ok=True)
        raise
    return staged


def retire(copy: Path, backups: Backups, digest: str | None) -> None:
    """Take away a managed copy of a template the image no longer ships.

    :param copy: The copy in the user's notebook directory.
    :type copy: Path

    :param backups: Where this start moves edited copies.
    :type backups: Backups

    :param digest: The SHA-256 of what this script placed there, if known.
    :type digest: str | None
    """
    if copy.is_symlink() or not copy.is_file():
        return
    backups.keep_if_edited(backups.move(copy), digest)


def sha256(path: Path) -> str:
    """Return the hex SHA-256 of the file at ``path``.

    :param path: A regular file.
    :type path: Path

    :returns: Its digest.
    :rtype: str
    """
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def read_manifest(path: Path) -> Manifest | None:
    """Return the template names and hashes recorded at ``path``.

    :param path: The manifest file.
    :type path: Path

    :returns: The names this script placed on earlier starts, each with the
        SHA-256 of what it wrote, or None when the manifest is missing or
        unreadable.
    :rtype: Manifest | None
    """
    try:
        entries = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(entries, dict):
        return None
    return {
        name: digest if isinstance(digest, str) else None
        for name, digest in entries.items()
        if "/" not in name
    }


def write_manifest(path: Path, entries: Manifest) -> None:
    """Record ``entries`` at ``path`` atomically, leaving a symlink there alone.

    :param path: The manifest file.
    :type path: Path

    :param entries: The template names this start manages and their hashes.
    :type entries: Manifest
    """
    if path.is_symlink():
        sys.stderr.write(f"Not recording templates: {path} is a symlink\n")
        return
    written: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, prefix=f"{path.name}.", delete=False
        ) as handle:
            written = Path(handle.name)
            json.dump(entries, handle, sort_keys=True)
        written.replace(path)
    except OSError as error:
        sys.stderr.write(f"Not recording templates: {error}\n")
        if written is not None:
            written.unlink(missing_ok=True)


if __name__ == "__main__":
    seed(Path(sys.argv[1]), Path(sys.argv[2]))
