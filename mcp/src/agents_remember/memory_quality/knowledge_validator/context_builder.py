"""Upfront candidate-first assembly of frozen :class:`ValidationContext` instances.

Every comparison base is parsed at most once per call through :class:`CallParsePool`, and only
when a candidate-side check actually needs it. Full base tree parsing and lenient base sidecar
parsing remain strictly separate so mislocated base sidecars are never dropped for carried-anchor
or unresolved-target checks.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.memory_quality.knowledge_census.checks import check_censuses
from agents_remember.memory_quality.knowledge_census.files import CensusTree, read_censuses
from agents_remember.memory_quality.knowledge_validator.family_routes import (
    RoutedFamily,
    family_route_states,
)
from agents_remember.memory_quality.knowledge_validator.parsed import (
    ParsedTree,
    SidecarFile,
    parse_file_sidecar_if_valid,
)
from agents_remember.memory_quality.knowledge_validator.registry import (
    AbsentFamilyRoute,
    AbsentSidecarAnchor,
    BaseAnchors,
    Finding,
    HistoryMismatch,
    OverviewScan,
    ValidationArtifacts,
    ValidationContext,
    anchor_key,
    base_anchors_from_sidecars,
    migration_state,
    sidecar_entries,
)
from agents_remember.memory_quality.knowledge_validator.rules_admission import (
    _base_record_ids,
    _entry_facts_from_sidecars,
)
from agents_remember.memory_quality.knowledge_validator.rules_history import (
    _anchors as _history_anchors,
)
from agents_remember.memory_quality.knowledge_validator.rules_history import (
    _governing_attempts_from_histories,
)
from agents_remember.memory_quality.knowledge_validator.rules_overviews import (
    is_overview,
    scan_overview,
)
from agents_remember.memory_quality.knowledge_validator.rules_routes import _base_families
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import CodeTree, KnowledgeTree
from agents_remember.models.knowledge_files.canonical import CanonicalFormatError
from agents_remember.models.knowledge_files.documents import history_path, parse_history_document
from agents_remember.models.knowledge_files.history import (
    HistoryFile,
    InvariantRow,
    RecordRow,
    is_closed_history,
)
from agents_remember.models.knowledge_files.history_writer_checks import reanchor_mismatches
from agents_remember.models.knowledge_files.records import (
    DecisionRecord,
    FamilyRecord,
    InvariantRecord,
)
from agents_remember.models.knowledge_files.shapes import (
    LEGACY_UNASSESSED,
    ROUTE_TARGET_PREFIX,
    Anchor,
    AnchorTarget,
    UnresolvedTarget,
)
from agents_remember.models.knowledge_files.sidecars import FileSidecar, RealizationEntry
from agents_remember.worktrees.sync_transaction_state import (
    SyncJournalReadError,
    SyncOperationRecord,
    SyncOperationStore,
)


@dataclass(frozen=True)
class _RawAbsentAnchor:
    sidecar: SidecarFile
    field: str
    path: str
    anchor: Anchor
    entry_id: str | None


class _CodePathMemo:
    """Strictly per-build memo over ``code.has_file`` / ``code.has_directory``."""

    def __init__(self, code: CodeTree) -> None:
        self._code = code
        self._files: dict[str, bool] = {}
        self._dirs: dict[str, bool] = {}

    def has_file(self, path: str) -> bool:
        cached = self._files.get(path)
        if cached is None:
            cached = self._code.has_file(path)
            self._files[path] = cached
        return cached

    def has_directory(self, path: str) -> bool:
        cached = self._dirs.get(path)
        if cached is None:
            cached = self._code.has_directory(path)
            self._dirs[path] = cached
        return cached


def _has_absent_link_targets(parsed: ParsedTree, code_memo: _CodePathMemo | None) -> bool:
    if code_memo is None:
        return False
    for record in parsed.records:
        for link in getattr(record.record, "links", ()):
            target = link.target
            if isinstance(target, Anchor):
                if target.path is not None and not code_memo.has_file(target.path):
                    return True
            elif (
                isinstance(target, str)
                and target.startswith(ROUTE_TARGET_PREFIX)
                and not code_memo.has_directory(target.removeprefix(ROUTE_TARGET_PREFIX))
            ):
                return True
    return False


def _has_live_unassessed(parsed: ParsedTree) -> bool:
    for record_file in parsed.records:
        record = record_file.record
        if not isinstance(record, InvariantRecord | FamilyRecord | DecisionRecord):
            continue
        if record.admission != LEGACY_UNASSESSED:
            continue
        if isinstance(record, DecisionRecord) or record.status != "retired":
            return True
    return False


def _raw_absent_sidecar_anchors(
    parsed: ParsedTree, code_memo: _CodePathMemo | None
) -> list[_RawAbsentAnchor]:
    if code_memo is None:
        return []
    found: list[_RawAbsentAnchor] = []
    for sidecar in parsed.sidecars:
        for number, reference in sidecar.sidecar.references.items():
            for index, target in enumerate(reference.targets):
                if not isinstance(target, AnchorTarget):
                    continue
                path = target.anchor.path or sidecar.sidecar.path
                if not code_memo.has_file(path):
                    found.append(
                        _RawAbsentAnchor(
                            sidecar=sidecar,
                            field=f"references.{number}.targets.{index}.anchor.path",
                            path=path,
                            anchor=target.anchor,
                            entry_id=None,
                        )
                    )
        for entry in sidecar_entries(sidecar):
            path = sidecar.sidecar.path
            if not code_memo.has_file(path):
                kind = "realizes" if isinstance(entry, RealizationEntry) else "proves"
                found.append(
                    _RawAbsentAnchor(
                        sidecar=sidecar,
                        field=f"{kind}.{entry.id}.anchor",
                        path=path,
                        anchor=entry.anchor,
                        entry_id=entry.id,
                    )
                )
    return found


def _has_unresolved_targets(parsed: ParsedTree) -> bool:
    for sidecar in parsed.sidecars:
        for reference in sidecar.sidecar.references.values():
            for target in reference.targets:
                if isinstance(target, UnresolvedTarget):
                    return True
    return False


def _is_closed_in_tree(
    tree: KnowledgeTree,
    path: str,
    candidate_bytes: bytes | None,
    candidate_closed: bool,
) -> bool:
    data = tree.get(path)
    if data is None:
        return False
    if data == candidate_bytes:
        return candidate_closed
    return is_closed_history(data)


def _checked_histories(
    candidate: KnowledgeTree,
    parsed: ParsedTree,
    *,
    leaf_publication: bool,
    closed_before: tuple[KnowledgeTree, ...],
) -> tuple[tuple[str, HistoryFile], ...]:
    checked: list[tuple[str, HistoryFile]] = []
    for path, history in parsed.histories:
        if not history.closed:
            checked.append((path, history))
        elif leaf_publication:
            cand_bytes = candidate.get(path)
            if not any(
                _is_closed_in_tree(tree, path, cand_bytes, history.closed) for tree in closed_before
            ):
                checked.append((path, history))
    return tuple(checked)


def _raw_history_mismatches(
    parsed: ParsedTree,
    checked: tuple[tuple[str, HistoryFile], ...],
) -> list[tuple[str, InvariantRow, tuple[str, ...]]]:
    if not any(isinstance(row, InvariantRow) for _path, history in checked for row in history.rows):
        return []
    anchors = _history_anchors(
        tuple(one.sidecar for one in parsed.sidecars if isinstance(one.sidecar, FileSidecar))
    )
    governing = _governing_attempts_from_histories(parsed.histories)
    found: list[tuple[str, InvariantRow, tuple[str, ...]]] = []
    for path, history in checked:
        for row in history.rows:
            if not isinstance(row, InvariantRow):
                continue
            if governing[history.owner_id, row.subject] != history.attempt_number:
                continue
            mismatched = reanchor_mismatches(row, anchors)
            if mismatched:
                found.append((path, row, tuple(mismatched)))
    return found


def _parent_agreed(
    tree: KnowledgeTree,
    path: str,
    row: InvariantRow,
    parent_anchors: dict[str, Anchor],
) -> bool:
    data = tree.get(path)
    if data is None:
        return False
    try:
        history = parse_history_document(path, data.decode("utf-8"))
    except (UnicodeDecodeError, CanonicalFormatError, ValueError):
        return False
    return history.row_about(row.subject) == row and not reanchor_mismatches(row, parent_anchors)


def _collect_cached_base_missing_md(
    cached: ParsedTree, missing: set[str], referencing: set[str]
) -> None:
    for sidecar in cached.sidecars:
        if (
            isinstance(sidecar.sidecar, FileSidecar)
            and sidecar.markdown_path not in cached.markdown
        ):
            missing.add(sidecar.path)
            if sidecar.sidecar.references:
                referencing.add(sidecar.path)


def _has_utf8_markdown(base: KnowledgeTree, markdown_path: str) -> bool:
    md_bytes = base.files.get(markdown_path)
    if md_bytes is None:
        return False
    try:
        md_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _collect_targeted_base_missing_md(
    candidate: KnowledgeTree,
    base: KnowledgeTree,
    missing_md_sidecars: list[SidecarFile],
    missing: set[str],
    referencing: set[str],
) -> None:
    for sidecar in missing_md_sidecars:
        if _has_utf8_markdown(base, sidecar.markdown_path):
            continue
        base_bytes = base.files.get(sidecar.path)
        if base_bytes is None:
            continue
        if base_bytes == candidate.files.get(sidecar.path):
            missing.add(sidecar.path)
            if sidecar.sidecar.references:
                referencing.add(sidecar.path)
            continue
        base_sidecar = parse_file_sidecar_if_valid(sidecar.path, base_bytes)
        if base_sidecar is not None:
            missing.add(sidecar.path)
            if base_sidecar.references:
                referencing.add(sidecar.path)


def _base_sidecars_without_markdown(
    candidate: KnowledgeTree,
    missing_md_sidecars: list[SidecarFile],
    bases: tuple[KnowledgeTree, ...],
    pool: CallParsePool,
) -> tuple[frozenset[str], frozenset[str]]:
    if not missing_md_sidecars or not bases:
        return frozenset(), frozenset()
    missing: set[str] = set()
    referencing: set[str] = set()
    for base in bases:
        cached = pool.peek_parsed_tree(base)
        if cached is not None:
            _collect_cached_base_missing_md(cached, missing, referencing)
        else:
            _collect_targeted_base_missing_md(
                candidate, base, missing_md_sidecars, missing, referencing
            )
    return frozenset(missing), frozenset(referencing)


def _raw_absent_routes(
    route_families: tuple[RoutedFamily, ...],
    code_memo: _CodePathMemo | None,
    *,
    conversion: bool,
) -> list[tuple[RoutedFamily, int, str]]:
    if code_memo is None or conversion:
        return []
    return [
        (family, index, route)
        for family in route_families
        if not family.state.retired
        for index, route in enumerate(family.state.family.routes)
        if not code_memo.has_directory(route)
    ]


def _collect_base_route_facts(
    bases: tuple[KnowledgeTree, ...],
) -> tuple[set[tuple[str, str]], frozenset[str]]:
    carried_routes: set[tuple[str, str]] = set()
    routeless_ids: set[str] = set()
    for base_family in _base_families(bases):
        for route in base_family.routes:
            carried_routes.add((base_family.id, route))
        if (
            not base_family.routes
            and base_family.admission == LEGACY_UNASSESSED
            and base_family.status != "retired"
        ):
            routeless_ids.add(base_family.id)
    return carried_routes, frozenset(routeless_ids)


def _absent_and_routeless(
    route_families: tuple[RoutedFamily, ...],
    bases: tuple[KnowledgeTree, ...],
    code: CodeTree | None,
    code_memo: _CodePathMemo | None,
    *,
    conversion: bool,
) -> tuple[tuple[AbsentFamilyRoute, ...], frozenset[str]]:
    raw_absent = _raw_absent_routes(route_families, code_memo, conversion=conversion)
    has_unassigned = any(
        family.state.unassigned and not family.state.retired for family in route_families
    )
    if not bases or (not raw_absent and not has_unassigned):
        carried_routes: set[tuple[str, str]] = set()
        routeless_ids: frozenset[str] = frozenset()
    else:
        carried_routes, routeless_ids = _collect_base_route_facts(bases)
    absent_routes = (
        ()
        if code is None
        else tuple(
            AbsentFamilyRoute(
                family, index, route, (family.id, route) in carried_routes, code.label
            )
            for family, index, route in raw_absent
        )
    )
    return absent_routes, routeless_ids


def _retired_record_ids(parsed: ParsedTree) -> frozenset[str]:
    return frozenset(
        row.subject
        for _owner, history in parsed.histories
        for row in history.rows
        if isinstance(row, RecordRow) and row.disposition == "retired"
    )


def _census_findings_by_rule(
    candidate: KnowledgeTree,
    bases: Iterable[KnowledgeTree],
    record_ids: frozenset[str],
    census_tree: CensusTree,
) -> dict[str, tuple[Finding, ...]]:
    grouped: dict[str, list[Finding]] = defaultdict(list)
    for finding in check_censuses(
        candidate.files,
        bases=[base.files for base in bases],
        record_ids=record_ids,
        candidate_tree=census_tree,
    ):
        grouped[finding.rule].append(Finding(finding.path, finding.field, finding.message))
    return {rule: tuple(items) for rule, items in grouped.items()}


def _build_absent_sidecar_anchors(
    raw_absent_anchors: list[_RawAbsentAnchor],
    lenient_bases: tuple[tuple[SidecarFile, ...], ...] | None,
) -> tuple[BaseAnchors | None, tuple[AbsentSidecarAnchor, ...]]:
    if not raw_absent_anchors:
        return None, ()
    base_anchors = (
        base_anchors_from_sidecars(lenient_bases)
        if lenient_bases is not None
        else BaseAnchors(frozenset(), frozenset())
    )
    absent_sidecar_anchors = tuple(
        AbsentSidecarAnchor(
            sidecar=raw.sidecar.path,
            field=raw.field,
            path=raw.path,
            carried=(
                base_anchors.carries_reference(
                    raw.sidecar.path, anchor_key(raw.anchor, raw.sidecar)
                )
                if raw.entry_id is None
                else base_anchors.carries_entry(raw.entry_id, anchor_key(raw.anchor, raw.sidecar))
            ),
        )
        for raw in raw_absent_anchors
    )
    return base_anchors, absent_sidecar_anchors


def _build_history_mismatches(
    raw_mismatches: list[tuple[str, InvariantRow, tuple[str, ...]]],
    bases: tuple[KnowledgeTree, ...],
    lenient_bases: tuple[tuple[SidecarFile, ...], ...] | None,
) -> tuple[HistoryMismatch, ...]:
    if not (raw_mismatches and len(bases) > 1 and lenient_bases is not None):
        return tuple(
            HistoryMismatch(path=path, row=row, mismatched=mismatched, moved=False)
            for path, row, mismatched in raw_mismatches
        )
    parent_anchors = [
        _history_anchors(
            tuple(one.sidecar for one in sidecars if isinstance(one.sidecar, FileSidecar))
        )
        for sidecars in lenient_bases
    ]
    return tuple(
        HistoryMismatch(
            path=path,
            row=row,
            mismatched=mismatched,
            moved=any(
                _parent_agreed(base, path, row, anchors)
                for base, anchors in zip(bases, parent_anchors, strict=True)
            ),
        )
        for path, row, mismatched in raw_mismatches
    )


def _build_overview_scans(
    parsed: ParsedTree, *, leaf_publication: bool, conversion: bool
) -> dict[str, OverviewScan] | None:
    if not leaf_publication or conversion:
        return None
    return {
        path: scan_overview(parsed.markdown[path])
        for path in sorted(parsed.markdown)
        if is_overview(path)
    }


def _missing_markdown_sidecars(parsed: ParsedTree) -> list[SidecarFile]:
    return [
        sidecar
        for sidecar in parsed.sidecars
        if isinstance(sidecar.sidecar, FileSidecar) and sidecar.markdown_path not in parsed.markdown
    ]


def _parked_sync_crossing_path(directory: Path | None) -> str | None:
    """Return the single active journal-owned crossing history path for a parked sync worktree."""

    if directory is None or directory.name != "memory" or directory.parent.name != ".sync":
        return None
    worktree_group = directory.parent.parent
    try:
        record = SyncOperationStore(worktree_group).read()
    except (SyncJournalReadError, OSError, ValueError):
        return None
    if (
        not isinstance(record, SyncOperationRecord)
        or record.phase != "memory-resolution-required"
        or record.memory is None
        or not record.memory.crossingHistoryOwner
    ):
        return None
    try:
        if Path(record.memory.worktree).resolve() != directory.resolve():
            return None
    except OSError:
        return None
    return history_path(record.memory.crossingHistoryOwner)


def build_validation_context(  # noqa: PLR0913 -- mirrors validate_tree inputs plus frozen trees
    candidate: KnowledgeTree,
    *,
    bases: Sequence[KnowledgeTree] = (),
    code: CodeTree | None = None,
    conversion: bool = False,
    conversion_debt: bool = False,
    leaf_publication: bool = False,
    frozen: tuple[KnowledgeTree, ...] = (),
    shared_parses: CallParsePool | None = None,
    exempt_open_crossing: str | None = None,
) -> ValidationContext:
    """Assemble one immutable :class:`ValidationContext` with per-call single-parse reuse."""

    pool = shared_parses if shared_parses is not None else CallParsePool()
    base_tuple = tuple(bases)
    parsed = pool.parsed_tree(candidate)
    record_ids = frozenset(r.record.id for r in parsed.records) | parsed.unparsed_record_ids
    census_tree = read_censuses(candidate.files)
    route_families = family_route_states(parsed)
    code_memo = None if code is None else _CodePathMemo(code)

    needs_parsed_bases = bool(base_tuple) and (
        _has_absent_link_targets(parsed, code_memo) or _has_live_unassessed(parsed)
    )
    parsed_bases = tuple(pool.parsed_tree(b) for b in base_tuple) if needs_parsed_bases else None
    raw_absent_anchors = _raw_absent_sidecar_anchors(parsed, code_memo)
    checked_histories = _checked_histories(
        candidate, parsed, leaf_publication=leaf_publication, closed_before=(*base_tuple, *frozen)
    )
    raw_mismatches = _raw_history_mismatches(parsed, checked_histories)
    needs_lenient = bool(base_tuple) and (
        bool(raw_absent_anchors)
        or _has_unresolved_targets(parsed)
        or (len(base_tuple) > 1 and bool(raw_mismatches))
    )
    lenient_bases = tuple(pool.lenient_sidecars(b) for b in base_tuple) if needs_lenient else None
    base_anchors, absent_sidecar_anchors = _build_absent_sidecar_anchors(
        raw_absent_anchors, lenient_bases
    )
    absent_routes, base_routeless_ids = _absent_and_routeless(
        route_families, base_tuple, code, code_memo, conversion=conversion
    )
    artifacts = ValidationArtifacts(
        migration=migration_state(candidate, census_tree=census_tree),
        route_families=route_families,
        record_ids=record_ids,
        census_findings_by_rule=_census_findings_by_rule(
            candidate, base_tuple, record_ids, census_tree
        ),
        base_record_ids=_base_record_ids(base_tuple),
        admission_entry_facts=_entry_facts_from_sidecars(parsed.sidecars),
        retired_record_ids=_retired_record_ids(parsed),
        parsed_bases=parsed_bases,
        lenient_base_sidecars=lenient_bases,
        base_anchors=base_anchors,
        absent_sidecar_anchors=absent_sidecar_anchors,
        base_sidecars_without_markdown=_base_sidecars_without_markdown(
            candidate, _missing_markdown_sidecars(parsed), base_tuple, pool
        ),
        absent_routes=absent_routes,
        base_routeless_family_ids=base_routeless_ids,
        checked_histories=checked_histories,
        history_mismatches=_build_history_mismatches(raw_mismatches, base_tuple, lenient_bases),
        overview_scans=_build_overview_scans(
            parsed, leaf_publication=leaf_publication, conversion=conversion
        ),
        reference_observations=(
            None if code is None else pool.observations_for(candidate, parsed.sidecars, code)
        ),
    )
    resolved_exempt = (
        exempt_open_crossing
        if exempt_open_crossing is not None
        else _parked_sync_crossing_path(candidate.source_directory)
    )
    return ValidationContext(
        candidate=candidate,
        parsed=parsed,
        bases=base_tuple,
        code=code,
        conversion=conversion,
        conversion_debt=conversion_debt,
        leaf_publication=leaf_publication,
        frozen=frozen,
        artifacts=artifacts,
        exempt_open_crossing=resolved_exempt,
    )


__all__ = ["build_validation_context"]
