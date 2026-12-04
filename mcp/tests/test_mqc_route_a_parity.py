"""Golden parity tests for MQC Route A shared parsing, in-memory proof coverage, and net_stale_entries reuse."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.knowledge_currentness.observe import (
    CodeTree as ObsCodeTree,
)
from agents_remember.application.knowledge_currentness.observe import open_code_tree
from agents_remember.application.knowledge_gate import gate as gate_mod
from agents_remember.application.knowledge_gate import landing as landing_mod
from agents_remember.application.knowledge_proofs import (
    invariants_without_proof,
    invariants_without_proof_from_parsed,
)
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.memory_quality import controller, knowledge_inputs
from agents_remember.application.memory_scope import MemoryScope, MemoryScopeIdentity
from agents_remember.errors import MemoryCandidatePairError
from agents_remember.kernel.coordination_context.models import StorageSettings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.memory.knowledge_index import build as index_build
from agents_remember.memory.knowledge_index import git_tree_snapshot
from agents_remember.memory_quality import converted_check as converted_check_mod
from agents_remember.memory_quality import reference_anchors
from agents_remember.memory_quality.check import DRIFT_CHECK_NAME
from agents_remember.memory_quality.knowledge_validator import CallParsePool, KnowledgeTree
from agents_remember.memory_quality.knowledge_validator import shared_parses as shared_parses_mod
from agents_remember.memory_quality.knowledge_validator.parsed import parse_tree
from agents_remember.memory_quality.knowledge_validator.trees import (
    CodePathSet,
    knowledge_tree_from_directory,
)
from agents_remember.memory_quality.source_files import QualitySourceFiles
from agents_remember.memory_quality.style.citations import extents as extents_mod
from agents_remember.memory_quality.style.document_shape import tables
from agents_remember.models.knowledge_files import history_path
from agents_remember.models.knowledge_files.anchor_content import content_identity
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.knowledge_files.history import (
    CoveredEntry,
    InvariantRow,
    empty_history,
)
from agents_remember.models.knowledge_files.shapes import Anchor
from agents_remember.models.lifecycles.memory_candidate import MemoryCandidatePairIdentity
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import load_contract
from knowledge_validator_test_support import (
    DIRECT_LANDING_SIDECAR,
    encode,
    fixture_tree_files,
    invariant_document,
    invariant_path,
)
from knowledge_writer_test_support import (
    BASE_INVARIANT,
    BASE_REALIZATION,
    CODE_FILE,
    LEAF_ID,
    build_world,
    commit_all,
    git,
)


class _NoCachePool(CallParsePool):
    """Test-only non-caching pool baseline to prove byte-identical Route A parity."""

    def parsed_tree(self, mem_tree: KnowledgeTree) -> Any:
        return parse_tree(mem_tree)

    def lenient_sidecars(self, mem_tree: KnowledgeTree) -> Any:
        return shared_parses_mod.parse_sidecars_leniently(mem_tree)

    def observations_for(self, _candidate: KnowledgeTree, sidecars: Any, source: Any) -> Any:
        return reference_anchors.observations_of(sidecars, source)

    def working_candidate(self, _memory_root: Path) -> None:
        return None


def _write_git_memory(root: Path, files: dict[str, bytes]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(root, "init")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    commit_all(root, "init memory")


def _rich_proof_coverage_files() -> tuple[dict[str, bytes], dict[str, Any]]:
    files = fixture_tree_files()
    base_sc = json.loads(files[DIRECT_LANDING_SIDECAR].decode("utf-8"))

    # (a) live unproven invariant (status=None) with handoff evidence
    inv_unproven = invariant_document("INV-NPRF01")
    inv_unproven["origin"]["handoff"] = {
        "evidence": ["tests/test_alpha.py::TestA::test_one and tests/test_beta.py::test_two"]
    }
    files[invariant_path("INV-NPRF01", "unproven-live")] = encode(inv_unproven)

    # (b) live unproven invariants with legacy status="accepted" and "proposed"
    for inv_id, slug, status in (
        ("INV-ACPT01", "legacy-accepted", "accepted"),
        ("INV-PRPS01", "legacy-proposed", "proposed"),
        ("INV-RETR01", "retired-unproven", "retired"),
    ):
        doc = invariant_document(inv_id)
        doc["status"] = status
        files[invariant_path(inv_id, slug)] = encode(doc)

    # (d) proven live invariant (excluded from unproven)
    files[invariant_path("INV-PRVN01", "proven-live")] = encode(invariant_document("INV-PRVN01"))
    files["onboarding/mcp/tests/test_proves_live.py.json"] = encode(
        {
            "schema": "ar-onboarding-file/v1",
            "path": "mcp/tests/test_proves_live.py",
            "references": {},
            "realizes": [],
            "proves": [
                {
                    "id": "PRF-PRVN01",
                    "invariant": "INV-PRVN01",
                    "facet": "proves live invariant",
                    "anchor": base_sc["realizes"][0]["anchor"],
                    "origin": base_sc["realizes"][0]["origin"],
                }
            ],
        }
    )

    # (f) non-canonical valid JSON file (must NOT mark index partial!)
    inv_noncanon = invariant_document("INV-NCAN01")
    files[invariant_path("INV-NCAN01", "non-canonical")] = (
        json.dumps(inv_noncanon, indent=4) + "\n"
    ).encode("utf-8")
    # (g) corrupt JSON under knowledge/invariants/ (must mark partial)
    files["knowledge/invariants/INV-C9RR01-corrupt.json"] = b"{ not json"
    # (h) filename-ID mismatch record (must mark partial and exclude record!)
    files["knowledge/invariants/INV-WRNG99-wrong-filename.json"] = encode(
        invariant_document("INV-R99999")
    )
    # (i) duplicate record ID across two files (first wins, second in problems)
    files["knowledge/invariants/INV-NPRF01-zz-dup.json"] = encode(inv_unproven)
    # (j) duplicate entry ID across two sidecars (second sidecar skipped + in problems)
    files["onboarding/mcp/src/agents_remember/worktrees/dup_entry.py.json"] = encode(
        {
            "schema": "ar-onboarding-file/v1",
            "path": "mcp/src/agents_remember/worktrees/dup_entry.py",
            "references": {},
            "realizes": [base_sc["realizes"][0]],
            "proves": [
                {
                    "id": "PRF-DP9999",
                    "invariant": "INV-NPRF01",
                    "facet": "skipped because sidecar has duplicate entry id",
                    "anchor": base_sc["realizes"][0]["anchor"],
                    "origin": base_sc["realizes"][0]["origin"],
                }
            ],
        }
    )
    # (k) bad UTF-8 .md file (validator records problem, SQLite ignores non-json!)
    files["onboarding/bad_utf8.md"] = b"\xff\xfeinvalid"
    return files, inv_noncanon


def test_invariants_without_proof_from_parsed_matches_sqlite_across_all_edge_cases(
    tmp_path: Path,
) -> None:
    files, inv_noncanon = _rich_proof_coverage_files()
    mem = tmp_path / "memory"
    _write_git_memory(mem, files)

    sqlite_cov = invariants_without_proof(mem)
    mem_tree = knowledge_tree_from_directory(mem)
    in_mem_cov = invariants_without_proof_from_parsed(mem_tree, parse_tree(mem_tree))

    assert sqlite_cov is not None
    assert in_mem_cov == sqlite_cov
    assert in_mem_cov is not None
    unproven_by_id = {item.id: item for item in in_mem_cov.unproven}
    assert {"INV-NPRF01", "INV-ACPT01", "INV-PRPS01", "INV-NCAN01"} <= set(unproven_by_id)
    assert {"INV-RETR01", "INV-PRVN01", "INV-R99999"}.isdisjoint(unproven_by_id)
    assert unproven_by_id["INV-NPRF01"].evidence_tests == (
        "tests/test_alpha.py::TestA::test_one",
        "tests/test_beta.py::test_two",
    )
    assert in_mem_cov.index_state == "partial"
    assert in_mem_cov.problem is not None
    assert "onboarding/bad_utf8.md" not in in_mem_cov.problem

    # Non-canonical file alone stays complete; verify on clean copy too
    clean_mem = tmp_path / "clean_memory"
    clean_files = fixture_tree_files()
    clean_files[invariant_path("INV-NCAN01", "non-canonical")] = (
        json.dumps(inv_noncanon, indent=4) + "\n"
    ).encode("utf-8")
    _write_git_memory(clean_mem, clean_files)
    clean_sqlite = invariants_without_proof(clean_mem)
    clean_tree = knowledge_tree_from_directory(clean_mem)
    clean_in_mem = invariants_without_proof_from_parsed(clean_tree, parse_tree(clean_tree))
    assert clean_sqlite is not None and clean_sqlite.index_state == "complete"
    assert clean_in_mem == clean_sqlite

    # Unconverted tree returns None
    unconverted = KnowledgeTree(label="raw", files={"onboarding/a.md": b"# a\n"})
    assert invariants_without_proof_from_parsed(unconverted, parse_tree(unconverted)) is None


def test_cross_code_tree_mik_r212_parity_and_unreadable_fast_path(tmp_path: Path) -> None:
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    git(code_dir, "init")
    git(code_dir, "config", "user.name", "Test")
    git(code_dir, "config", "user.email", "test@example.com")
    (code_dir / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (code_dir / "normal.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (code_dir / "binary.bin").write_bytes(b"\x00\x01\x02binary")
    (code_dir / "big.py").write_bytes(b"# " + (b"x" * (4 * 1024 * 1024 + 32)) + b"\n")
    (code_dir / "target.py").write_text("X = 1\n", encoding="utf-8")
    os.symlink("target.py", code_dir / "link.py")
    commit_all(code_dir, "init code")
    (code_dir / "ignored.py").write_text("SECRET = 1\n", encoding="utf-8")

    def _ref(path: str | None) -> dict[str, Any]:
        anchor: dict[str, Any] = {
            "blob": "a" * 40,
            "content": content_identity(b"def ok():\n    return 1\n"),
            "locator": {"kind": "file"},
        }
        if path is not None:
            anchor["path"] = path
        return {
            "note": f"ref {path or 'normal.py'}",
            "targets": [{"kind": "code", "anchor": anchor}],
        }

    sidecar_doc = {
        "schema": "ar-onboarding-file/v1",
        "path": "normal.py",
        "references": {
            "1": _ref(None),
            "2": _ref("ignored.py"),
            "3": _ref("binary.bin"),
            "4": _ref("big.py"),
            "5": _ref("link.py"),
            "6": _ref("absent.py"),
        },
        "realizes": [],
    }
    mem_tree = KnowledgeTree(
        label="mem",
        files={
            LAYOUT_MARKER_PATH: canonical_text(
                {"schema": "ar-memory-layout/v2", "conversion": "1"}
            ).encode("utf-8"),
            "onboarding/normal.py.json": encode(sidecar_doc),
            "onboarding/normal.py.md": b"# normal\n[1] [2] [3] [4] [5] [6]\n",
            "onboarding/corrupt.py.json": b"{ not valid json",
            "onboarding/wrong_loc.py.json": encode(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": "target.py",
                    "references": {},
                    "realizes": [],
                }
            ),
        },
    )

    pool = CallParsePool()
    parsed = pool.parsed_tree(mem_tree)
    git_code = CodePathSet(
        label="git-tree",
        paths=frozenset({"normal.py", "binary.bin", "big.py", "target.py", "link.py"}),
        contents={
            "normal.py": (code_dir / "normal.py").read_bytes(),
            "binary.bin": (code_dir / "binary.bin").read_bytes(),
            "big.py": (code_dir / "big.py").read_bytes(),
            "link.py": b"target.py",
        },
        repository=code_dir,
    )
    assert pool.observations_for(
        mem_tree, parsed.sidecars, git_code
    ) == reference_anchors.observations_of(parsed.sidecars, git_code)

    qsf_pooled = QualitySourceFiles(code_dir)
    obs_qsf_pooled = pool.observations_for(mem_tree, parsed.sidecars, qsf_pooled)
    qsf_fresh = QualitySourceFiles(code_dir)
    obs_qsf_fresh = reference_anchors.observations_of(parsed.sidecars, qsf_fresh)
    assert len(obs_qsf_pooled) == 6
    assert obs_qsf_pooled == obs_qsf_fresh
    for path in ("normal.py", "ignored.py", "binary.bin", "big.py", "link.py", "absent.py"):
        assert qsf_pooled.source_note(path) == qsf_fresh.source_note(path)

    census_pooled = reference_anchors.census(
        mem_tree, qsf_pooled, parsed=parsed, observed=obs_qsf_pooled
    )
    census_fresh = reference_anchors.census(mem_tree, qsf_fresh)
    assert census_pooled == census_fresh
    assert census_pooled["unreadableSidecars"] == ["onboarding/corrupt.py.json"]
    assert census_pooled["rejectedSidecars"] == [
        "onboarding/corrupt.py.json",
        "onboarding/wrong_loc.py.json",
    ]


def _install_pool_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"parse": 0, "from_snapshot": 0, "extents": 0}
    real_parse = shared_parses_mod.parse_tree
    real_from_snapshot = KnowledgeSide.from_snapshot
    real_extents = extents_mod._definitions

    def _spy_parse(t: KnowledgeTree, **kwargs: Any) -> Any:
        counts["parse"] += 1
        return real_parse(t, **kwargs)

    @classmethod  # type: ignore[misc]
    def _spy_from_snapshot(cls: type[KnowledgeSide], label: str, snapshot: Any) -> KnowledgeSide:
        counts["from_snapshot"] += 1
        return real_from_snapshot(label, snapshot)

    def _spy_extents(path: str, lines: Any) -> Any:
        counts["extents"] += 1
        return real_extents(path, lines)

    monkeypatch.setattr(shared_parses_mod, "parse_tree", _spy_parse)
    monkeypatch.setattr(KnowledgeSide, "from_snapshot", _spy_from_snapshot)
    monkeypatch.setattr(extents_mod, "_definitions", _spy_extents)
    return counts


def test_shared_pool_route_a_gate_and_converted_check_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    # Modify and commit land_pair so code_tree != code_base_commit and matches working tree on disk.
    code_path = world.code / CODE_FILE
    code_path.write_text(
        code_path.read_text(encoding="utf-8").replace(
            "return (code, memory)", "return (memory, code)"
        ),
        encoding="utf-8",
    )
    commit_all(world.code, "change land_pair body")
    code_tree = git(world.code, "rev-parse", "HEAD^{tree}")
    mem_tree_sha = git(world.memory, "rev-parse", "HEAD^{tree}")
    candidate = CandidateTrees(code=code_tree, memory=mem_tree_sha)

    no_cache = _NoCachePool()
    gate_base = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=no_cache
    )
    conv_base = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code), shared_parses=no_cache
    )
    assert gate_base is not None

    counts = _install_pool_spies(monkeypatch)
    gate_mod.memo.GATE_MEMO.clear()
    pool = CallParsePool()
    gate_pooled = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=pool
    )
    assert gate_pooled is not None

    # Reuse candidate side + code tree inside net_stale_entries on an actually changed stale entry.
    req = landing_mod.LandingGateRequest(
        memory_repository=world.memory,
        memory_commit=mem_tree_sha,
        memory_bases=(),
        code_repository=world.code,
        code_commit=code_tree,
        code_base=contract.code_base_commit,
        leaf_owner=contract.leaf_id,
    )
    side_obj = KnowledgeSide.from_snapshot("K_C", git_tree_snapshot(world.memory, mem_tree_sha))
    opened_code = open_code_tree(ObsCodeTree(world.code, code_tree))
    before_net_calls = counts["from_snapshot"]
    reused_net = landing_mod.net_stale_entries(
        req, merge=False, candidate=side_obj, code=opened_code
    )
    assert reused_net  # land_pair changed so RLZ-BASE01 is actively evaluated as stale
    assert counts["from_snapshot"] == before_net_calls
    assert reused_net == landing_mod.net_stale_entries(req, merge=False)

    # Pass 2: converted_check shares the SAME pool -> 0 extra parse_tree and 0 extra extents parses!
    parses_after_gate = counts["parse"]
    extents_after_gate = counts["extents"]
    conv_pooled = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code), shared_parses=pool
    )
    assert counts["parse"] == parses_after_gate
    assert counts["extents"] == extents_after_gate

    assert gate_pooled.findings == gate_base.findings
    assert gate_pooled.reports == gate_base.reports
    assert gate_pooled.brief() == gate_base.brief()
    assert conv_pooled == conv_base

    # Proof coverage reuses pool.working_candidate with 0 SQLite build_index calls!
    def _forbid_sqlite(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("without_proof should not build SQLite when shared_parses holds K_C")

    monkeypatch.setattr(index_build, "build_index", _forbid_sqlite)
    wp_pooled = knowledge_inputs.without_proof(world.memory, shared_parses=pool)
    assert wp_pooled is not None
    monkeypatch.undo()
    assert wp_pooled == knowledge_inputs.without_proof(world.memory)


def test_divergent_independent_verdicts_share_one_pool_without_conflation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    # Add a newly closed leaf history file with a stale re-anchor mismatch:
    # gate (leaf_publication=LeafCommit) checks newly closed history and refuses,
    # while converted_check (leaf_publication=False) skips closed history independently.
    hist_rel = history_path(LEAF_ID)
    stale_anchor = Anchor.model_validate(
        {
            "path": CODE_FILE,
            "blob": "0" * 40,
            "content": "sha256:" + ("0" * 64),
            "locator": {"kind": "file"},
        }
    )
    row = InvariantRow(
        id="ROW-AAA001",
        subject=BASE_INVARIANT,
        disposition="no_impact",
        reason="stale reanchor probe",
        items=("WL-0001",),
        covers=(CoveredEntry(id=BASE_REALIZATION, before=stale_anchor, after=stale_anchor),),
        revision=1,
    )
    hist_obj = empty_history("leaf", LEAF_ID, closed=True).model_copy(update={"rows": (row,)})
    hist_file = world.memory / hist_rel
    hist_file.parent.mkdir(parents=True, exist_ok=True)
    hist_file.write_text(canonical_text(hist_obj.to_document()), encoding="utf-8")

    # Capture working-tree memory (uncommitted: closed here, NOT in HEAD/frozen) so gate's
    # leaf_publication=LeafCommit inspects it while converted_check skips closed history.
    code_tree = git(world.code, "rev-parse", "HEAD^{tree}")
    scratch = tmp_path / "git-scratch"
    scratch.mkdir()
    mem_tree_sha = worktree_candidate_tree(world.memory, scratch)
    candidate = CandidateTrees(code=code_tree, memory=mem_tree_sha)

    no_cache = _NoCachePool()
    gate_base = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=no_cache
    )
    conv_base = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code), shared_parses=no_cache
    )
    assert gate_base is not None

    counts = _install_pool_spies(monkeypatch)
    gate_mod.memo.GATE_MEMO.clear()
    pool = CallParsePool()
    gate_pooled = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=pool
    )
    assert gate_pooled is not None
    parses_after_gate = counts["parse"]
    conv_pooled = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code), shared_parses=pool
    )
    assert counts["parse"] == parses_after_gate
    assert gate_pooled.findings == gate_base.findings
    assert conv_pooled == conv_base
    # Gate refused the newly closed leaf history while converted_check remained independent!
    assert any(f.path == hist_rel for f in gate_pooled.findings)
    assert all(f.get("path") != hist_rel for f in conv_pooled["findings"])


def test_gate_memo_does_not_retain_pool_and_working_tree_divergence_re_parses(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    code_tree = git(world.code, "rev-parse", "HEAD^{tree}")
    committed_mem_tree = git(world.memory, "rev-parse", "HEAD^{tree}")
    candidate = CandidateTrees(code=code_tree, memory=committed_mem_tree)

    gate_mod.memo.GATE_MEMO.clear()
    pool = CallParsePool()
    gate_first = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=pool
    )
    assert gate_first is not None
    # Mutate working memory tree on disk without committing: committed gate tree != working tree.
    corrupt_card = world.memory / "onboarding" / "broken_uncommitted.py.json"
    corrupt_card.parent.mkdir(parents=True, exist_ok=True)
    corrupt_card.write_bytes(b"{ broken json")
    conv_pooled = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code), shared_parses=pool
    )
    conv_fresh = converted_check_mod.converted_knowledge_check(
        world.memory, QualitySourceFiles(world.code)
    )
    assert conv_pooled == conv_fresh
    assert "onboarding/broken_uncommitted.py.json" in conv_pooled["unreadableSidecars"]
    # Second gate call with a fresh pool after GATE_MEMO hit still sees valid cached verdict,
    # and pool is strictly per-call (never attached to GATE_MEMO entries).
    pool2 = CallParsePool()
    gate_second = gate_mod.evaluate_leaf_gate(
        contract, candidate, persist_worklist=False, shared_parses=pool2
    )
    assert gate_second == gate_first
    assert pool2.working_candidate(world.memory) is None


def test_invariants_without_proof_from_parsed_directory_walk_vs_sqlite_view(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    files = fixture_tree_files()
    _write_git_memory(mem, files)

    # Dirty uncommitted edit + untracked non-ignored invariant match identically across both views.
    untracked = invariant_document("INV-VNTR01")
    untracked["origin"]["handoff"] = {"evidence": ["tests/test_dirty.py::test_untracked"]}
    (mem / invariant_path("INV-VNTR01", "untracked")).write_bytes(encode(untracked))
    existing_path = invariant_path("INV-R8M2TD")
    existing_doc = json.loads((mem / existing_path).read_text(encoding="utf-8"))
    existing_doc["origin"]["handoff"] = {"evidence": ["tests/test_dirty.py::test_edited"]}
    (mem / existing_path).write_bytes(encode(existing_doc))

    dirty_tree = knowledge_tree_from_directory(mem)
    dirty_in_mem = invariants_without_proof_from_parsed(dirty_tree, parse_tree(dirty_tree))
    dirty_sqlite = invariants_without_proof(mem)
    assert dirty_in_mem == dirty_sqlite
    assert dirty_in_mem is not None
    dirty_ids = {item.id: item for item in dirty_in_mem.unproven}
    assert "INV-VNTR01" in dirty_ids
    assert dirty_ids["INV-VNTR01"].evidence_tests == ("tests/test_dirty.py::test_untracked",)
    assert dirty_ids["INV-R8M2TD"].evidence_tests == ("tests/test_dirty.py::test_edited",)

    # Gitignored invariant: visible to directory walk (matching validator), omitted by SQLite capture.
    ignored_rel = invariant_path("INV-HGNR01", "ignored")
    (mem / ".gitignore").write_text(f"{ignored_rel}\n", encoding="utf-8")
    (mem / ignored_rel).write_bytes(encode(invariant_document("INV-HGNR01")))
    ign_tree = knowledge_tree_from_directory(mem)
    ign_in_mem = invariants_without_proof_from_parsed(ign_tree, parse_tree(ign_tree))
    ign_sqlite = invariants_without_proof(mem)
    assert ign_in_mem is not None and ign_sqlite is not None
    assert "INV-HGNR01" in {item.id for item in ign_in_mem.unproven}
    assert "INV-HGNR01" not in {item.id for item in ign_sqlite.unproven}

    # Non-Git directory: SQLite returns index_state="unreadable", directory walk projects completely.
    non_git = tmp_path / "non_git"
    non_git.mkdir()
    for rel, data in files.items():
        dst = non_git / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    (non_git / invariant_path("INV-N9GT01", "non-git")).write_bytes(
        encode(invariant_document("INV-N9GT01"))
    )
    ng_sqlite = invariants_without_proof(non_git)
    ng_tree = knowledge_tree_from_directory(non_git)
    ng_in_mem = invariants_without_proof_from_parsed(ng_tree, parse_tree(ng_tree))
    assert ng_sqlite is not None and ng_sqlite.index_state == "unreadable"
    assert ng_sqlite.unproven == ()
    assert ng_in_mem is not None and ng_in_mem.index_state == "complete"
    assert "INV-N9GT01" in {item.id for item in ng_in_mem.unproven}


def test_mqc_without_proof_reuses_pre_revalidate_view_and_falls_back_on_partial_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    scope = MemoryScope(
        repo_id="repo",
        identity=MemoryScopeIdentity(
            authority="official",
            authority_path=str(world.memory),
            code_root=str(world.code),
            onboarding_root=str(world.memory / "onboarding"),
        ),
        code_root=world.code,
        onboarding_root=world.memory / "onboarding",
        context=cast(
            Any,
            SimpleNamespace(
                storage=StorageSettings(),
                code_repository_name="repo",
                onboarding_root=world.memory / "onboarding",
            ),
        ),
    )
    cfg = cast(Any, SimpleNamespace(coordination_root=world.root))
    revalidate_calls = 0

    def _revalidate(_cfg: Any, current: MemoryScope) -> MemoryScope:
        nonlocal revalidate_calls
        revalidate_calls += 1
        if revalidate_calls == 2:
            late = invariant_document("INV-KATE01")
            (world.memory / invariant_path("INV-KATE01", "late")).write_bytes(encode(late))
        return current

    def _forbid_sqlite(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("pre-revalidate parsed view should avoid SQLite build_index")

    monkeypatch.setattr(controller, "prepare_memory_census", lambda *_a, **_kw: None)
    monkeypatch.setattr(controller, "revalidate_memory_candidate_scope", _revalidate)
    monkeypatch.setattr(index_build, "build_index", _forbid_sqlite)

    execution = controller.MemoryQualityExecution(
        config=cast(McpRuntimeConfig, cfg),
        scope=scope,
        checks=(DRIFT_CHECK_NAME,),
        detail_limit=50,
        publish_curator_report=False,
        full_run=False,
    )
    resp = controller._execute_memory_quality(execution)
    assert revalidate_calls == 2
    assert resp["invariantsWithoutProofCount"] == 1

    monkeypatch.undo()
    post_sqlite = invariants_without_proof(world.memory)
    assert post_sqlite is not None and len(post_sqlite.unproven) == 2

    # Partial check skipping DRIFT_CHECK_NAME falls back to post-revalidate SQLite (sees 2).
    monkeypatch.setattr(controller, "prepare_memory_census", lambda *_a, **_kw: None)
    monkeypatch.setattr(controller, "revalidate_memory_candidate_scope", lambda _c, s: s)
    partial_exec = controller.MemoryQualityExecution(
        config=cast(McpRuntimeConfig, cfg),
        scope=scope,
        checks=(tables.CHECK_NAME,),
        detail_limit=50,
        publish_curator_report=False,
        full_run=False,
    )
    partial_resp = controller._execute_memory_quality(partial_exec)
    assert partial_resp["invariantsWithoutProofCount"] == 2


def test_mqc_publishing_candidate_guard_rejects_mid_run_mutation_before_without_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    pair = MemoryCandidatePairIdentity(
        repoId="repo",
        contractPath=str(world.contract),
        contractDigest="a" * 64,
        codeRoot=str(world.code),
        memoryRoot=str(world.memory),
        codeSourceBranch="main",
        codeWorkBranch="work",
        codeBaseCommit=contract.code_base_commit,
        memorySourceBranch="main",
        memoryWorkBranch="work-mem",
        memoryBaseCommit=contract.memory_base_commit or git(world.memory, "rev-parse", "HEAD"),
        onboardingRoot=str(world.memory / "onboarding"),
        ledgerPath=str(world.memory / "memory.md"),
    )
    scope = MemoryScope(
        repo_id="repo",
        identity=MemoryScopeIdentity(
            authority="leaf",
            authority_path=str(world.contract),
            code_root=str(world.code),
            onboarding_root=str(world.memory / "onboarding"),
            pair_identity=pair,
        ),
        code_root=world.code,
        onboarding_root=world.memory / "onboarding",
        context=cast(
            Any,
            SimpleNamespace(
                storage=StorageSettings(),
                code_repository_name="repo",
                onboarding_root=world.memory / "onboarding",
            ),
        ),
        curator_report_path=world.root / "reports/curator-memory-quality.md",
        contract=contract,
        pair_identity=pair,
    )
    cfg = cast(Any, SimpleNamespace(coordination_root=world.root))
    revalidate_calls = 0
    without_proof_calls = 0

    def _revalidate(_cfg: Any, current: MemoryScope) -> MemoryScope:
        nonlocal revalidate_calls
        revalidate_calls += 1
        if revalidate_calls == 2:
            (world.memory / invariant_path("INV-RACE01", "race")).write_bytes(
                encode(invariant_document("INV-RACE01"))
            )
        return current

    def _spy_without_proof(*args: Any, **kwargs: Any) -> Any:
        nonlocal without_proof_calls
        without_proof_calls += 1
        return knowledge_inputs.without_proof(*args, **kwargs)

    monkeypatch.setattr(controller, "prepare_memory_census", lambda *_a, **_kw: None)
    monkeypatch.setattr(controller, "revalidate_memory_candidate_scope", _revalidate)
    monkeypatch.setattr(controller, "_without_proof", _spy_without_proof)

    execution = controller.MemoryQualityExecution(
        config=cast(McpRuntimeConfig, cfg),
        scope=scope,
        checks=(DRIFT_CHECK_NAME,),
        detail_limit=50,
        publish_curator_report=True,
        full_run=False,
    )
    with pytest.raises(MemoryCandidatePairError) as exc:
        controller._execute_memory_quality(execution)
    assert exc.value.status == "memory-quality-candidate-changed"
    assert without_proof_calls == 0
