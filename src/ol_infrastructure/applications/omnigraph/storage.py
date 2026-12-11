"""Storage-root addressing for the omnigraph cluster.

Deliberately dependency-free — no pulumi, no boto, no ``ol_types``. Importing
``data_tier`` pulls in the EKS component chain, which reaches
``lib/aws/ec2_helper`` and calls boto at import time; that raises
``NoRegionError`` anywhere AWS is not configured, including CI. These two
functions are pure and are the ones worth unit-testing, so they live where a
test can import them without credentials.
"""

import re
from collections.abc import Mapping

# One path segment, starting alphanumeric. Everything else is rejected — see
# validate_storage_prefix for why this is stricter than S3 requires.
_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# A migration target root, `fmt<N>` — N being the NEW internal-schema number.
# The worker (scripts/migrate_storage_format.py) enforces the same shape on the
# full URI; this is the same rule applied early enough to fail a `pulumi
# preview` rather than a Job.
_MIGRATION_PREFIX_RE = re.compile(r"fmt[0-9]+")

# Same shape as _MIGRATION_PREFIX_RE, but capturing — used to pull the digits
# back out of a served `storage_prefix` that already follows the convention,
# for validate_internal_schema_version below.
_PREFIX_SCHEMA_RE = re.compile(r"fmt(?P<version>[0-9]+)")


def validate_storage_prefix(prefix: str | None, key: str = "storage_prefix") -> str:
    """Normalize and check ``omnigraph:storage_prefix``; return "" when unset.

    The storage root is normally the bucket root; a prefix moves it to
    ``s3://<bucket>/<prefix>`` for a storage-format migration (see
    ``docs/omnigraph-storage-format-upgrade-runbook.md``).

    Validated up front because every failure downstream of here is silent:
    ``omnigraph cluster validate`` accepts *any* storage string, including an
    empty one, so a malformed root is never caught by the tooling — the
    migration just rebuilds the graphs somewhere nobody is looking, and
    ``load`` reports success on top of it. ``pulumi preview`` is the only
    place this can fail loudly.

    Raises ``ValueError`` on a leading/trailing ``/`` (it is joined as
    ``s3://<bucket>/<prefix>``) or on anything that is not a single
    ``[A-Za-z0-9._-]`` segment. That last rule is what catches an
    unsubstituted ``fmt<N>`` copied out of the runbook: ``<`` and ``>`` are
    legal in S3 object keys, so it would otherwise become a real prefix.

    ``key`` names the config key in the error, for the other keys that hold a
    prefix (``storage_rollback_from``).
    """
    cleaned = (prefix or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("/") or cleaned.endswith("/"):
        msg = (
            f"omnigraph:{key} must not start or end with '/': "
            f"{cleaned!r}. It is joined as s3://<bucket>/<prefix>."
        )
        raise ValueError(msg)
    if not _PREFIX_RE.fullmatch(cleaned):
        msg = (
            f"omnigraph:{key} must be a single path segment of "
            f"[A-Za-z0-9._-] starting alphanumeric: {cleaned!r}. An "
            "unsubstituted placeholder such as 'fmt<N>' lands here."
        )
        raise ValueError(msg)
    return cleaned


def validate_migration_target_prefix(prefix: str | None) -> str:
    """Normalize and check ``omnigraph:migrate_to_prefix``; return "" when unset.

    STRICTER THAN ``validate_storage_prefix`` ON PURPOSE, and the gap is what
    this exists to close. That one accepts any single path segment, because a
    storage root is free to be named anything. The migration worker, though,
    hard-requires ``fmt<N>`` — the digits are the new internal-schema number,
    and the runbook's guards match on that shape.

    So ``migrate_to_prefix = "v2.1"`` or ``"migration-2026-08"`` passes the
    looser check, survives ``pulumi preview``, arms the outage, suspends the
    maintenance sweeps, and creates a Job whose first act is to refuse the root
    it was given. Failing here instead means it never gets that far.

    Raises ``ValueError`` on anything that is not ``fmt`` followed by digits.
    """
    cleaned = validate_storage_prefix(prefix)
    if not cleaned:
        return ""
    if not _MIGRATION_PREFIX_RE.fullmatch(cleaned):
        msg = (
            f"omnigraph:migrate_to_prefix must be fmt<N> where N is the new "
            f"internal-schema number (e.g. fmt6): {cleaned!r}. The migration "
            "worker rejects anything else, so this would arm an outage for a "
            "Job that cannot run."
        )
        raise ValueError(msg)
    return cleaned


def validate_internal_schema_version(
    storage_prefix: str, internal_schema_version: int | None
) -> None:
    """Cross-check ``omnigraph:internal_schema_version`` against ``storage_prefix``.

    Neither value derives the other — auto-deriving one from the other was
    considered and rejected, same as the migration cutover itself:
    ``storage_prefix`` is the switch a human flips only after a rebuild is
    verified, not something to recompute on every deploy. This is a pure
    cross-check between two independently-set config values that a real
    migration touches together, so a slip in one without the other is caught
    here — at ``pulumi preview`` — rather than downstream, where it is
    silent: the server just refuses the store and crashloops.

    Deliberately narrower than it sounds, and worth stating precisely: this
    does NOT verify either value against the image actually being deployed,
    or against the live store's own ``internal_schema_version``
    (``omnigraph snapshot``). ol-infrastructure has no access to agent-kit's
    version -> internal-schema mapping, and the deploying image is addressed
    only by digest (``OMNIGRAPH_DOCKER_SHA``), never a semver string that
    could be looked up. What this closes is the narrower, still-real gap of
    a human editing one of a *committed* pair of config values without the
    other — the exact category of mistake the CI incident behind this check
    was (``storage_prefix`` reverted while the deployed image could only
    read the new format). See
    tk-derive-the-s3-storage-prefix-from-the-binary-s-i-bc3385 for the wider
    gap this leaves open.

    Raises ``ValueError`` when ``storage_prefix`` follows the ``fmt<N>``
    convention a migrated environment's served prefix uses and
    ``internal_schema_version`` is unset or disagrees with N, or when
    ``internal_schema_version`` is set against a ``storage_prefix`` that does
    not follow that convention (bucket root, or a non-standard prefix) — in
    that case there is no digit to check it against.
    """
    match = _PREFIX_SCHEMA_RE.fullmatch(storage_prefix)
    if match is None:
        if internal_schema_version is not None:
            msg = (
                f"omnigraph:internal_schema_version is set to "
                f"{internal_schema_version} but omnigraph:storage_prefix "
                f"{storage_prefix!r} does not follow the fmt<N> convention a "
                "migrated environment's served prefix uses, so there is "
                "nothing to check it against. Unset "
                "internal_schema_version, or set storage_prefix to fmt<N> "
                "if a migration to this schema already landed."
            )
            raise ValueError(msg)
        return
    prefix_version = int(match.group("version"))
    if internal_schema_version is None:
        msg = (
            f"omnigraph:storage_prefix is {storage_prefix!r}, which declares "
            f"internal-schema {prefix_version}, but "
            "omnigraph:internal_schema_version is unset. Set it to "
            f"{prefix_version} to record that this environment's committed "
            "config agrees with itself about which schema it serves — see "
            "docs/omnigraph-storage-format-upgrade-runbook.md."
        )
        raise ValueError(msg)
    if internal_schema_version != prefix_version:
        msg = (
            f"omnigraph:storage_prefix {storage_prefix!r} declares "
            f"internal-schema {prefix_version}, but "
            f"omnigraph:internal_schema_version is {internal_schema_version}. "
            "They must agree — this is exactly the kind of drift that "
            "otherwise reaches the cluster as a crash-looping server rather "
            "than a preview failure."
        )
        raise ValueError(msg)


def storage_uri_for(bucket: str, prefix: str) -> str:
    """Cluster storage root for ``bucket``, optionally under ``prefix``.

    Kept separate from the ``Output.apply`` that calls it so the join is
    testable — an off-by-one slash here silently relocates every graph.
    """
    return f"s3://{bucket}/{prefix}" if prefix else f"s3://{bucket}"


def validate_image_internal_schema(  # noqa: PLR0913
    image_internal_schema: int | None,
    internal_schema_version: int | None,
    migrate_to_prefix: str,
    *,
    migration_armed: bool,
    image_min_internal_schema: int | None = None,
    image_min_cluster_internal_schema: int | None = None,
) -> None:
    """Cross-check the DEPLOYING IMAGE's declared storage format against config.

    This is the third party ``validate_internal_schema_version`` above says it
    does not have. That one compares two committed config values to each other,
    which catches a human editing one without the other but cannot catch the
    case that actually happened: an image that reads a different format than
    either of them. agent-kit's Dockerfiles now stamp
    ``edu.mit.ol.omnigraph.internal-schema`` onto the image, so the digest in
    ``OMNIGRAPH_DOCKER_SHA`` is no longer opaque and the comparison can be made
    here, at ``pulumi preview``, instead of by a Job dying mid-deploy.

    ``image_internal_schema`` is ``None`` when the label could not be read —
    an image built before agent-kit#358, or a registry this run cannot reach.
    That is NOT a failure: refusing would make a rollback to a pre-label image
    impossible and would break any run without ECR read access. The caller
    warns; this returns.

    WHAT IS CHECKED DEPENDS ON WHETHER A MIGRATION IS ARMED, because the whole
    point of the armed window is that the image and the served root disagree:

    * Armed: the image must read the format the rebuild is TARGETING. An image
      that does not is one whose migration Job would rebuild every graph into a
      root its own binary then refuses. The served ``internal_schema_version``
      is expected to differ and is not compared.
    * Steady state: the image must read the format the cluster SERVES. This is
      the check that would have refused the deploy on 2026-09-16 instead of
      letting the cluster-apply Job discover it. "Reads" is a range:
      ``image_min_internal_schema`` (the image's
      ``edu.mit.ol.omnigraph.min-internal-schema`` label) up to
      ``image_internal_schema``. omnigraph 0.14 writes 16 and opens 14 in place,
      so a 0.14 image is accepted against a fmt14 root with no migration armed.
      An image without the label serves only the format it writes.
    * Steady state, cluster floor: the served format must also be at least
      ``image_min_cluster_internal_schema`` (the
      ``edu.mit.ol.omnigraph.min-cluster-internal-schema`` label). omnigraph
      0.18 writes 20 and opens 14 in place, but serves a cluster only from a v5
      ledger, whose graphs are format 19 or later, and ``version --json``
      reports neither. Without this a 0.18 image passes the range check
      against a fmt14 root and crashloops on its v2 ledger. Every root below 20
      that we have is a v2 ledger, so the format floor stands in for a ledger
      check. An unset ``internal_schema_version`` is refused too: without a
      ``fmt<N>`` prefix the served format is unknown, so the floor cannot be
      shown to hold. An image without the label has no
      floor. The armed window needs no floor check: the target must equal the
      written format, which is above the floor.

    ``migration_armed`` IS PASSED IN RATHER THAN INFERRED FROM
    ``migrate_to_prefix``, so this cannot disagree with the rest of the program
    about which window it is in. Everything else keys off
    ``migrate_from_image``; inferring armedness from the other knob here would
    mean a leftover ``migrate_to_prefix`` relaxes this check while the tier is
    up and serving the OLD root, which is the very deploy it exists to refuse.
    ``__main__`` refuses that config outright, and this signature is the second
    belt.

    Raises ``ValueError`` on a disagreement, naming the remedy.
    """
    if image_internal_schema is None:
        return
    if migration_armed:
        target = _PREFIX_SCHEMA_RE.fullmatch(migrate_to_prefix)
        # validate_migration_target_prefix already enforced the fmt<N> shape
        # and __main__ refuses an armed migration with no target at all, so a
        # non-match here means one of those guards was bypassed, not that the
        # prefix is legitimately free-form.
        if target is None:
            msg = (
                f"omnigraph:migrate_to_prefix {migrate_to_prefix!r} is not "
                "fmt<N>, so the deploying image's storage format cannot be "
                "checked against it."
            )
            raise ValueError(msg)
        target_version = int(target.group("version"))
        if image_internal_schema != target_version:
            msg = (
                f"the deploying omnigraph image reads storage format "
                f"{image_internal_schema}, but omnigraph:migrate_to_prefix "
                f"{migrate_to_prefix!r} targets format {target_version}. The "
                "migration Job runs this image to load the rebuilt graphs, so "
                "it would rebuild every graph into a root its own binary then "
                "refuses. Point migrate_to_prefix at fmt"
                f"{image_internal_schema}, or deploy the image whose format "
                "matches the target."
            )
            raise ValueError(msg)
        return
    if image_min_cluster_internal_schema is not None and (
        internal_schema_version is None
        or internal_schema_version < image_min_cluster_internal_schema
    ):
        served_root = (
            "has no fmt<N> storage_prefix, so its format is unknown"
            if internal_schema_version is None
            else f"serves format {internal_schema_version}"
        )
        msg = (
            f"the deploying omnigraph image serves a cluster only at storage "
            f"format {image_min_cluster_internal_schema} or later "
            "(edu.mit.ol.omnigraph.min-cluster-internal-schema), but this "
            f"cluster {served_root} (omnigraph:internal_schema_version). A "
            "root below that floor carries a cluster ledger this binary "
            "refuses, so the server would crashloop. Arm the migration — set "
            "omnigraph:migrate_from_image and omnigraph:migrate_to_prefix to "
            f"fmt{image_internal_schema} — see "
            "docs/omnigraph-storage-format-upgrade-runbook.md. To roll back "
            "instead, deploy the image that serves this root, which carries "
            "no cluster floor above its format."
        )
        raise ValueError(msg)
    if internal_schema_version is None:
        # No fmt<N> served prefix, so there is no committed number to compare
        # against — validate_internal_schema_version has already established
        # that this pairing is self-consistent.
        return
    oldest = (
        image_internal_schema
        if image_min_internal_schema is None
        else image_min_internal_schema
    )
    if not oldest <= internal_schema_version <= image_internal_schema:
        served = (
            f"{image_internal_schema}"
            if oldest == image_internal_schema
            else f"{oldest} to {image_internal_schema}"
        )
        msg = (
            f"the deploying omnigraph image reads storage format "
            f"{served}, but this cluster serves format "
            f"{internal_schema_version} (omnigraph:internal_schema_version, "
            "fmt<N> in omnigraph:storage_prefix). The server would refuse "
            "every graph. Arm the migration — set omnigraph:migrate_from_image "
            "and omnigraph:migrate_to_prefix to fmt"
            f"{image_internal_schema}, run the Job, read the verdict, then "
            "move storage_prefix and internal_schema_version — see "
            "docs/omnigraph-storage-format-upgrade-runbook.md. To roll back "
            "instead, deploy the image that reads format "
            f"{internal_schema_version}."
        )
        raise ValueError(msg)


#: Rank of the bucket root in _served_format: below every fmt<N>, fmt0 included.
_BUCKET_ROOT_RANK = -1


def _served_format(prefix: str) -> int | None:
    """Storage format a served root holds, for ordering two roots.

    The bucket root is where every graph lived before the first migration, so
    it ranks below every ``fmt<N>``. A free-form prefix has no format this can
    read and returns ``None``.

    :param prefix: A normalized ``storage_prefix``.
    :returns: The format number, ``_BUCKET_ROOT_RANK`` for the bucket root, or
        ``None``.
    :rtype: int | None
    """
    if not prefix:
        return _BUCKET_ROOT_RANK
    match = _PREFIX_SCHEMA_RE.fullmatch(prefix)
    return int(match.group("version")) if match else None


def validate_storage_prefix_progression(
    deployed_prefix: str | None, storage_prefix: str, rollback_from: str
) -> None:
    """Refuse a deploy that moves the served root back to an older format.

    ``deployed_prefix`` is the ``storage_prefix`` this stack last deployed (its
    own exported output), and ``storage_prefix`` is what this deploy's
    committed config asks for. A pipeline deploy takes the newest git ref that
    passed preview, not the ref a human approved, so after a cutover it can
    still be carrying the pre-cutover prefix. On 2026-09-16 that repointed QA's
    cluster from fmt9 back at fmt6 four minutes after the cutover, and the
    format-9 binary refused every graph under it. A hand-run ``pulumi up`` from
    a stale checkout reaches the same state.

    None of the other checks catch this on their own.
    ``validate_internal_schema_version`` sees a stale ref that agrees with
    itself, and ``validate_image_internal_schema`` skips when the image
    predates the storage-format label.

    A real rollback moves the root backwards on purpose. ``rollback_from`` is
    accepted only on that deploy: the one moving to an older format, and naming
    the root being left. Anywhere else it is refused, including set ahead of
    time and left behind afterwards. Roots are always named ``fmt<N>``, so an
    override that outlived its rollback would start permitting stale refs
    again the moment the environment is cut over to that root a second time.

    :param deployed_prefix: The last deployed ``storage_prefix``, or ``None``
        when the stack has never exported one.
    :param storage_prefix: The normalized ``storage_prefix`` being deployed.
    :param rollback_from: The normalized ``omnigraph:storage_rollback_from``,
        ``""`` when unset.
    :raises ValueError: when the deploy moves to an older format without a
        matching ``rollback_from``, or ``rollback_from`` is set on any other
        deploy.
    """
    deployed_format = (
        None if deployed_prefix is None else _served_format(deployed_prefix)
    )
    new_format = _served_format(storage_prefix)
    # A free-form prefix on either side has no ordering to check.
    moves_back = (
        deployed_format is not None
        and new_format is not None
        and new_format < deployed_format
    )
    if rollback_from:
        if moves_back and rollback_from == deployed_prefix:
            return
        msg = (
            f"omnigraph:storage_rollback_from is {rollback_from!r}, but it only "
            "applies to a deploy that moves storage_prefix to an older format "
            f"than the root this stack last deployed ({deployed_prefix!r}), and "
            f"must name that root. This deploy asks for {storage_prefix!r}. If "
            "you are rolling back, set storage_prefix to the older root and "
            f"storage_rollback_from to {deployed_prefix!r}. If the rollback has "
            "already deployed, or none is intended, remove storage_rollback_from: "
            "left in place, it would let a stale ref move the cluster off that "
            "root again after the next cutover to it."
        )
        raise ValueError(msg)
    if not moves_back:
        return
    msg = (
        f"omnigraph:storage_prefix is {storage_prefix!r}, but this stack last "
        f"deployed {deployed_prefix!r}, a newer storage format. Deploying this "
        "would point the cluster back at an older root than the one it serves. "
        "If this ref predates a cutover, it is stale: deploy the ref that "
        f"carries {deployed_prefix!r}. If this is a deliberate rollback, set "
        f"omnigraph:storage_rollback_from to {deployed_prefix!r} in the same "
        "change and deploy the old image with it. See the Rollback section of "
        "docs/omnigraph-storage-format-upgrade-runbook.md."
    )
    raise ValueError(msg)


def next_written_internal_schema(
    deployed_marks: Mapping[str, float] | None,
    storage_prefix: str,
    image_internal_schema: int | None,
    *,
    migration_armed: bool,
    restored_to: int | None,
) -> dict[str, int]:
    """Refuse an image that cannot open what has been written, and track it.

    An in-place format upgrade (omnigraph 0.14 opens a format-14 root and
    stamps each branch 16 on its first write) changes what a root holds
    without changing ``storage_prefix`` or ``internal_schema_version``. From
    then on an image that writes only 14 refuses the root, and
    ``validate_image_internal_schema`` can't see that, because the config
    still says 14. So the stack exports, per root, the highest format any
    image it deployed onto that root writes (``written_internal_schema``), and
    a deploy is refused if its image writes less than the served root's mark.
    Deploying an image is taken as writing: a 0.14 server rewrites its S3 lock
    in a form 0.13 refuses on its first start, before any graph write.

    Keyed by root because a root the stack has left keeps what was written to
    it. A rollback from a rebuild cutover onto a root that had earlier been
    upgraded in place is checked against that root's own mark, and a root the
    stack has never served starts with none. While a migration is armed the
    mark doesn't move: the served root isn't being written by the new image,
    and disarming must be able to put the old image back.

    ``restored_to`` (``omnigraph:storage_restored_to_format``) is the one way
    down, after restoring the root from a backup taken before the upgrade. It
    is accepted only on that deploy: no migration armed (an armed deploy
    leaves the server at zero replicas, so it isn't the deploy that serves the
    restored root), the image must write exactly that format, and it must be
    below the mark. Left set afterwards it is refused, so it can't quietly
    permit a later rollback that has no restore behind it.

    An image whose label can't be read is refused on a root that has a mark:
    neither guard could tell whether it can open the root, and recording
    nothing would let a later, older image past the mark if this one wrote a
    newer format. A root without a mark keeps the warn-and-skip that
    ``data_tier`` applies to an unreadable label.

    :param deployed_marks: The ``written_internal_schema`` map this stack last
        exported, root (``storage_prefix``, ``""`` for the bucket root) to
        format. Numbers come back from a stack output as floats.
    :param storage_prefix: The normalized ``storage_prefix`` being deployed.
    :param image_internal_schema: The deploying image's written format, or
        ``None`` when its label couldn't be read.
    :param migration_armed: Whether a storage-format migration is armed.
    :param restored_to: ``omnigraph:storage_restored_to_format``, or ``None``.
    :returns: The map to export.
    :rtype: dict[str, int]
    :raises ValueError: on an image that writes less than the mark, an image
        whose label can't be read onto a root with a mark, or a
        ``restored_to`` outside the deploy it is for.
    """
    marks = {root: int(mark) for root, mark in (deployed_marks or {}).items()}
    prior = marks.get(storage_prefix)
    root = storage_prefix or "bucket root"
    if restored_to is not None:
        if (
            migration_armed
            or prior is None
            or image_internal_schema is None
            or not image_internal_schema == restored_to < prior
        ):
            msg = (
                f"omnigraph:storage_restored_to_format is {restored_to}, but "
                "it is accepted only on the deploy that rolls this root back "
                "into service after a restore: no migration armed, the image "
                "must write exactly that format, and the root must have been "
                f"written at a newer one ({root} was last at {prior}; this "
                f"image writes {image_internal_schema}; migration armed: "
                f"{migration_armed}). If the rollback has already deployed, "
                "remove the setting."
            )
            raise ValueError(msg)
        return {**marks, storage_prefix: restored_to}
    if image_internal_schema is None:
        if prior is not None:
            msg = (
                "the deploying omnigraph image's storage-format label could "
                f"not be read, and {root} has been written at format {prior} "
                "by an image this stack deployed. Without the label, preview "
                "can't tell whether this image opens that root, or record what "
                "it writes for the next deploy to check against. Re-run once "
                "the image's labels can be read from ECR (the warning above "
                "says why they couldn't)."
            )
            raise ValueError(msg)
        return marks
    if migration_armed:
        if prior is not None:
            _refuse_below_mark(image_internal_schema, prior, root)
        return marks
    if prior is not None:
        _refuse_below_mark(image_internal_schema, prior, root)
    return {**marks, storage_prefix: max(prior or 0, image_internal_schema)}


def _refuse_below_mark(image_internal_schema: int, prior: int, root: str) -> None:
    """Raise when the image writes an older format than ``root`` has been at.

    :param image_internal_schema: The deploying image's written format.
    :param prior: The root's mark.
    :param root: The root, for the message.
    :raises ValueError: when ``image_internal_schema`` is below ``prior``.
    """
    if image_internal_schema >= prior:
        return
    msg = (
        f"the deploying omnigraph image writes storage format "
        f"{image_internal_schema}, but an image writing format {prior} has "
        f"already been deployed onto this root ({root}), so it may hold "
        "branches this image refuses. An in-place upgrade has no rollback by "
        "image alone. Restore the root from the backup taken before the "
        "upgrade, then deploy this image with "
        f"omnigraph:storage_restored_to_format set to {image_internal_schema}. "
        "See docs/omnigraph-storage-format-upgrade-runbook.md."
    )
    raise ValueError(msg)
