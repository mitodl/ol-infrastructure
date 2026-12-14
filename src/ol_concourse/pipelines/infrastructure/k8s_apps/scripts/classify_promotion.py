"""Turn a Production preview into the release issue the gate waits on.

Runs in the QA job after it previews Production. One issue carries one
approval for everything the Production deploy would change: the app commits
(when a release is waiting) and the infrastructure diff (when there is one).

    new release? | Production diff | issue
    yes          | non-empty       | ``Release <app> <version>``: checklist + diff
    yes          | empty           | ``Release <app> <version>``: checklist only
    no           | non-empty       | ``Release <app> infrastructure @ <live>``: diff
    no           | empty           | none: ``skip`` is written and the put posts nothing

The title keeps the ``Release <app>`` prefix so the release gate, which
matches on it, still sees every row.

A release is new when the latest cut version is not the one Production is
running. What Production is running comes from the release resource's
``production_version`` and ``production_state``, and this refuses to decide
when the state is ``unknown``: guessing would either open an issue for a
release that is already live or hide one that is not. ``none`` (Production has
never had a successful deployment) is a first release.

A new release is only approvable while its version tag is still there, and
this writes the tag to ``release_tag`` for the issue put's
``skip_if_tag_missing``. Until a newer release is built, the latest cut version
is still one that may have been abandoned, so an infrastructure merge that
re-runs QA would otherwise open an issue for it, and closing that issue would
deploy a release whose branch and tag are gone. The tag, not the
``releases/<version>`` branch, because abandoning deletes both while finishing
deletes only the branch: a finished release is new again once Production rolls
back past it, and must still get its issue. ``release_tag`` is empty for an
infrastructure-only issue, which needs no check.

The body opens with a hidden marker naming the ol-infrastructure commit that
was previewed. Closing the issue approves that diff, and the Production job's
``assert-gate-names-deploy`` refuses to deploy any other commit under it. The
marker leads the body because the issue put truncates an oversized body from
the end.

The infrastructure section lists, as a checklist, the ol-infrastructure pull
requests the Production deploy would apply: the commits between the one
Production's stack was last deployed from and the one previewed, limited to
the paths this app's pipeline watches. Each item has the shape the release
resource gives an application commit, ``- [ ] **<title>** (<link>) by
<email>``, so the release bot counts it and names its author. Links are full
URLs: a bare ``#n`` in an app repository's issue links to that repository's
pull request. When the deployed commit is unknown, or is not an ancestor of the
previewed one, the section says so and lists none, rather than a guess.

A tag-only release deploys no ol-infrastructure code and has no preview. It
leaves ``PREVIEW_SUMMARY_FILE`` unset, and then the issue is the checklist
alone, with no revision marker, and only a new release gets one.

``pipeline.py`` inlines this file's text into the task (``python3 -c``), so it
must stay standard-library only and self-contained.

Environment:
    APP_NAME: the app.
    VERSION_FILE: ``<release>/version``, the latest cut release.
    PRODUCTION_VERSION_FILE: ``production_version`` from a fresh release get.
    PRODUCTION_STATE_FILE: ``production_state`` from the same get.
    CHECKLIST_FILE: ``<release>/checklist.md`` from the release resource.
    PREVIEW_SUMMARY_FILE: the Production preview's markdown summary. Unset for
        a tag-only release, which also leaves the next three unset.
    NO_CHANGES_MARKER_FILE: written next to the summary when it found no changes.
    INFRA_REF_FILE: ``<ol-infra>/.git/ref``, the commit that was previewed.
    INFRA_REPO_URL: the ol-infrastructure repository's web URL, for the link.
    INFRA_REPO_DIR: the ol-infrastructure checkout that was previewed. Optional,
        with the next two: without it no pull requests are listed.
    INFRA_PATHS: JSON list of the paths the app's ol-infrastructure resource
        watches; empty lists every commit.
    DEPLOYED_REVISION_FILE: written by the Pulumi resource next to the summary,
        naming the commit Production was last deployed from. May be missing.
    OUTPUT_DIR: directory to write ``title``, ``release_tag``, ``body.md``
        and maybe ``skip`` into.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

NO_INFRA_CHANGES = "No infrastructure changes: Production already matches this code."
#: Kept in step with ``approved_revision`` in ``assert_gate_names_deploy.py``.
REVISION_MARKER = "<!-- ol-infrastructure-revision: {sha} -->"
_SHA = re.compile(r"[0-9a-f]{40}")
# A squash merge's subject ends with the pull request number.
_SQUASH_PR = re.compile(r"^(?P<title>.*?)\s*\(#(?P<number>\d+)\)$")
_MERGE_PR = re.compile(r"^Merge pull request #(?P<number>\d+) from \S+$")
# More than this and the list would push the Pulumi diff out of an issue body,
# which the issue put truncates from the end; the comparison link has the rest.
MAX_LISTED_CHANGES = 50
_FIELD = "\x1f"
_RECORD = "\x1e"


def infra_revision(ref: str) -> str:
    """Return the previewed commit SHA, or raise ValueError if *ref* is not one."""
    if not _SHA.fullmatch(ref):
        msg = f"the ol-infrastructure ref {ref!r} is not a full commit SHA"
        raise ValueError(msg)
    return ref


def is_new_release(version: str, production_version: str, state: str) -> bool:
    """Return whether *version* is waiting to be approved.

    Raises ValueError when that cannot be decided.
    """
    if not version:
        msg = "the release resource published no version"
        raise ValueError(msg)
    if state == "none":
        return True
    if state == "known" and production_version:
        return version != production_version
    msg = (
        "the release resource could not tell what Production is running "
        f"(state {state!r}, version {production_version!r})"
    )
    raise ValueError(msg)


def classify(
    app: str,
    version: str,
    *,
    new_release: bool,
    has_diff: bool,
) -> tuple[str, bool]:
    """Return ``(issue title, skip)``; the title is empty when skipping."""
    if new_release:
        return f"Release {app} {version}", False
    if has_diff:
        return f"Release {app} infrastructure @ {version}", False
    return "", True


def _git(repo_dir: str, *args: str) -> subprocess.CompletedProcess[str]:
    # The task may not own the checkout, and git refuses a repository owned by
    # another user unless it is marked safe on the command line or globally.
    return subprocess.run(  # noqa: S603
        ["git", "-c", "safe.directory=*", "-C", repo_dir, *args],  # noqa: S607
        capture_output=True,
        text=True,
        # A commit message is not guaranteed to be valid UTF-8.
        errors="replace",
        check=False,
    )


def infra_changes(
    repo_dir: str, base: str, head: str, paths: list[str]
) -> list[dict[str, str]] | None:
    """Return the commits *head* adds over *base* under *paths*, newest first.

    Each is ``{"sha", "author_name", "author", "title", "pr_number"}``, with
    ``pr_number`` empty for a commit pushed without a pull request. Only
    first-parent commits count, so a merged pull request is one item, not one
    per commit it merged. Returns None when the range cannot be read: *base*
    is not a commit in the checkout, or not an ancestor of *head*, which is
    what a Production deployed from somewhere other than this branch looks
    like.
    """
    if (
        not _SHA.fullmatch(base)
        or _git(repo_dir, "merge-base", "--is-ancestor", base, head).returncode
    ):
        return None
    log = _git(
        repo_dir,
        "log",
        "--first-parent",
        f"--format=%H{_FIELD}%an{_FIELD}%ae{_FIELD}%s{_FIELD}%b{_RECORD}",
        f"{base}..{head}",
        "--",
        *paths,
    )
    if log.returncode:
        return None
    changes = []
    for record in log.stdout.split(_RECORD):
        if not record.strip():
            continue
        fields = record.strip("\n").split(_FIELD, 4)
        # A commit body holding the record separator splits its record; the
        # part before it is still the whole commit, and the rest is skipped.
        if len(fields) != 5 or not _SHA.fullmatch(fields[0]):  # noqa: PLR2004
            continue
        sha, author_name, author, subject, body = fields
        title, number = subject, ""
        if squash := _SQUASH_PR.match(subject):
            title, number = squash["title"], squash["number"]
        elif merge := _MERGE_PR.match(subject):
            number = merge["number"]
            title = next((line for line in body.splitlines() if line.strip()), subject)
        changes.append(
            {
                "sha": sha,
                "author_name": author_name or author,
                "author": author,
                "title": title.strip(),
                "pr_number": number,
            }
        )
    return changes


_BARE_REFERENCE = re.compile(r"(?<![\w/])#(\d+)")


def _safe_title(title: str, repo_slug: str) -> str:
    """Return *title* safe to put in an app repository's issue.

    A bare ``#n`` (as in GitHub's ``Revert "X (#12)"``) would link the app
    repository's #n, so it is qualified with *repo_slug*. ``<`` is escaped so a
    title cannot add HTML, or a second revision marker, which would make
    Production refuse the issue. ``@`` is kept from mentioning anyone.
    """
    title = title.replace("&", "&amp;").replace("<", "&lt;").replace("@", "&#64;")
    return _BARE_REFERENCE.sub(rf"{repo_slug}#\1", title)


def _change_line(change: dict[str, str], repo_url: str) -> str:
    """Render one ol-infrastructure change as a checklist item."""
    if change["pr_number"]:
        number = change["pr_number"]
        link = f"[ol-infrastructure#{number}]({repo_url}/pull/{number})"
    else:
        link = f"[`{change['sha'][:8]}`]({repo_url}/commit/{change['sha']})"
    repo_slug = "/".join(repo_url.split("/")[-2:])
    title = _safe_title(change["title"], repo_slug)
    return f"- [ ] **{title}** ({link}) by {change['author']}"


def render_infra_changes(
    changes: list[dict[str, str]] | None,
    *,
    base: str,
    head: str,
    repo_url: str,
) -> str:
    """Render the ol-infrastructure checklist, grouped by author.

    Authors are ordered by their newest change, as the release resource orders
    an application checklist.
    """
    repo_url = repo_url.rstrip("/")
    if not _SHA.fullmatch(base):
        # Not a commit that can be linked or compared: treat it as unreported.
        base, changes = "", None
    lines = ["### ol-infrastructure changes", ""]
    history = f"[history up to the previewed commit]({repo_url}/commits/{head})"
    deployed = f"[`{base[:8]}`]({repo_url}/commit/{base})"
    if changes is None:
        why = (
            f"Production was last deployed from {deployed}, which could not be "
            "traced to the previewed commit"
            if base
            else "The Production preview did not report which ol-infrastructure "
            "commit Production was last deployed from"
        )
        lines.append(
            f"{why}, so the pull requests in this preview are not listed. The "
            f"{history} has them."
        )
        return "\n".join(lines)
    compare = f"[compare]({repo_url}/compare/{base[:12]}...{head[:12]})"
    if not changes:
        lines.append(
            "No ol-infrastructure changes to this app's code since Production "
            f"was last deployed, from {deployed}. Any diff below comes from the "
            "application image, from files this app's pipeline does not watch, "
            "or from drift."
        )
        return "\n".join(lines)
    lines += [
        f"Pull requests that change this app's code since Production was last "
        f"deployed, from {deployed} ({compare}). Authors: check yours off once "
        "you have confirmed it is ready for Production.",
        "",
    ]
    listed = changes[:MAX_LISTED_CHANGES]
    by_author: dict[str, list[dict[str, str]]] = {}
    for change in listed:
        by_author.setdefault(change["author_name"], []).append(change)
    for author_name, authored in by_author.items():
        lines += [f"#### {author_name}", ""]
        lines += [_change_line(change, repo_url) for change in authored]
        lines.append("")
    if len(changes) > len(listed):
        lines.append(
            f"> Showing {len(listed)} of {len(changes)} changes. The {compare} "
            "lists them all."
        )
    return "\n".join(lines).rstrip()


def compose_body(  # noqa: PLR0913
    checklist: str,
    summary: str,
    *,
    new_release: bool,
    has_diff: bool,
    revision: str,
    repo_url: str,
    infra_checklist: str = "",
) -> str:
    """Compose the issue body: the revision marker, then the checklist, then the diff.

    The marker is an HTML comment, so the checklist's version header is still
    the first thing a reader sees. *infra_checklist* goes between the
    infrastructure section's preamble and the diff it explains.
    """
    parts = [REVISION_MARKER.format(sha=revision)]
    if new_release:
        parts.append(checklist.rstrip())
    parts.append(
        "## Infrastructure changes (Production preview)\n\n"
        f"Previewed at ol-infrastructure [`{revision[:8]}`]"
        f"({repo_url.rstrip('/')}/commit/{revision}). Closing this issue "
        "approves that commit: if a newer one reaches QA first, Production "
        "refuses to deploy and QA posts a new issue to approve.\n\n"
        + (f"{infra_checklist}\n\n" if infra_checklist else "")
        + (summary.strip() if has_diff else NO_INFRA_CHANGES)
    )
    return "\n\n".join(parts) + "\n"


def write_tag_only(app: str, version: str, *, new_release: bool) -> None:
    """Write the issue for a release with no infrastructure: the checklist alone."""
    output = Path(os.environ["OUTPUT_DIR"])
    output.mkdir(parents=True, exist_ok=True)
    (output / "title").write_text(f"Release {app} {version}")
    (output / "release_tag").write_text(version if new_release else "")
    if not new_release:
        (output / "skip").write_text("nothing to approve\n")
        print(f"{app}: {version} is already in Production. Nothing to approve.")  # noqa: T201
        return
    (output / "body.md").write_text(Path(os.environ["CHECKLIST_FILE"]).read_text())
    print(f"{app}: new release {version}. Issue: 'Release {app} {version}'.")  # noqa: T201


def _read(name: str) -> str:
    return Path(os.environ[name]).read_text().strip()


def _infra_checklist(revision: str, repo_url: str) -> str:
    """Return the ol-infrastructure checklist, or "" when it is not wired."""
    repo_dir = os.environ.get("INFRA_REPO_DIR")
    if not repo_dir:
        return ""
    base = ""
    changes = None
    # The list explains the diff; failing to read any of its inputs must not
    # hold back the issue that approves it.
    try:
        deployed_file = Path(os.environ.get("DEPLOYED_REVISION_FILE", ""))
        if deployed_file.is_file():
            reported = deployed_file.read_text().strip()
            base = reported if _SHA.fullmatch(reported) else ""
        paths = json.loads(os.environ.get("INFRA_PATHS") or "[]")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            msg = f"INFRA_PATHS is not a JSON list of strings: {paths!r}"
            raise ValueError(msg)  # noqa: TRY301
        if base:
            changes = infra_changes(repo_dir, base, revision, paths)
    except (OSError, ValueError) as error:
        print(f"could not list the ol-infrastructure changes: {error}")  # noqa: T201
        changes = None
    return render_infra_changes(changes, base=base, head=revision, repo_url=repo_url)


def main() -> None:
    """Decide the issue and write its title, body and skip marker."""
    app = os.environ["APP_NAME"]
    version = _read("VERSION_FILE")
    try:
        new_release = is_new_release(
            version,
            _read("PRODUCTION_VERSION_FILE"),
            _read("PRODUCTION_STATE_FILE"),
        )
    except (ValueError, OSError) as error:
        sys.exit(f"Refusing to classify {app}: {error}. No issue was posted.")

    if not os.environ.get("PREVIEW_SUMMARY_FILE"):
        write_tag_only(app, version, new_release=new_release)
        return
    summary_file = Path(os.environ["PREVIEW_SUMMARY_FILE"])
    if not summary_file.is_file():
        # No summary means the preview did not report; guessing "no changes"
        # here would let an unreviewed diff through or hide one.
        sys.exit(
            f"Refusing to classify {app}: the Production preview left no "
            f"summary at {summary_file}."
        )
    has_diff = not Path(os.environ["NO_CHANGES_MARKER_FILE"]).exists()
    try:
        revision = infra_revision(_read("INFRA_REF_FILE"))
    except (ValueError, OSError) as error:
        sys.exit(f"Refusing to classify {app}: {error}. No issue was posted.")

    title, skip = classify(app, version, new_release=new_release, has_diff=has_diff)
    output = Path(os.environ["OUTPUT_DIR"])
    output.mkdir(parents=True, exist_ok=True)
    # load_var needs both files to read even when nothing is posted.
    (output / "title").write_text(title or f"Release {app} infrastructure @ {version}")
    # The release resource tags each release with its bare version.
    (output / "release_tag").write_text(version if new_release else "")
    if skip:
        (output / "skip").write_text("nothing to approve\n")
        print(f"{app}: new release no, infrastructure diff no. Nothing to approve.")  # noqa: T201
        return

    checklist = Path(os.environ["CHECKLIST_FILE"]).read_text() if new_release else ""
    repo_url = os.environ["INFRA_REPO_URL"]
    body = compose_body(
        checklist,
        summary_file.read_text(),
        new_release=new_release,
        has_diff=has_diff,
        revision=revision,
        repo_url=repo_url,
        infra_checklist=_infra_checklist(revision, repo_url),
    )
    (output / "body.md").write_text(body)
    print(  # noqa: T201
        f"{app}: new release {'yes' if new_release else 'no'}, "
        f"infrastructure diff {'yes' if has_diff else 'no'}. Issue: {title!r}."
    )


if __name__ == "__main__":
    main()
