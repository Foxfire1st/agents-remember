"""Indexed SQLite-backed :class:`FormalGraphView` adapter with zero whole-repo deserialization.

Queries ``ix_formal_package``, ``ix_formal_claim``, ``ix_formal_edge`` (via
``ix_formal_edge_target``), ``ix_record``, ``ix_entry``, ``ix_member``, and ``ix_link``
selectively on demand so single-file and targeted impact queries never load unrelated records.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from agents_remember.application.verification_impact._normalize import (
    ancestor_routes,
    assumption_node,
    claim_node,
    guarantee_node,
    normalize_path,
    package_node,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git_bytes,
)
from agents_remember.memory.knowledge_index import KnowledgeIndex
from agents_remember.models.knowledge_files.formal import formal_bytes_sha256
from agents_remember.models.knowledge_files.history_product import record_content_digest
from agents_remember.models.knowledge_files.records import (
    AssumptionRecord,
    FamilyRecord,
    FormalClaimRecord,
    InvariantRecord,
    ProofPackageRecord,
)
from agents_remember.models.verification.graph import (
    FormalAssumptionNode,
    FormalClaimNode,
    FormalGraphProblem,
    FormalGuaranteeNode,
    FormalPackageNode,
)

if TYPE_CHECKING:
    from agents_remember.application.knowledge_reader.selection import ReaderSelection

__all__ = ["SqliteFormalGraphView"]

SourceBytesReader = Callable[[str], bytes | None]


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def _like_escape(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _git_tree_source_reader(repository: Path, tree_id: str) -> SourceBytesReader:
    """Read one exact formal-source file from a Git tree object on demand."""

    def _read(path: str) -> bytes | None:
        try:
            result = run_git_bytes(
                repository,
                ["cat-file", "blob", f"{tree_id}:{path}"],
                GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    return _read


def _selection_source_reader(selection: ReaderSelection) -> SourceBytesReader:
    """Read one exact formal-source file on demand without scanning the memory tree."""

    def _read(path: str) -> bytes | None:
        memory_root = selection.memory_root
        if memory_root is not None:
            candidate = memory_root / path
            try:
                return candidate.read_bytes() if candidate.is_file() else None
            except OSError:
                return None
        revision = selection.revision
        if revision is None:
            return None
        try:
            result = run_git_bytes(
                selection.memory_repository,
                ["cat-file", "blob", f"{revision}:{path}"],
                GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    return _read


class SqliteFormalGraphView:
    """Targeted SQLite :class:`FormalGraphView` over an opened :class:`KnowledgeIndex`."""

    def __init__(
        self,
        index: KnowledgeIndex,
        *,
        read_source_bytes: SourceBytesReader | None = None,
    ) -> None:
        self._index = index
        self._read_source_bytes = read_source_bytes
        self._extra_problems: list[FormalGraphProblem] = []
        self._packages: dict[str, FormalPackageNode | None] = {}
        self._claims: dict[str, FormalClaimNode | None] = {}
        self._guarantees: dict[str, FormalGuaranteeNode | None] = {}
        self._assumptions: dict[str, FormalAssumptionNode | None] = {}
        self._record_digests: dict[str, tuple[int, str, str] | None] = {}
        self._source_hashes: dict[str, str | None] = {}
        self._declared_source_hashes: dict[str, str] | None = None

    @classmethod
    def from_selection(cls, selection: ReaderSelection) -> SqliteFormalGraphView:
        """Construct a targeted view for one :class:`ReaderSelection`."""

        return cls(selection.index, read_source_bytes=_selection_source_reader(selection))

    @classmethod
    def from_directory(cls, index: KnowledgeIndex, memory_root: Path) -> SqliteFormalGraphView:
        """Construct a view reading raw formal sources directly from ``memory_root``."""

        def _read(path: str) -> bytes | None:
            candidate = memory_root / path
            try:
                return candidate.read_bytes() if candidate.is_file() else None
            except OSError:
                return None

        return cls(index, read_source_bytes=_read)

    @classmethod
    def from_git_tree(
        cls, index: KnowledgeIndex, memory_repository: Path, tree_id: str
    ) -> SqliteFormalGraphView:
        """Construct a view reading raw formal sources directly from Git tree ``tree_id``."""

        return cls(index, read_source_bytes=_git_tree_source_reader(memory_repository, tree_id))

    def has_formal_claims(self) -> bool:
        """Return True when ``ix_formal_claim`` holds at least one claim row (O(1) probe)."""

        return bool(self._index.query_rows("SELECT 1 FROM ix_formal_claim LIMIT 1"))

    def guarantee_ids(self) -> tuple[tuple[str, Literal["invariant", "family"]], ...]:
        """Return live ``(id, kind)`` pairs for all invariants and families in index order."""

        rows = self._index.query_rows(
            "SELECT id, kind FROM ix_record "
            "WHERE kind IN ('invariant', 'family') AND status != 'retired' ORDER BY id"
        )
        return tuple(
            (str(rid), "family" if str(kind) == "family" else "invariant") for rid, kind in rows
        )

    def problems(self) -> tuple[FormalGraphProblem, ...]:
        indexed = tuple(
            FormalGraphProblem(input=path, detail=detail)
            for path, detail in sorted(self._index.state.problems)
        )
        return (*indexed, *self._extra_problems)

    def all_claims(self) -> tuple[FormalClaimNode, ...]:
        rows = self._index.query_rows("SELECT id, path, document FROM ix_formal_claim ORDER BY id")
        loaded: list[FormalClaimNode] = []
        for claim_id, path, raw_doc in rows:
            cid = str(claim_id)
            if cid not in self._claims:
                self._claims[cid] = self._parse_claim(cid, str(path), str(raw_doc))
            node = self._claims[cid]
            if node is not None:
                loaded.append(node)
        return tuple(loaded)

    def claim(self, claim_id: str) -> FormalClaimNode | None:
        if claim_id in self._claims:
            return self._claims[claim_id]
        rows = self._index.query_rows(
            "SELECT path, document FROM ix_formal_claim WHERE id = ?",
            (claim_id,),
        )
        if not rows:
            self._claims[claim_id] = None
            return None
        path, raw_doc = rows[0]
        node = self._parse_claim(claim_id, str(path), str(raw_doc))
        self._claims[claim_id] = node
        return node

    def package(self, package_id: str) -> FormalPackageNode | None:
        if package_id in self._packages:
            return self._packages[package_id]
        rows = self._index.query_rows(
            "SELECT path, document FROM ix_formal_package WHERE id = ?",
            (package_id,),
        )
        if not rows:
            self._packages[package_id] = None
            return None
        path, raw_doc = rows[0]
        node = self._parse_package(package_id, str(path), str(raw_doc))
        self._packages[package_id] = node
        return node

    def guarantee(self, target_id: str) -> FormalGuaranteeNode | None:
        if target_id in self._guarantees:
            return self._guarantees[target_id]
        rows = self._index.query_rows(
            "SELECT kind, path, document FROM ix_record WHERE id = ? "
            "AND kind IN ('invariant', 'family')",
            (target_id,),
        )
        if not rows:
            self._guarantees[target_id] = None
            return None
        kind, path, raw_doc = str(rows[0][0]), str(rows[0][1]), str(rows[0][2])
        node = self._parse_guarantee(target_id, kind, path, raw_doc)
        self._guarantees[target_id] = node
        return node

    def assumption(self, assumption_id: str) -> FormalAssumptionNode | None:
        if assumption_id in self._assumptions:
            return self._assumptions[assumption_id]
        rows = self._index.query_rows(
            "SELECT path, document FROM ix_record WHERE id = ? AND kind = 'assumption'",
            (assumption_id,),
        )
        if not rows:
            self._assumptions[assumption_id] = None
            return None
        path, raw_doc = str(rows[0][0]), str(rows[0][1])
        node = self._parse_assumption(assumption_id, path, raw_doc)
        self._assumptions[assumption_id] = node
        return node

    def record_revision_digest(self, record_id: str) -> tuple[int, str, str] | None:
        if record_id in self._record_digests:
            return self._record_digests[record_id]
        rows = self._index.query_rows(
            "SELECT revision, status, document FROM ix_record WHERE id = ?",
            (record_id,),
        )
        if not rows:
            self._record_digests[record_id] = None
            return None
        rev, status, raw_doc = rows[0]
        try:
            doc = json.loads(str(raw_doc))
        except ValueError as error:
            self._extra_problems.append(FormalGraphProblem(record_id, str(error)))
            self._record_digests[record_id] = None
            return None
        result = (
            int(rev) if rev is not None else 1,
            str(status),
            record_content_digest(doc),
        )
        self._record_digests[record_id] = result
        return result

    def claims_for_code_paths(self, paths: Collection[str]) -> tuple[str, ...]:
        normalized = sorted({normalize_path(p) for p in paths if p})
        if not normalized:
            return ()
        ph = _placeholders(len(normalized))
        params = tuple(normalized)
        matched: set[str] = set()

        # 1. Direct code_scope edges (indexed via ix_formal_edge_target).
        for row in self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            f"WHERE target_kind = 'code_file' AND relation = 'code_scope' AND target_id IN ({ph})",
            params,
        ):
            matched.add(str(row[0]))

        # 2. Realization/proof anchors on covered invariants and families.
        inv_rows = self._index.query_rows(
            f"SELECT DISTINCT invariant FROM ix_entry WHERE path IN ({ph})",
            params,
        )
        inv_ids = sorted({str(row[0]) for row in inv_rows})
        if inv_ids:
            inv_ph = _placeholders(len(inv_ids))
            fam_rows = self._index.query_rows(
                f"SELECT DISTINCT family FROM ix_member WHERE invariant IN ({inv_ph})",
                tuple(inv_ids),
            )
            target_ids = sorted({*inv_ids, *(str(row[0]) for row in fam_rows)})
            matched.update(self.claims_for_targets(target_ids))

        # 3. Assumptions linked to changed files or ancestor routes (indexed via ix_link_target).
        route_candidates = sorted({route for p in normalized for route in ancestor_routes(p)})
        route_ph = _placeholders(len(route_candidates))
        asm_rows = self._index.query_rows(
            "SELECT DISTINCT source FROM ix_link "
            "WHERE source_kind = 'assumption' AND ("
            f"(target_kind IN ('anchor', 'code', 'file') AND target IN ({ph})) "
            f"OR (target_kind = 'route' AND target IN ({route_ph})))",
            (*params, *route_candidates),
        )
        asm_ids = sorted({str(row[0]) for row in asm_rows})
        if asm_ids:
            matched.update(self.claims_for_assumptions(asm_ids))

        return tuple(sorted(matched))

    def claims_for_targets(self, target_ids: Collection[str]) -> tuple[str, ...]:
        targets = sorted(set(target_ids))
        if not targets:
            return ()
        ph = _placeholders(len(targets))
        rows = self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            "WHERE relation = 'covers' AND target_kind IN ('invariant', 'family') "
            f"AND target_id IN ({ph}) ORDER BY claim_id",
            tuple(targets),
        )
        return tuple(str(row[0]) for row in rows)

    def claims_for_assumptions(self, assumption_ids: Collection[str]) -> tuple[str, ...]:
        asms = sorted(set(assumption_ids))
        if not asms:
            return ()
        ph = _placeholders(len(asms))
        rows = self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            "WHERE relation = 'assumption' AND target_kind = 'assumption' "
            f"AND target_id IN ({ph}) ORDER BY claim_id",
            tuple(asms),
        )
        return tuple(str(row[0]) for row in rows)

    def downstream_claims(self, claim_ids: Collection[str]) -> tuple[str, ...]:
        ids = sorted(set(claim_ids))
        if not ids:
            return ()
        ph = _placeholders(len(ids))
        rows = self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            "WHERE relation = 'depends_on_claim' AND target_kind = 'formal_claim' "
            f"AND target_id IN ({ph}) ORDER BY claim_id",
            tuple(ids),
        )
        return tuple(str(row[0]) for row in rows)

    def claims_for_package(self, package_id: str) -> tuple[str, ...]:
        """Return claim IDs backed by ``package_id`` via ``ix_formal_edge``."""

        rows = self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            "WHERE relation = 'package' AND target_kind = 'proof_package' "
            "AND target_id = ? ORDER BY claim_id",
            (package_id,),
        )
        return tuple(str(row[0]) for row in rows)

    def claims_for_folder(self, folder: str) -> tuple[str, ...]:
        """Return claim IDs scoped to ``folder`` or its descendants via SQLite indexes."""

        norm = normalize_path(folder)
        if norm == ".":
            rows = self._index.query_rows("SELECT id FROM ix_formal_claim ORDER BY id")
            return tuple(str(row[0]) for row in rows)
        like_pat = f"{_like_escape(norm)}/%"
        matched: set[str] = set()
        for row in self._index.query_rows(
            "SELECT DISTINCT claim_id FROM ix_formal_edge "
            "WHERE target_kind = 'code_file' AND relation = 'code_scope' "
            "AND (target_id = ? OR target_id LIKE ? ESCAPE '\\')",
            (norm, like_pat),
        ):
            matched.add(str(row[0]))
        inv_rows = self._index.query_rows(
            "SELECT DISTINCT invariant FROM ix_entry WHERE path = ? OR path LIKE ? ESCAPE '\\'",
            (norm, like_pat),
        )
        inv_ids = sorted({str(row[0]) for row in inv_rows})
        if inv_ids:
            inv_ph = _placeholders(len(inv_ids))
            fam_rows = self._index.query_rows(
                f"SELECT DISTINCT family FROM ix_member WHERE invariant IN ({inv_ph})",
                tuple(inv_ids),
            )
            matched.update(
                self.claims_for_targets(sorted({*inv_ids, *(str(row[0]) for row in fam_rows)}))
            )
        asm_ids = self.assumptions_for_scope((), folder=norm)
        if asm_ids:
            matched.update(self.claims_for_assumptions(asm_ids))
        return tuple(sorted(matched))

    def assumptions_for_scope(
        self,
        paths: Collection[str],
        *,
        target_ids: Collection[str] = (),
        folder: str | None = None,
    ) -> tuple[str, ...]:
        """Return assumption IDs linked to ``paths``, ``target_ids``, or ``folder`` via ``ix_link``."""

        matched: set[str] = set()
        normalized = sorted({normalize_path(p) for p in paths if p})
        if normalized:
            ph = _placeholders(len(normalized))
            route_candidates = sorted({route for p in normalized for route in ancestor_routes(p)})
            route_ph = _placeholders(len(route_candidates))
            for row in self._index.query_rows(
                "SELECT DISTINCT source FROM ix_link "
                "WHERE source_kind = 'assumption' AND ("
                f"(target_kind IN ('anchor', 'code', 'file') AND target IN ({ph})) "
                f"OR (target_kind = 'route' AND target IN ({route_ph})))",
                (*normalized, *route_candidates),
            ):
                matched.add(str(row[0]))
        targets = sorted(set(target_ids))
        if targets:
            t_ph = _placeholders(len(targets))
            for row in self._index.query_rows(
                "SELECT DISTINCT source FROM ix_link "
                "WHERE source_kind = 'assumption' AND target_kind = 'record' "
                f"AND target IN ({t_ph})",
                tuple(targets),
            ):
                matched.add(str(row[0]))
        if folder is not None and folder.strip():
            norm_folder = normalize_path(folder)
            if norm_folder == ".":
                for row in self._index.query_rows(
                    "SELECT DISTINCT source FROM ix_link WHERE source_kind = 'assumption'"
                ):
                    matched.add(str(row[0]))
            else:
                like_pat = f"{_like_escape(norm_folder)}/%"
                ancestors = ancestor_routes(norm_folder)
                anc_ph = _placeholders(len(ancestors))
                for row in self._index.query_rows(
                    "SELECT DISTINCT source FROM ix_link "
                    "WHERE source_kind = 'assumption' AND ("
                    "(target_kind IN ('anchor', 'code', 'file', 'route') "
                    "AND (target = ? OR target LIKE ? ESCAPE '\\')) "
                    f"OR (target_kind = 'route' AND target IN ({anc_ph})))",
                    (norm_folder, like_pat, *ancestors),
                ):
                    matched.add(str(row[0]))
        return tuple(sorted(matched))

    def formal_source_sha256(self, path: str) -> str | None:
        if path in self._source_hashes:
            return self._source_hashes[path]
        if self._read_source_bytes is not None:
            raw = self._read_source_bytes(path)
            digest = None if raw is None else formal_bytes_sha256(raw)
            self._source_hashes[path] = digest
            return digest
        if self._declared_source_hashes is None:
            self._declared_source_hashes = self._load_declared_source_hashes()
        digest = self._declared_source_hashes.get(path)
        self._source_hashes[path] = digest
        return digest

    def _load_declared_source_hashes(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for (raw_doc,) in self._index.query_rows("SELECT document FROM ix_formal_package"):
            try:
                doc = json.loads(str(raw_doc))
            except ValueError:
                continue
            for entry in doc.get("sourceFiles") or ():
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    sha = entry.get("sha256")
                    if isinstance(sha, str):
                        mapping[entry["path"]] = sha
        return mapping

    def _parse_claim(self, claim_id: str, path: str, raw_doc: str) -> FormalClaimNode | None:
        try:
            doc = json.loads(raw_doc)
            record = FormalClaimRecord.model_validate(doc)
        except (ValueError, ValidationError) as error:
            self._extra_problems.append(FormalGraphProblem(path, f"{claim_id}: {error}"))
            return None
        return claim_node(path, record)

    def _parse_package(self, package_id: str, path: str, raw_doc: str) -> FormalPackageNode | None:
        try:
            doc = json.loads(raw_doc)
            record = ProofPackageRecord.model_validate(doc)
        except (ValueError, ValidationError) as error:
            self._extra_problems.append(FormalGraphProblem(path, f"{package_id}: {error}"))
            return None
        return package_node(path, record)

    def _parse_guarantee(
        self, target_id: str, kind: str, path: str, raw_doc: str
    ) -> FormalGuaranteeNode | None:
        try:
            doc: dict[str, Any] = json.loads(raw_doc)
            record: InvariantRecord | FamilyRecord = (
                FamilyRecord.model_validate(doc)
                if kind == "family"
                else InvariantRecord.model_validate(doc)
            )
        except (ValueError, ValidationError) as error:
            self._extra_problems.append(FormalGraphProblem(path, f"{target_id}: {error}"))
            return None
        anchor_paths = self._anchor_paths_for(target_id, kind)
        return guarantee_node(record, doc, anchor_paths)

    def _anchor_paths_for(self, target_id: str, kind: str) -> list[str]:
        if kind == "invariant":
            rows = self._index.query_rows(
                "SELECT DISTINCT path FROM ix_entry WHERE invariant = ?",
                (target_id,),
            )
            return [str(row[0]) for row in rows]
        member_rows = self._index.query_rows(
            "SELECT invariant FROM ix_member WHERE family = ?",
            (target_id,),
        )
        members = [str(row[0]) for row in member_rows]
        if not members:
            return []
        ph = _placeholders(len(members))
        entry_rows = self._index.query_rows(
            f"SELECT DISTINCT path FROM ix_entry WHERE invariant IN ({ph})",
            tuple(members),
        )
        return [str(row[0]) for row in entry_rows]

    def _parse_assumption(
        self, assumption_id: str, path: str, raw_doc: str
    ) -> FormalAssumptionNode | None:
        try:
            doc: dict[str, Any] = json.loads(raw_doc)
            record = AssumptionRecord.model_validate(doc)
        except (ValueError, ValidationError) as error:
            self._extra_problems.append(FormalGraphProblem(path, f"{assumption_id}: {error}"))
            return None
        return assumption_node(record, doc)
