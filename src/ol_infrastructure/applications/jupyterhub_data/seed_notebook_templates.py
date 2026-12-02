"""Seed the image's notebook templates into a user's home at server start.

Shipped into single-user pods and run from the postStart hook, not imported by
the Pulumi program. Home is a persistent EFS volume, so a template already
there is the user's and is never overwritten; a missing one is copied in.

The one exception is a copy from the Starburst Galaxy era. The templates were
rewritten for StarRocks, and an old copy still connects through Trino, which
stops working when Galaxy is retired. A copy that mentions Trino while the
shipped template doesn't is renamed to ``<name>.galaxy<suffix>`` (kept, so any
edits survive) and the current template is copied in its place.
"""

import shutil
import sys
from pathlib import Path

GALAXY_MARKER = "trino"


def mentions_galaxy(path: Path) -> bool:
    """Return whether ``path`` is a template written against Galaxy.

    :param path: A template file.
    :type path: Path

    :returns: True if the file mentions Trino.

    :rtype: bool
    """
    return GALAXY_MARKER in path.read_text(errors="replace").lower()


def free_galaxy_name(path: Path) -> Path:
    """Return an unused ``<name>.galaxy[-N]<suffix>`` path next to ``path``.

    :param path: The file being moved aside.
    :type path: Path

    :returns: A path that does not exist yet.

    :rtype: Path
    """
    candidate = path.with_name(f"{path.stem}.galaxy{path.suffix}")
    counter = 2
    # exists() is False for a dangling symlink, and rename() would replace it.
    while candidate.exists() or candidate.is_symlink():
        candidate = path.with_name(f"{path.stem}.galaxy-{counter}{path.suffix}")
        counter += 1
    return candidate


def seed(templates: Path, notebooks: Path) -> None:
    """Copy each template in ``templates`` into ``notebooks``.

    :param templates: The image's template directory.
    :type templates: Path

    :param notebooks: The user's notebook directory.
    :type notebooks: Path
    """
    notebooks.mkdir(parents=True, exist_ok=True)
    for template in sorted(templates.iterdir()):
        if not template.is_file():
            continue
        try:
            seed_one(template, notebooks / template.name)
        except OSError as error:
            sys.stderr.write(f"Not seeding {template.name}: {error}\n")


def seed_one(template: Path, copy: Path) -> None:
    """Copy ``template`` to ``copy`` unless the user already has one.

    A symlink at ``copy``, even a dangling one, counts as the user's: writing
    through it could create a file on the shared volume.

    :param template: One file from the image's template directory.
    :type template: Path

    :param copy: Where it goes in the user's notebook directory.
    :type copy: Path
    """
    if copy.is_symlink():
        return
    if copy.exists():
        if not copy.is_file() or not mentions_galaxy(copy) or mentions_galaxy(template):
            return
        copy.rename(free_galaxy_name(copy))
    shutil.copyfile(template, copy)


if __name__ == "__main__":
    seed(Path(sys.argv[1]), Path(sys.argv[2]))
