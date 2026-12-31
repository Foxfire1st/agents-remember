"""Writer support: a history row checked against K_B / K_C facts the caller supplies (MIK-R07).

The row models check shape (:mod:`.history`). These checks need the trees, which only the caller
reads: :func:`reanchor_mismatches` (rule 4: each ``after`` equals the entry's anchor in K_C),
:func:`unknown_subjects`, :func:`invariant_revision_violation` and :func:`stale_examined_members`
(the revision binding of rules 2 and 5). Whether a row is *current* for an item is the gate's rule
(MIK-R09 rule 2), not this module's.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from agents_remember.models.knowledge_files.history import (
    ABSENT,
    FamilyRow,
    HistoryFile,
    InvariantRow,
    MembershipRow,
    RecordRow,
    membership_invariant,
)
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.knowledge_files.shapes import Anchor
from agents_remember.models.knowledge_files.sidecars import ProofEntry, RealizationEntry

DEPENDENT_ID_PREFIX: Final = f"{RECORD_PREFIXES['dependent']}-"


def reanchor_mismatches(row: InvariantRow, candidate_anchors: Mapping[str, Anchor]) -> list[str]:
    """Return the covered entry IDs whose ``after`` differs from the entry's anchor in K_C.

    ``candidate_anchors`` maps each entry ID present in K_C to its anchor with ``path`` filled in
    (:func:`sidecar_entry_anchors`). An ``after`` of ``"absent"`` requires the entry to be absent.
    """

    mismatches = []
    for entry in row.covers:
        expected: Anchor | str = candidate_anchors.get(entry.id, ABSENT)
        if entry.after != expected:
            mismatches.append(entry.id)
    return mismatches


def sidecar_entry_anchors(
    sidecar_path: str, entries: Iterable[RealizationEntry | ProofEntry]
) -> dict[str, Anchor]:
    """Map each realization or proof entry of one file sidecar to its anchor, path filled in."""

    return {entry.id: entry.anchor.model_copy(update={"path": sidecar_path}) for entry in entries}


def unknown_subjects(history: HistoryFile, known_record_ids: Collection[str]) -> list[str]:
    """Return the row subjects that name no known record.

    Invariant, family and ``record`` rows name their record; a ``membership`` row names its
    invariant after the ``membership:`` prefix. Every other kind answers worklist items, not
    records, and is not checked here.
    """

    unknown = []
    for row in history.rows:
        if isinstance(row, InvariantRow | FamilyRow | RecordRow):
            if row.subject not in known_record_ids:
                unknown.append(row.subject)
        elif isinstance(row, MembershipRow):
            invariant = membership_invariant(row.subject)
            if invariant is None or invariant not in known_record_ids:
                unknown.append(row.subject)
    return unknown


def invariant_revision_violation(
    row: InvariantRow,
    *,
    base_revision: int | None,
    candidate_revision: int,
    restated_revision: int | None = None,
) -> str | None:
    """Return why ``row.revision`` does not bind the invariant's revisions, or ``None``.

    The row's revision is the invariant's revision in K_C. A ``changed`` row's revision is the
    K_B revision plus one: a leaf changes an invariant's meaning once, so its revision increments
    exactly once (MIK-R21 rule 4). ``moved``, ``extended`` and ``no_impact`` leave meaning, and so the
    revision, unchanged. ``deleted`` is not constrained beyond K_C. ``base_revision`` is ``None``
    for an invariant absent from K_B, which needs no row (rule 6).

    ``restated_revision`` is the revision of the owner's governing ``changed`` row in an earlier,
    frozen attempt of the same leaf (``None`` when it has none). A ``changed`` row at an unchanged
    revision is accepted only as a restatement of that revision step: the record has not changed
    since that row (K_C's revision is K_B's) and both rows are at that revision. It corrects the
    step's effect, because and reason; it is no second change (L37 ruling of 2026-10-01T22:49:36,
    Q2 a).
    """

    if row.revision != candidate_revision:
        return f"row revision {row.revision} is not the K_C revision {candidate_revision}"
    if base_revision is None or row.disposition == "deleted":
        return None
    if row.disposition == "changed" and candidate_revision != base_revision + 1:
        if candidate_revision == base_revision == restated_revision:
            return None
        return f"a changed row's revision is the K_B revision {base_revision} plus one"
    if row.disposition != "changed" and candidate_revision != base_revision:
        return f"a {row.disposition} row keeps the K_B revision {base_revision}"
    return None


def stale_examined_members(row: FamilyRow, candidate_revisions: Mapping[str, int]) -> list[str]:
    """Return the examined members whose K_C revision differs from the one the row examined.

    A member absent from K_C (``candidate_revisions`` has no entry) is not stale. A non-empty
    result means the family must be examined again (rule 5).
    """

    return [
        member.id
        for member in row.examined
        if member.id in candidate_revisions and candidate_revisions[member.id] != member.revision
    ]


def is_dependent_id(subject: str) -> bool:
    """Return whether ``subject`` carries the exact ``DPD-`` dependent record prefix."""

    return subject.startswith(DEPENDENT_ID_PREFIX)


def is_dependent_retirement_row(row: object) -> bool:
    """Return whether ``row`` is a valid ``RecordRow(disposition='retired', effect='retire')``
    about an exact ``DPD-`` dependent subject."""

    return (
        isinstance(row, RecordRow)
        and is_dependent_id(row.subject)
        and row.disposition == "retired"
        and row.effect == "retire"
    )


def retired_dependent_ids(histories: Iterable[HistoryFile]) -> frozenset[str]:
    """Return exact ``DPD-`` IDs carrying a valid retiring ``RecordRow`` across ``histories``."""

    return frozenset(
        row.subject
        for history in histories
        for row in history.rows
        if is_dependent_retirement_row(row)
    )


@dataclass(frozen=True)
class ValidatorAbsentSubjectObs:
    """Finite observation for R09-history-rows absent-subject admission."""

    is_dependent: bool
    is_record_row: bool
    is_retired_retire: bool
    is_active_file: bool
    has_bases: bool
    in_base_records: bool
    has_grounded_retirer: bool


def validator_retiring_row_grounds_removal(obs: ValidatorAbsentSubjectObs) -> bool:
    """Case 1a: whether a retiring row about an absent ``DPD-*`` is admitted and grounds it.

    With comparison bases present, an active history file must name a ``DPD-*`` present in a
    comparison base so open leaves cannot fabricate absent dependent IDs. Without bases
    (standalone/no-base integrity checks), a valid retiring ``RecordRow`` is admitted directly.
    """

    if not (obs.is_dependent and obs.is_record_row and obs.is_retired_retire):
        return False
    return (not obs.has_bases) or (not obs.is_active_file) or obs.in_base_records


def validator_absent_subject_admitted(obs: ValidatorAbsentSubjectObs) -> bool:
    """Pure R09-history-rows admission policy for an absent row subject.

    Non-``DPD-*`` subjects and non-``RecordRow`` rows are never exempted. Case 1a admits a
    retiring dependent row iff ``(not has_bases) or (not is_active_file) or in_base_records``.
    Case 1b admits a historical non-retired ``RecordRow`` iff ``(not is_active_file)`` and
    ``has_grounded_retirer``; active/open history files never receive Case 1b.
    """

    if not (obs.is_dependent and obs.is_record_row):
        return False
    if obs.is_retired_retire:
        return validator_retiring_row_grounds_removal(obs)
    return (not obs.is_active_file) and obs.has_grounded_retirer


@dataclass(frozen=True)
class WriterRetiredSubjectObs:
    """Finite observation for writer owner-history check and absent-``DPD-*`` row re-authoring."""

    is_dependent: bool
    is_record_row: bool
    is_retired_retire: bool
    removed_now: bool
    has_base: bool
    in_base_dependent: bool
    in_base_own_retired_history: bool
    prewrite_open_retired_row: bool
    has_valid_revision: bool


def writer_removal_grounded(obs: WriterRetiredSubjectObs) -> bool:
    """Whether an absent ``DPD-*`` retirement is grounded for the writer.

    Grounded by same-write removal or, when a comparison base exists, by a valid base
    dependent record (``knowledge/dependents/`` + ``ar-dependent/v1`` + matching ``id``) or an
    earlier frozen/same-owner base history holding a valid retired ``DPD-*`` row. When
    ``has_base`` is ``False``, fails closed to ``removed_now`` only.
    """

    if obs.removed_now:
        return True
    if not obs.has_base:
        return False
    return obs.in_base_dependent or obs.in_base_own_retired_history


def writer_owner_history_admitted(obs: WriterRetiredSubjectObs) -> bool:
    """Whether ``owner_history_problems`` exempts an absent subject in the owner's history."""

    if not (obs.is_dependent and obs.is_record_row and obs.is_retired_retire):
        return False
    return writer_removal_grounded(obs)


def writer_reauthor_absent_subject_admitted(obs: WriterRetiredSubjectObs) -> bool:
    """Whether ``_record_row_subject`` admits re-authoring a row for an already-absent subject.

    Admits only ``disposition == 'retired'`` (``effect == 'retire'``) on an exact ``DPD-*``
    subject when the owner's immutable pre-write open history already holds a valid retired
    ``RecordRow`` for that subject, writer removal grounding holds, and a positive integer
    revision can be recovered. Brand-new rows and non-retired dispositions stay refused.
    """

    if not (obs.is_dependent and obs.is_record_row and obs.is_retired_retire):
        return False
    if not obs.prewrite_open_retired_row or not obs.has_valid_revision:
        return False
    return writer_removal_grounded(obs)
