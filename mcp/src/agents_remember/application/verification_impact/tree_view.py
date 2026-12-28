"""Zero-SQLite tree-backed :class:`FormalGraphView` adapter.

Builds directly from a :class:`KnowledgeSide` or :class:`KnowledgeTree` (reusing ``CallParsePool``
when provided), preserving every parse problem as an explicit :class:`FormalGraphProblem` so
gate and curation-bundle callers never touch SQLite and never hide unreadable inputs.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from typing import Any

from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.verification_impact._normalize import (
    assumption_node,
    claim_node,
    guarantee_node,
    normalize_path,
    package_node,
    path_matches_target,
)
from agents_remember.memory_quality.knowledge_validator import CallParsePool, KnowledgeTree
from agents_remember.memory_quality.knowledge_validator.parsed import parse_tree
from agents_remember.models.knowledge_files.formal import formal_bytes_sha256
from agents_remember.models.knowledge_files.history_product import (
    record_content_digest,
    stored_record_document,
)
from agents_remember.models.knowledge_files.records import (
    AssumptionRecord,
    FamilyRecord,
    FormalClaimRecord,
    InvariantRecord,
    KnowledgeRecord,
    ProofPackageRecord,
    record_status,
)
from agents_remember.models.knowledge_files.sidecars import FileSidecar
from agents_remember.models.verification.graph import (
    FormalAssumptionNode,
    FormalClaimNode,
    FormalGraphProblem,
    FormalGuaranteeNode,
    FormalPackageNode,
)

__all__ = ["TreeFormalGraphView"]


class TreeFormalGraphView:
    """In-memory zero-SQLite :class:`FormalGraphView` over one exact memory tree."""

    def __init__(
        self,
        *,
        files: Mapping[str, bytes],
        records: Mapping[str, tuple[str, KnowledgeRecord]],
        invariant_anchors: Mapping[str, frozenset[str]],
        problems: tuple[FormalGraphProblem, ...] = (),
        read_source_bytes: Callable[[str], bytes | None] | None = None,
    ) -> None:
        self._files = files
        self._problems = problems
        self._read_source_bytes = read_source_bytes
        self._packages: dict[str, FormalPackageNode] = {}
        self._claims: dict[str, FormalClaimNode] = {}
        self._guarantees: dict[str, FormalGuaranteeNode] = {}
        self._assumptions: dict[str, FormalAssumptionNode] = {}
        self._record_digests: dict[str, tuple[int, str, str]] = {}
        self._by_code_path: dict[str, set[str]] = defaultdict(set)
        self._by_target: dict[str, set[str]] = defaultdict(set)
        self._by_assumption: dict[str, set[str]] = defaultdict(set)
        self._downstream: dict[str, set[str]] = defaultdict(set)
        self._index_records(records, invariant_anchors)
        self._build_reverse_maps()

    def _index_records(
        self,
        records: Mapping[str, tuple[str, KnowledgeRecord]],
        invariant_anchors: Mapping[str, frozenset[str]],
    ) -> None:
        families: list[tuple[FamilyRecord, dict[str, Any]]] = []
        for record_id, (path, record) in sorted(records.items()):
            doc = stored_record_document(record)
            revision = getattr(record, "revision", 1)
            self._record_digests[record_id] = (
                int(revision) if isinstance(revision, int) else 1,
                record_status(record),
                record_content_digest(doc),
            )
            if isinstance(record, ProofPackageRecord):
                self._packages[record_id] = package_node(path, record)
            elif isinstance(record, FormalClaimRecord):
                self._claims[record_id] = claim_node(path, record)
            elif isinstance(record, InvariantRecord):
                anchors = invariant_anchors.get(record_id, frozenset())
                self._guarantees[record_id] = guarantee_node(record, doc, anchors)
            elif isinstance(record, FamilyRecord):
                families.append((record, doc))
            elif isinstance(record, AssumptionRecord):
                self._assumptions[record_id] = assumption_node(record, doc)
        for family, doc in families:
            member_anchors = {
                anchor
                for member_id in family.members
                for anchor in invariant_anchors.get(member_id, frozenset())
            }
            self._guarantees[family.id] = guarantee_node(family, doc, member_anchors)

    def _build_reverse_maps(self) -> None:
        for claim in self._claims.values():
            self._by_target[claim.target_id].add(claim.id)
            for path in claim.code_scope:
                self._by_code_path[path].add(claim.id)
            target = self._guarantees.get(claim.target_id)
            if target is not None:
                for anchor_path in target.anchor_paths:
                    self._by_code_path[anchor_path].add(claim.id)
            for asm_id in claim.assumptions:
                self._by_assumption[asm_id].add(claim.id)
            for dep_id in claim.depends_on_claims:
                self._downstream[dep_id].add(claim.id)

    @classmethod
    def from_knowledge_side(
        cls,
        side: KnowledgeSide,
        *,
        read_source_bytes: Callable[[str], bytes | None] | None = None,
    ) -> TreeFormalGraphView:
        """Build from an already-parsed :class:`KnowledgeSide` with zero SQLite reads."""

        records = {
            rid: (indexed.path, indexed.record) for rid, indexed in side.parsed.records.items()
        }
        anchors: dict[str, set[str]] = defaultdict(set)
        for indexed_entry in side.parsed.entries.values():
            anchors[indexed_entry.entry.invariant].add(normalize_path(indexed_entry.path))
        problems = tuple(
            FormalGraphProblem(input=path, detail=detail)
            for path, detail in sorted(side.parsed.problems)
        )
        return cls(
            files=side.files,
            records=records,
            invariant_anchors={k: frozenset(v) for k, v in anchors.items()},
            problems=problems,
            read_source_bytes=read_source_bytes,
        )

    @classmethod
    def from_tree(
        cls,
        tree: KnowledgeTree,
        *,
        shared_parses: CallParsePool | None = None,
    ) -> TreeFormalGraphView:
        """Build directly from a :class:`KnowledgeTree`, reusing ``shared_parses`` if supplied."""

        parsed = parse_tree(tree) if shared_parses is None else shared_parses.parsed_tree(tree)
        records = {rf.record.id: (rf.path, rf.record) for rf in parsed.records}
        anchors: dict[str, set[str]] = defaultdict(set)
        for sf in parsed.sidecars:
            if not isinstance(sf.sidecar, FileSidecar):
                continue
            default_path = normalize_path(sf.sidecar.path)
            for entry in (*sf.sidecar.realizes, *(sf.sidecar.proves or ())):
                entry_path = (
                    normalize_path(entry.anchor.path) if entry.anchor.path else default_path
                )
                anchors[entry.invariant].add(entry_path)
        problems = tuple(
            FormalGraphProblem(
                input=problem.path,
                detail=f"{problem.field}: {problem.message}" if problem.field else problem.message,
            )
            for problem in parsed.problems
        )
        return cls(
            files=tree.files,
            records=records,
            invariant_anchors={k: frozenset(v) for k, v in anchors.items()},
            problems=problems,
        )

    def problems(self) -> tuple[FormalGraphProblem, ...]:
        return self._problems

    def all_claims(self) -> tuple[FormalClaimNode, ...]:
        return tuple(self._claims[cid] for cid in sorted(self._claims))

    def all_packages(self) -> tuple[FormalPackageNode, ...]:
        return tuple(self._packages[pid] for pid in sorted(self._packages))

    def claim(self, claim_id: str) -> FormalClaimNode | None:
        return self._claims.get(claim_id)

    def package(self, package_id: str) -> FormalPackageNode | None:
        return self._packages.get(package_id)

    def guarantee(self, target_id: str) -> FormalGuaranteeNode | None:
        return self._guarantees.get(target_id)

    def assumption(self, assumption_id: str) -> FormalAssumptionNode | None:
        return self._assumptions.get(assumption_id)

    def record_revision_digest(self, record_id: str) -> tuple[int, str, str] | None:
        return self._record_digests.get(record_id)

    def claims_for_code_paths(self, paths: Collection[str]) -> tuple[str, ...]:
        normalized = {normalize_path(p) for p in paths if p}
        if not normalized:
            return ()
        matched: set[str] = set()
        for path in normalized:
            matched.update(self._by_code_path.get(path, ()))
        for asm_id, asm_node in self._assumptions.items():
            if any(
                path_matches_target(changed, target)
                for changed in normalized
                for target in asm_node.linked_code_paths
            ):
                matched.update(self._by_assumption.get(asm_id, ()))
        return tuple(sorted(matched))

    def claims_for_targets(self, target_ids: Collection[str]) -> tuple[str, ...]:
        matched: set[str] = set()
        for target_id in target_ids:
            matched.update(self._by_target.get(target_id, ()))
        return tuple(sorted(matched))

    def claims_for_assumptions(self, assumption_ids: Collection[str]) -> tuple[str, ...]:
        matched: set[str] = set()
        for asm_id in assumption_ids:
            matched.update(self._by_assumption.get(asm_id, ()))
        return tuple(sorted(matched))

    def downstream_claims(self, claim_ids: Collection[str]) -> tuple[str, ...]:
        matched: set[str] = set()
        for claim_id in claim_ids:
            matched.update(self._downstream.get(claim_id, ()))
        return tuple(sorted(matched))

    def formal_source_sha256(self, path: str) -> str | None:
        raw = self._files.get(path)
        if raw is None and self._read_source_bytes is not None:
            raw = self._read_source_bytes(path)
        return None if raw is None else formal_bytes_sha256(raw)
