"""Tests for the storage-root override used by a storage-format migration.

Every failure mode here is silent, which is why it is validated at config time
and pinned here. ``omnigraph cluster validate`` accepts *any* ``storage:``
string — including an empty one — so nothing downstream rejects a malformed
root. The migration simply rebuilds every graph somewhere nobody is looking and
``load`` reports success on top of it, with the mistake surfacing only at the
verification step, after the outage window.

See ``docs/omnigraph-storage-format-upgrade-runbook.md``.
"""

import pytest

from ol_infrastructure.applications.omnigraph.storage import (
    next_written_internal_schema,
    storage_uri_for,
    validate_image_internal_schema,
    validate_internal_schema_version,
    validate_migration_target_prefix,
    validate_storage_prefix,
    validate_storage_prefix_progression,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("fmt5", "fmt5"),
        ("  fmt5  ", "fmt5"),
        ("fmt10", "fmt10"),
        ("migration-2026-08", "migration-2026-08"),
        ("v2.1", "v2.1"),
        ("a", "a"),
    ],
)
def test_accepts_and_normalizes_valid_prefixes(raw: str | None, expected: str) -> None:
    assert validate_storage_prefix(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "fmt<N>",  # the runbook's placeholder, left unsubstituted
        "<N>",
        "fmt>",
        "fmt 5",  # whitespace inside would make a surprising key
        "fmt/5",  # more than one segment
        "-fmt5",  # must start alphanumeric
        ".fmt5",
        "fmt5!",
        "fmt5$",
    ],
)
def test_rejects_malformed_prefixes(raw: str) -> None:
    with pytest.raises(ValueError, match="storage_prefix"):
        validate_storage_prefix(raw)


@pytest.mark.parametrize("raw", ["/fmt5", "fmt5/", "/fmt5/"])
def test_rejects_slash_wrapped_prefixes(raw: str) -> None:
    """It is joined as ``s3://<bucket>/<prefix>``; a stray slash doubles up."""
    with pytest.raises(ValueError, match="must not start or end with"):
        validate_storage_prefix(raw)


def test_placeholder_rejection_names_the_placeholder() -> None:
    """The error has to point at the actual mistake.

    ``<`` and ``>`` are legal in S3 object keys, so an unsubstituted ``fmt<N>``
    would otherwise become a real prefix rather than an error.
    """
    with pytest.raises(ValueError, match="fmt<N>"):
        validate_storage_prefix("fmt<N>")


def test_storage_uri_without_prefix_is_the_bucket_root() -> None:
    assert storage_uri_for("ol-data-witan-ci", "") == "s3://ol-data-witan-ci"


def test_storage_uri_with_prefix_joins_with_exactly_one_slash() -> None:
    assert storage_uri_for("ol-data-witan-ci", "fmt5") == "s3://ol-data-witan-ci/fmt5"


def test_storage_uri_stays_inside_the_managed_bucket() -> None:
    """The prefix must never be able to redirect to another bucket.

    The bucket, its IAM policy and the IRSA grant are all keyed to the derived
    name, so a root outside it would point the cluster at storage nothing has
    granted access to — and that failure would land mid-migration.
    """
    uri = storage_uri_for("ol-data-witan-production", validate_storage_prefix("fmt5"))
    assert uri.startswith("s3://ol-data-witan-production/")


@pytest.mark.parametrize("raw", ["fmt6", "fmt10", "fmt4"])
def test_migration_target_accepts_fmt_n(raw: str) -> None:
    """The digits are the NEW internal-schema number the rebuild targets."""
    assert validate_migration_target_prefix(raw) == raw


def test_migration_target_unset_is_empty() -> None:
    """Unset is the steady state — no migration armed, so nothing to check."""
    assert validate_migration_target_prefix(None) == ""
    assert validate_migration_target_prefix("  ") == ""


@pytest.mark.parametrize(
    "raw",
    ["v2.1", "migration-2026-08", "fmt", "fmt6a", "6", "FMT6"],
)
def test_migration_target_rejects_anything_but_fmt_n(raw: str) -> None:
    """`validate_storage_prefix` accepts these — a storage root may be named
    anything — but the migration worker hard-requires fmt<N>. Without this
    stricter check they pass preview, arm the outage and suspend the
    maintenance sweeps, only for the Job to refuse the root it was handed.
    """
    with pytest.raises(ValueError, match="fmt<N>"):
        validate_migration_target_prefix(raw)


def test_migration_target_still_rejects_what_the_looser_check_does() -> None:
    """It layers on top of `validate_storage_prefix` rather than replacing it,
    so slashes and unsubstituted placeholders are still caught.
    """
    with pytest.raises(ValueError, match="must not start or end"):
        validate_migration_target_prefix("/fmt6")
    with pytest.raises(ValueError, match="single path segment"):
        validate_migration_target_prefix("fmt<N>")


def test_internal_schema_version_unset_bucket_root_is_fine() -> None:
    """Pre-first-migration steady state: nothing to check either value against."""
    validate_internal_schema_version("", None)


def test_internal_schema_version_matching_fmt_n_passes() -> None:
    validate_internal_schema_version("fmt6", 6)


@pytest.mark.parametrize("prefix", ["fmt6", "fmt10"])
def test_internal_schema_version_missing_against_fmt_n_prefix_fails(
    prefix: str,
) -> None:
    with pytest.raises(ValueError, match="internal_schema_version is unset"):
        validate_internal_schema_version(prefix, None)


def test_internal_schema_version_mismatched_against_fmt_n_prefix_fails() -> None:
    with pytest.raises(ValueError, match="They must agree"):
        validate_internal_schema_version("fmt6", 7)


@pytest.mark.parametrize("prefix", ["", "migration-2026-08", "v2.1"])
def test_internal_schema_version_set_without_fmt_n_prefix_fails(prefix: str) -> None:
    """Nothing to cross-check it against outside the fmt<N> convention."""
    with pytest.raises(ValueError, match="nothing to check it against"):
        validate_internal_schema_version(prefix, 6)


# ── the deploying image's declared storage format ────────────────────────────
# This is the check the two committed-config tests above cannot make. They
# catch a human editing one of a pair; this catches the case that actually
# happened on 2026-09-16, where both config values agreed with each other and
# neither agreed with the image.


def test_unknown_image_format_is_not_a_failure() -> None:
    """An image with no readable label must not block a deploy.

    Refusing here would make a rollback to any pre-label image impossible, and
    would break every run without ECR read access.
    """
    validate_image_internal_schema(None, 6, "", migration_armed=False)
    validate_image_internal_schema(None, 9, "fmt9", migration_armed=True)


def test_image_must_read_the_format_the_cluster_serves() -> None:
    """The steady-state check: the server would refuse every graph."""
    with pytest.raises(ValueError, match="reads storage format 9"):
        validate_image_internal_schema(9, 6, "", migration_armed=False)


def test_image_agreeing_with_the_served_format_passes() -> None:
    """The ordinary deploy, which must not be made noisier by this check."""
    validate_image_internal_schema(9, 9, "", migration_armed=False)


@pytest.mark.parametrize("served", [14, 15, 16])
def test_image_serving_the_root_in_place_passes(served: int) -> None:
    """Omnigraph 0.14 writes 16 and opens 14 in place, so no migration is armed."""
    validate_image_internal_schema(
        16, served, "", migration_armed=False, image_min_internal_schema=14
    )


@pytest.mark.parametrize("served", [9, 17])
def test_image_outside_its_served_range_is_refused(served: int) -> None:
    with pytest.raises(ValueError, match="reads storage format 14 to 16"):
        validate_image_internal_schema(
            16, served, "", migration_armed=False, image_min_internal_schema=14
        )


def test_armed_migration_still_targets_the_written_format() -> None:
    """The rebuild writes the image's own format; the served range doesn't apply."""
    with pytest.raises(ValueError, match="targets format 14"):
        validate_image_internal_schema(
            16, 14, "fmt14", migration_armed=True, image_min_internal_schema=14
        )


# omnigraph 0.18: writes 20, opens 14 in place, serves a cluster only from 19.
_V018 = {"image_min_internal_schema": 14, "image_min_cluster_internal_schema": 19}


def test_an_image_below_its_cluster_floor_is_refused() -> None:
    """14 sits inside 0.18's 14-to-20 range, but a fmt14 root is a v2 ledger.

    Without the floor this passes and the pod crashloops on the ledger.
    """
    with pytest.raises(ValueError, match="only at storage format 19 or later"):
        validate_image_internal_schema(20, 14, "", migration_armed=False, **_V018)


def test_an_image_at_or_above_its_cluster_floor_passes() -> None:
    validate_image_internal_schema(20, 20, "", migration_armed=False, **_V018)


def test_a_cluster_floor_refuses_a_root_with_no_committed_format() -> None:
    """A root without an fmt<N> prefix predates fmt14, so it is below any floor."""
    with pytest.raises(ValueError, match="format is unknown"):
        validate_image_internal_schema(20, None, "", migration_armed=False, **_V018)


def test_an_image_without_a_cluster_floor_keeps_the_range_check() -> None:
    """Every image before 0.18 carries no floor and is judged as before."""
    validate_image_internal_schema(
        18, 14, "", migration_armed=False, image_min_internal_schema=14
    )


def test_an_armed_migration_to_the_written_format_ignores_the_floor() -> None:
    """The cutover itself: served fmt14, rebuilding into fmt20 with 0.18."""
    validate_image_internal_schema(20, 14, "fmt20", migration_armed=True, **_V018)


def test_no_committed_schema_leaves_nothing_to_check() -> None:
    """A bucket-root (non-``fmt<N>``) prefix has no number to compare against.

    ``validate_internal_schema_version`` has already established that pairing
    is self-consistent, so this returns rather than inventing a comparison.
    """
    validate_image_internal_schema(9, None, "", migration_armed=False)


def test_armed_migration_compares_against_the_target_not_the_served_root() -> None:
    """The armed window exists BECAUSE the image and the served root disagree.

    Comparing against ``internal_schema_version`` here would fail every
    migration at the moment it is armed, which is the one time the
    disagreement is correct.
    """
    validate_image_internal_schema(9, 6, "fmt9", migration_armed=True)


def test_armed_migration_rejects_an_image_that_cannot_read_its_own_target() -> None:
    """A Job that rebuilds into a root its own binary then refuses.

    The new image is what ``load``s the rebuilt graphs, so an image reading
    format 8 aimed at an fmt9 root writes an outage, not a migration.
    """
    with pytest.raises(ValueError, match="targets format 9"):
        validate_image_internal_schema(8, 6, "fmt9", migration_armed=True)


def test_armed_migration_needs_a_fmt_target_to_check_against() -> None:
    """Only reachable if validate_migration_target_prefix was bypassed."""
    with pytest.raises(ValueError, match="is not fmt<N>"):
        validate_image_internal_schema(9, 6, "migration-2026-09", migration_armed=True)


def test_a_leftover_migrate_target_does_not_relax_the_check() -> None:
    """The asymmetry that would otherwise reopen the 2026-09-16 incident.

    ``migrate_to_prefix`` alone does not arm anything — the tier is up and
    serving the OLD root — so inferring the armed window from it would have a
    format-9 image pass against an fmt6 cluster. ``__main__`` refuses that
    config outright; this is the second belt, and it is why the flag is a
    parameter rather than something this function works out for itself.
    """
    with pytest.raises(ValueError, match="reads storage format 9"):
        validate_image_internal_schema(9, 6, "fmt9", migration_armed=False)


# ── the served root must not move backwards ──────────────────────────────────
# The stale-ref promotion from 2026-09-16: QA was cut over to fmt9, then a
# pipeline deploy of an older ref planned storage_prefix fmt9 => fmt6. Both
# config values in that ref agreed with each other, so only a comparison with
# what the stack last deployed can see it.


def test_stale_ref_moving_the_root_back_is_refused() -> None:
    with pytest.raises(ValueError, match="last deployed 'fmt9'"):
        validate_storage_prefix_progression("fmt9", "fmt6", "")


@pytest.mark.parametrize("deployed", ["fmt6", "fmt0"])
def test_moving_back_to_the_bucket_root_is_refused(deployed: str) -> None:
    """The bucket root holds the pre-first-migration graphs, older than any fmt."""
    with pytest.raises(ValueError, match="older root"):
        validate_storage_prefix_progression(deployed, "", "")


@pytest.mark.parametrize(
    ("deployed", "new"),
    [
        (None, "fmt6"),
        ("fmt9", "fmt9"),
        ("fmt6", "fmt9"),
        ("", "fmt6"),
        ("fmt9", "fmt10"),
    ],
)
def test_first_deploys_steady_state_and_cutovers_pass(
    deployed: str | None, new: str
) -> None:
    validate_storage_prefix_progression(deployed, new, "")


def test_format_numbers_compare_as_integers() -> None:
    """fmt10 sorts before fmt9 as a string."""
    with pytest.raises(ValueError, match="newer storage format"):
        validate_storage_prefix_progression("fmt10", "fmt9", "")


def test_rollback_naming_the_root_being_left_passes() -> None:
    validate_storage_prefix_progression("fmt9", "fmt6", "fmt9")


def test_rollback_override_for_a_different_root_is_refused() -> None:
    with pytest.raises(ValueError, match="only applies to a deploy that moves"):
        validate_storage_prefix_progression("fmt10", "fmt9", "fmt9")


def test_leftover_override_is_refused_once_the_rollback_has_deployed() -> None:
    """Otherwise it permits the incident again after a re-cutover to the same root.

    QA rolls back fmt9 -> fmt6 and keeps ``storage_rollback_from: fmt9``. Once
    fmt9 is cut over again, a stale ref carrying fmt6 would match it and pass.
    Refusing on the first deploy after the rollback forces it out before then.
    """
    with pytest.raises(ValueError, match="only applies to a deploy that moves"):
        validate_storage_prefix_progression("fmt6", "fmt6", "fmt9")


def test_free_form_prefixes_have_no_ordering_to_check() -> None:
    validate_storage_prefix_progression("migration-2026-08", "fmt6", "")
    validate_storage_prefix_progression("fmt9", "migration-2026-08", "")


def test_rollback_from_errors_name_their_own_key() -> None:
    with pytest.raises(ValueError, match="omnigraph:storage_rollback_from must"):
        validate_storage_prefix("fmt<N>", key="storage_rollback_from")


@pytest.mark.parametrize(
    ("deployed", "new"),
    [("fmt9", "fmt9"), ("fmt6", "fmt9"), (None, "fmt9"), ("fmt9", "v2.1")],
)
def test_rollback_override_outside_a_rollback_is_refused(
    deployed: str | None, new: str
) -> None:
    """Set ahead of time, it would pre-authorize a later stale ref moving back."""
    with pytest.raises(ValueError, match="only applies to a deploy that moves"):
        validate_storage_prefix_progression(deployed, new, "fmt9")


def test_mistyped_rollback_override_says_what_to_set_it_to() -> None:
    """A typo on a real rollback must not read as "delete the override"."""
    with pytest.raises(ValueError, match="storage_rollback_from to 'fmt9'"):
        validate_storage_prefix_progression("fmt9", "fmt6", "fmt8")


# ── next_written_internal_schema ─────────────────────────────────────────────
# The in-place upgrade's rollback guard: a root a 0.14 image has been deployed
# onto may hold format-16 branches, which a 0.13 image refuses, while the stack
# config still says 14.


def _next(
    marks: dict[str, float] | None,
    image: int | None,
    *,
    prefix: str = "fmt14",
    armed: bool = False,
    restored_to: int | None = None,
) -> dict[str, int]:
    return next_written_internal_schema(
        marks, prefix, image, migration_armed=armed, restored_to=restored_to
    )


def test_first_deploy_records_what_the_image_writes() -> None:
    assert _next(None, 14) == {"fmt14": 14}


def test_an_upgrade_raises_the_mark() -> None:
    assert _next({"fmt14": 14}, 16) == {"fmt14": 16}


def test_marks_read_back_as_floats_are_ints_again() -> None:
    """A numeric stack output comes back through a StackReference as a float."""
    assert _next({"fmt14": 16.0}, 16) == {"fmt14": 16}


def test_an_image_writing_less_than_the_mark_is_refused() -> None:
    """The 0.13 rollback after a 0.14 deploy, without a restore."""
    with pytest.raises(ValueError, match="storage_restored_to_format set to 14"):
        _next({"fmt14": 16}, 14)


@pytest.mark.parametrize("armed", [False, True])
def test_an_unreadable_label_onto_a_root_with_a_mark_is_refused(*, armed: bool) -> None:
    """A format-16 image deployed while ECR can't be read would leave the mark
    at 14, and a later 0.13 image would then pass with no restore behind it.
    """
    with pytest.raises(ValueError, match="label could not be read"):
        _next({"fmt14": 14}, None, armed=armed)


def test_an_unreadable_label_onto_a_root_without_a_mark_is_skipped() -> None:
    """The warn-and-skip data_tier applies to an unreadable label still holds
    where there is nothing to protect yet.
    """
    assert _next({"fmt9": 9}, None) == {"fmt9": 9}
    assert _next(None, None) == {}


def test_a_root_never_served_starts_over_and_others_are_kept() -> None:
    assert _next({"fmt9": 9}, 14) == {"fmt9": 9, "fmt14": 14}


def test_a_rollback_onto_a_root_upgraded_in_place_keeps_its_mark() -> None:
    """fmt14 was upgraded in place to 16, then rebuilt into fmt18. Rolling back
    to fmt14 with a 0.13 image must still be refused.
    """
    with pytest.raises(ValueError, match="fmt14"):
        _next({"fmt14": 16, "fmt18": 18}, 14)


def test_the_bucket_root_is_a_root_too() -> None:
    assert _next({"": 6}, 9, prefix="") == {"": 9}


def test_an_armed_migration_does_not_move_the_mark() -> None:
    """Disarming must be able to put the old image back."""
    assert _next({"fmt9": 9}, 14, prefix="fmt9", armed=True) == {"fmt9": 9}


def test_a_restore_lowers_the_mark_on_its_own_deploy() -> None:
    assert _next({"fmt14": 16}, 14, restored_to=14) == {"fmt14": 14}


@pytest.mark.parametrize(
    ("marks", "image", "restored_to", "armed"),
    [
        ({"fmt14": 14}, 14, 14, False),  # left set after the rollback deployed
        ({"fmt14": 16}, 16, 14, False),  # set ahead of time, image not rolled back
        ({"fmt14": 16}, 14, 13, False),  # names a format the image doesn't write
        (None, 14, 14, False),  # nothing to roll back from
        # Armed leaves the server at zero replicas, so this deploy doesn't
        # serve the restored root and must not use up the acknowledgment.
        ({"fmt14": 16}, 14, 14, True),
    ],
)
def test_a_restore_override_outside_its_deploy_is_refused(
    marks: dict[str, float] | None, image: int, restored_to: int, *, armed: bool
) -> None:
    with pytest.raises(ValueError, match="accepted only on the deploy"):
        _next(marks, image, restored_to=restored_to, armed=armed)
