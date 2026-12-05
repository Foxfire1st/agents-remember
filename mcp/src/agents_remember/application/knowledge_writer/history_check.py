"""Every row of the owner's history file agrees with the candidate the operation produces (MIK-R07).

An operation may leave a row it did not rewrite: a later run of the same leaf re-anchors an entry,
removes one, or changes an invariant's meaning, and a row written earlier still names the old
anchor or revision. MIK-R07's failure rule makes such a row the writer's refusal, not something to
repair quietly, so after the edits every row of the owner's file is checked against the candidate
with the MIK-R07 writer-support checks:

* :func:`unknown_subjects` -- the subject names a record of the candidate;
* :func:`reanchor_mismatches` -- each covered entry's ``after`` equals its anchor in the candidate
  (``absent`` when it is gone), rule 4;
* :func:`invariant_revision_violation` -- an invariant row's revision is the candidate revision and
  binds the base revision, rule 2. A ``changed`` row at an unchanged revision is accepted when it
  restates the revision step of the leaf's governing ``changed`` row in an earlier, frozen attempt
  (:func:`_restated_revision`): the leaf closed out, was not integrated, and corrects that row's
  effect, because or reason;
* a family row's recorded own revision is its actual candidate family revision;
* :func:`stale_examined_members` -- a family row examined each member at its candidate revision,
  rule 5. Historical rows that recorded no own revision remain absent.

The remedy is always the same: name the row again in ``history`` so the writer rewrites it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final

from pydantic import ValidationError

from agents_remember.application.knowledge_currentness.observe import open_code_tree
from agents_remember.application.knowledge_gate.predicates import (
    GateContext,
    expected_record_disposition,
    record_row_open,
)
from agents_remember.application.knowledge_worklist.knowledge import (
    KnowledgeSide,
    KnowledgeSideUnreadable,
)
from agents_remember.application.knowledge_worklist.touched_records import (
    TOUCHED_RECORD_PREFIXES,
    touched_record_items,
)
from agents_remember.application.knowledge_writer.handoff import Problem, RecordRequest
from agents_remember.application.knowledge_writer.memory_state import (
    MemoryState,
    MergeStageError,
    Owner,
)
from agents_remember.memory_quality.knowledge_validator.trees import KnowledgeTree
from agents_remember.models.knowledge_files.canonical import CanonicalFormatError
from agents_remember.models.knowledge_files.documents import (
    KNOWLEDGE_ROOT,
    LAYOUT_MARKER_PATH,
    RECORD_DIRECTORIES,
    history_path,
    owner_history_attempt,
    parse_history_document,
    split_record_filename,
)
from agents_remember.models.knowledge_files.history import (
    FamilyRow,
    HistoryFile,
    InvariantRow,
    is_closed_history,
)
from agents_remember.models.knowledge_files.history_items import invalid_history_items
from agents_remember.models.knowledge_files.history_writer_checks import (
    invariant_revision_violation,
    reanchor_mismatches,
    sidecar_entry_anchors,
    stale_examined_members,
    unknown_subjects,
)
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.knowledge_files.shapes import Anchor
from agents_remember.models.knowledge_files.sidecars import ProofEntry, RealizationEntry

_SCOPED_TOUCHED_PREFIXES: Final[frozenset[str]] = frozenset(TOUCHED_RECORD_PREFIXES) - {
    RECORD_PREFIXES["dependent"]
}
_RECORD_DIRS: Final[frozenset[str]] = frozenset(RECORD_DIRECTORIES.values())

_REMEDY = "name this row again in 'history' so the writer rewrites it"
REOPEN_STEP = (
    '; no base holds this file closed, so it is still the leaf\'s own: set "closed": false in it '
    "(the one hand edit allowed), then name the rows in 'history' again"
)
_FROZEN = (
    "this history file is closed and frozen (MIK-R07 rule 7), so the row cannot be rewritten; "
    "a correction belongs to a new leaf's rows"
)


def owner_history_problems(state: MemoryState, owner: Owner) -> list[Problem]:
    """Every row of the owner's history file that the candidate contradicts, as a problem."""

    path, attempt = state.history_target(owner)
    document = state.document(path)
    if document is None:
        return []
    try:
        history = HistoryFile.model_validate(document)
    except ValidationError:
        return []  # the render step reports the file's shape
    frozen = state.base is not None and is_closed_history(state.base.get(path))
    remedy = _FROZEN if frozen else _REMEDY
    if history.closed and not frozen:
        remedy += REOPEN_STEP
    # A record this same write removed is still a subject its retired row names: the row is what
    # makes the removal readable, and the record is deliberately not in the tree any more (F05).
    problems = [
        Problem(path, f"a row's subject {subject} names no record of the candidate; {remedy}")
        for subject in unknown_subjects(history, set(state.records) | state.removed_ids)
    ]
    anchors = _candidate_anchors(state, history)
    earlier = _earlier_attempts(state, owner, attempt)
    for row in history.rows:
        where = f"{path}: row {row.id} ({row.subject})"
        if not frozen:
            problems.extend(
                Problem(
                    where,
                    f"invalid item {item!r}: new history items must be sha256:<64 hex>; {remedy}",
                )
                for item in invalid_history_items(row.items)
            )
        problems.extend(
            Problem(where, message.replace(_REMEDY, remedy))
            for message in _row_messages(state, row, anchors, earlier)
        )
    return problems


def _earlier_attempts(state: MemoryState, owner: Owner, attempt: int) -> list[HistoryFile]:
    """The owner's attempts before ``attempt`` as the base holds them, latest first.

    The attempt a leaf writes follows only attempts its base holds closed
    (:meth:`MemoryState.history_target`), so these are the leaf's frozen files. A wave or a
    crossing has one file, and so none.
    """

    files: list[HistoryFile] = []
    if state.base is None:
        return files
    for number in range(attempt - 1, 0, -1):
        path = history_path(owner.id, number)
        try:
            files.append(
                parse_history_document(path, (state.base.get(path) or b"").decode("utf-8"))
            )
        except (UnicodeDecodeError, CanonicalFormatError, ValueError):
            continue  # the validator names a history file that does not parse
    return files


def _restated_revision(earlier: list[HistoryFile], subject: str) -> int | None:
    """The revision of the leaf's governing ``changed`` row about ``subject`` in an earlier, frozen
    attempt: the latest earlier row about it, when that row is a ``changed`` row."""

    for history in earlier:
        row = history.row_about(subject)
        if isinstance(row, InvariantRow) and row.disposition == "changed":
            return row.revision
        if row is not None:
            return None
    return None


def _row_messages(
    state: MemoryState, row: object, anchors: dict[str, Anchor], earlier: list[HistoryFile]
) -> Iterator[str]:
    if isinstance(row, InvariantRow):
        mismatched = reanchor_mismatches(row, anchors)
        if mismatched:
            yield (
                f"covered entries {mismatched} no longer carry the row's 'after' anchor in the "
                f"candidate (MIK-R07 rule 4); {_REMEDY}"
            )
        revision = _revision(state, row.subject)
        if revision is not None:
            violation = invariant_revision_violation(
                row,
                base_revision=_base_revision(state, row.subject),
                candidate_revision=revision,
                restated_revision=_restated_revision(earlier, row.subject),
            )
            if violation is not None:
                yield f"{violation}; {_REMEDY}"
    elif isinstance(row, FamilyRow):
        revision = _revision(state, row.subject)
        if row.revision is not None and row.revision != revision:
            yield (
                f"family row records own revision {row.revision}, but {row.subject} is at "
                f"revision {revision} in the candidate"
                f"{' (a changed row names its effect again)' if row.disposition == 'changed' else ''}"
                f"; {_REMEDY}"
            )
        revisions = {
            member.id: revision
            for member in row.examined
            if (revision := _revision(state, member.id)) is not None
        }
        stale = stale_examined_members(row, revisions)
        if stale:
            yield f"examined members {stale} changed revision since the row (D7); {_REMEDY}"


def _base_revision(state: MemoryState, record_id: str) -> int | None:
    """The revision a row's change counts from: the higher merge side's while a merge leaves the
    record unmerged (MIK-R24 rule 8 step 4), else the base's."""

    try:
        merged = state.merged_sides_revision(record_id)
    except MergeStageError:
        merged = None  # the record's own placement already names the failure
    if merged is not None:
        return merged
    base = state.base_record(record_id)
    revision = base.get("revision") if base is not None else None
    return revision if isinstance(revision, int) else None


def _revision(state: MemoryState, record_id: str) -> int | None:
    found = state.record(record_id)
    revision = found[2].get("revision") if found is not None else None
    return revision if isinstance(revision, int) else None


def _candidate_anchors(state: MemoryState, history: HistoryFile) -> dict[str, Anchor]:
    """The candidate anchor, path filled in, of every entry some invariant row covers."""

    covered = {
        entry.id for row in history.rows if isinstance(row, InvariantRow) for entry in row.covers
    }
    anchors: dict[str, Anchor] = {}
    if not covered:
        return anchors
    for _path, sidecar in state.sidecars():
        entries = []
        for key, model in (("realizes", RealizationEntry), ("proves", ProofEntry)):
            for entry in sidecar.get(key) or ():
                if entry.get("id") in covered:
                    try:
                        entries.append(model.model_validate(entry))
                    except ValidationError:
                        continue  # the render step reports the entry's shape
        if entries:
            anchors.update(sidecar_entry_anchors(str(sidecar.get("path")), entries))
    return anchors


def _missing_touched_record_problem(item: Mapping[str, Any]) -> Problem:
    subject = str(item["subject"])
    facts = item.get("facts")
    disposition = expected_record_disposition(facts if isinstance(facts, Mapping) else {})
    if disposition == "retired":
        remedy = (
            f"{{subject: '{subject}', disposition: 'retired', effect: 'retire', reason: '...'}}"
        )
    elif disposition == "changed":
        remedy = f"{{subject: '{subject}', disposition: 'changed', effect: '...', reason: '...'}}"
    else:
        remedy = f"{{subject: '{subject}', disposition: 'no_impact', reason: '...'}}"
    return Problem(
        subject,
        f"updated base record {subject} has no satisfying history[] row "
        f"(would open touched_record in memory_quality_check): add {remedy}",
    )


def _authored_existing_ids(records: Sequence[RecordRequest]) -> frozenset[str]:
    return frozenset(r.record_id for r in records if r.record_id is not None)


def _history_render_failed(state: MemoryState, owner: Owner, rendered: Mapping[str, bytes]) -> bool:
    target_history, _ = state.history_target(owner)
    return target_history in state.touched and target_history not in rendered


def touched_record_history_problems(
    state: MemoryState,
    owner: Owner,
    rendered: Mapping[str, bytes],
    records: Sequence[RecordRequest],
) -> tuple[list[Problem], list[str]]:
    """Refuse leaf mutations of base decision/facet records lacking a satisfying history row."""

    authored_ids = _authored_existing_ids(records)
    if (
        owner.kind != "leaf"
        or state.base is None
        or not authored_ids
        or _history_render_failed(state, owner, rendered)
    ):
        return [], []
    scoped = _scoped_mutated_records(state, rendered, authored_ids)
    if not scoped:
        return [], []
    try:
        base_side, cand_side = _scoped_sides(state, owner, rendered, scoped)
    except KnowledgeSideUnreadable as error:
        return [], [
            "touched_record history pre-check skipped because scoped memory side was unreadable "
            f"({error}); memory_quality_check will still enforce touched_record rows"
        ]
    items = touched_record_items(base_side, cand_side, owner.id)
    context = GateContext(
        owner=owner.id,
        history=cand_side.history(owner.id),
        candidate=cand_side,
        code=open_code_tree(None),
    )
    problems = [
        _missing_touched_record_problem(item)
        for item in items
        if record_row_open(item, context) is not None
    ]
    return problems, []


def _record_id_from_path(path: str) -> str | None:
    parts = path.split("/")
    if (
        len(parts) != 3
        or parts[0] != KNOWLEDGE_ROOT
        or parts[1] not in _RECORD_DIRS
        or not parts[2].endswith(".json")
    ):
        return None
    try:
        record_id, _slug, _ext = split_record_filename(parts[2])
    except ValueError:
        return None
    return record_id


def _base_paths_by_id(base_files: Mapping[str, bytes], wanted: set[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in base_files:
        record_id = _record_id_from_path(path)
        if record_id is not None and record_id in wanted:
            found[record_id] = path
    return found


def _scoped_mutated_records(
    state: MemoryState, rendered: Mapping[str, bytes], authored_ids: frozenset[str]
) -> dict[str, tuple[str, str]]:
    if state.base is None:
        return {}
    cand_by_id: dict[str, str] = {}
    for path in rendered:
        record_id = _record_id_from_path(path)
        if (
            record_id is not None
            and record_id in authored_ids
            and record_id.split("-", 1)[0] in _SCOPED_TOUCHED_PREFIXES
        ):
            cand_by_id[record_id] = path
    if not cand_by_id:
        return {}
    base_by_id = _base_paths_by_id(state.base.files, set(cand_by_id))
    return {
        record_id: (base_by_id[record_id], cand_path)
        for record_id, cand_path in cand_by_id.items()
        if record_id in base_by_id
    }


def _cand_markdown_bytes(state: MemoryState, cand_path: str) -> bytes | None:
    md_path = f"{cand_path.removesuffix('.json')}.md"
    for old_md, new_md in state.moved_markdown.items():
        if new_md == md_path:
            return state.files.get(old_md)
    return None if md_path in state.removed else state.files.get(md_path)


def _owner_history_files(
    state: MemoryState, owner: Owner, rendered: Mapping[str, bytes]
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in (set(state.files) | set(rendered)) - state.removed:
        if owner_history_attempt(path, owner.id) is not None:
            raw = rendered.get(path, state.files.get(path))
            if raw is not None:
                files[path] = raw
    return files


def _scoped_sides(
    state: MemoryState,
    owner: Owner,
    rendered: Mapping[str, bytes],
    scoped: Mapping[str, tuple[str, str]],
) -> tuple[KnowledgeSide, KnowledgeSide]:
    assert state.base is not None
    base_files: dict[str, bytes] = {}
    cand_files: dict[str, bytes] = _owner_history_files(state, owner, rendered)
    if LAYOUT_MARKER_PATH in state.base.files:
        base_files[LAYOUT_MARKER_PATH] = state.base.files[LAYOUT_MARKER_PATH]
    cand_layout = rendered.get(LAYOUT_MARKER_PATH) or state.files.get(LAYOUT_MARKER_PATH)
    if cand_layout is not None:
        cand_files[LAYOUT_MARKER_PATH] = cand_layout
    for base_path, cand_path in scoped.values():
        base_files[base_path] = state.base.files[base_path]
        base_md = f"{base_path.removesuffix('.json')}.md"
        if base_md in state.base.files:
            base_files[base_md] = state.base.files[base_md]
        cand_files[cand_path] = rendered[cand_path]
        cand_md = _cand_markdown_bytes(state, cand_path)
        if cand_md is not None:
            cand_files[f"{cand_path.removesuffix('.json')}.md"] = cand_md
    base_side = KnowledgeSide.from_tree(
        "scoped base", "scoped-base", KnowledgeTree(label="scoped base", files=base_files)
    )
    cand_side = KnowledgeSide.from_tree(
        "scoped candidate",
        "scoped-candidate",
        KnowledgeTree(label="scoped candidate", files=cand_files),
    )
    return base_side, cand_side
