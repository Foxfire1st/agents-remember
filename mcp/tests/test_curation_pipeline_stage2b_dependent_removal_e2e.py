"""Round 2 regressions (C-01..C-06, P2-1..P2-3) and real InProcessARBridge E2E (C-07)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import config as _cfg
from agents_remember.application.curation_pipeline import post_mqc_checkpoint as _pmc
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import PipelineARSettings, PipelineConfig
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceLedger,
    write_strict_handoff,
)
from agents_remember.application.curation_pipeline.prompts import StagePromptContext
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dependent_evidence as _de
from agents_remember.application.curation_pipeline.stage2 import dependent_removal as _dr
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_worklist.leaf import (
    leaf_worklist,
    persist_worklist,
    worklist_path,
)
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    publish_new_lifecycle_operation_location,
)
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    default_contract,
    write_contract,
)
from curation_pipeline_test_support import (
    _init_git_fixture,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)
from knowledge_writer_test_support import commit_all, git
from test_knowledge_curation_bundle import World
from test_knowledge_worklist import ORIGIN
from test_knowledge_worklist import _init as init_repository

_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"})
_LEAF = "261112-BUG-L118"


class _CallbackBackend(_ScriptedBackend):
    def __init__(self, fn: Callable[[LLMCallRequest], dict[str, Any]]) -> None:
        super().__init__(replies=[])
        self._fn = fn

    def __enter__(self) -> _CallbackBackend:
        return self

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        self.requests.append(request)
        payload = self._fn(request)
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(payload),
            parsed_json=payload,
            prompt_tokens=100,
            completion_tokens=40,
            elapsed_seconds=0.01,
        )


def _blob(repo: Path, commit: str, path: str) -> str:
    return git(repo, "rev-parse", f"{commit}:{path}").strip()


def _retire_row(subject: str, reason: str = "Deleted doc.") -> dict[str, Any]:
    return {"subject": subject, "disposition": "retired", "effect": "retire", "reason": reason}


def _write_files(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")


def _dep_doc(
    did: str,
    document: str,
    stands_on: list[dict[str, Any]],
    commit: str,
    *,
    deferrals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    confirmed = {
        "task": "260101-OLD-L1",
        "role": "curator",
        "commit": commit,
        "statement": document,
    }
    doc: dict[str, Any] = {
        "schema": "ar-dependent/v1",
        "id": did,
        "revision": 1,
        "document": document,
        "stands_on": stands_on,
        "confirmed": confirmed,
        "origin": ORIGIN,
    }
    if deferrals is not None:
        doc["deferrals"] = deferrals
    return doc


def _init_git_code(root: Path, files: Mapping[str, str]) -> str:
    _init_git_fixture(root)
    _write_files(root, files)
    return commit_all(root, "base")


def _write_enclosure(
    tmp_path: Path, repos: tuple[Path, Path], bases: tuple[str, str]
) -> tuple[WorktreeContract, PipelineConfig]:
    code_repo, mem_repo = repos
    code_base, mem_base = bases
    coord = tmp_path / "coord"
    task_root = coord / "tasks" / "agents-remember" / "261112_bug-fixes"
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "coordinationRoot": str(coord),
                "workspaceRoot": str(tmp_path),
                "transcriptRoot": str(tmp_path / "transcripts"),
                "repositories": {
                    "agents-remember": {"path": str(code_repo), "memoryRoot": str(mem_repo)}
                },
            }
        ),
        encoding="utf-8",
    )
    config = McpRuntimeConfig(
        config_path=settings_path,
        coordination_root=coord,
        workspace_root=tmp_path,
        transcript_root=tmp_path / "transcripts",
        repositories={"agents-remember": RepositoryScope("agents-remember", code_repo, mem_repo)},
    )
    master = {
        "id": "261112-BUG",
        "slug": "task",
        "title": "Bug Fixes",
        "kind": "master",
        "repo": "agents-remember",
        "type": "Master (Code)",
        "createdAt": "2027-01-01T00:00",
        "sections": [{"kind": "subTasks", "heading": "Sub-tasks"}],
    }
    write_task_doc(task_root, TaskDocument.model_validate(master))
    leaf_fields = {
        "id": _LEAF,
        "slug": "118_dpd-retire",
        "title": "DPD Retire",
        "kind": "subTask",
        "repo": "agents-remember",
        "type": "Code",
        "createdAt": "2027-01-01T00:00",
    }
    task_doc_tool(
        config,
        TaskDocTarget(repo_id="agents-remember", task_name="261112_bug-fixes"),
        operation="create",
        edit=TaskDocEdit(fields=leaf_fields),
    )
    ctask = ContractTask(
        coordination_root=coord,
        repo_name="agents-remember",
        name="261112_bug-fixes",
        workflow_kind="light-task",
        memory_mode="external",
    )
    contract = default_contract(
        ctask,
        leaf=LeafIdentity(worktree_name="118_dpd-retire", leaf_id=_LEAF, lifecycle_id="lc-118"),
        code=RepoBranchPlan(
            repo_path=code_repo,
            source_branch="main",
            work_branch="ar/118_dpd-retire",
            base_commit=code_base,
        ),
        memory=RepoBranchPlan(
            repo_path=mem_repo,
            source_branch="main",
            work_branch="ar/memory-118_dpd-retire",
            base_commit=mem_base,
        ),
    )
    for repo_dir in (code_repo, mem_repo):
        git(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(repo_dir, "config", "agents-remember.defaultBranch", "main")
    assert contract.memory_worktree is not None
    contract.code_worktree.parent.mkdir(parents=True, exist_ok=True)
    git(
        code_repo,
        "worktree",
        "add",
        "-q",
        "-b",
        "ar/118_dpd-retire",
        str(contract.code_worktree),
        "HEAD",
    )
    git(
        mem_repo,
        "worktree",
        "add",
        "-q",
        "-b",
        "ar/memory-118_dpd-retire",
        str(contract.memory_worktree),
        "HEAD",
    )
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    publish_new_lifecycle_operation_location(
        contract, contract_text=contract.contract_path.read_text("utf-8")
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = PipelineConfig(
        contract_path=contract.contract_path,
        code_root=contract.code_worktree,
        memory_root=contract.memory_worktree,
        out_dir=out_dir,
        config_path=settings_path,
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=coord),
    )
    return contract, cfg


# ---------------------------------------------------------------------------
# C-01 + P2-1 + P2-2: Repair patches, aliases, cross-channel remove & outgoing guard
# ---------------------------------------------------------------------------


def test_c01_patch_pre_last_write_wins_aliases_and_p2_shape_checks() -> None:
    """Validate last-write-wins, remove_record_keys, handoff: aliases, and P2-1/P2-2."""
    bounds = _dr.DependentRemovalBounds(authorized=frozenset({"DPD-DEL1"}))
    pending = HandoffDraft(
        records=[_dr.canonical_dependent_removal("DPD-DEL1")],
        history=[_retire_row("DPD-DEL1")],
    )
    # 1. Dropping pending removal via remove_record_keys invalidates upserted & retained rows.
    for patch in (
        {"remove_record_keys": ["DPD-DEL1"], "upsert_history": [_retire_row("DPD-DEL1")]},
        {"remove_record_keys": ["DPD-DEL1"]},
    ):
        errs = stage2_dtos.validate_patch_pre(patch, pending, dep_bounds=bounds)
        assert any("mismatched_retired_dependent_row" in e for e in errs), errs

    # 2. Overwriting pending removal with non-removal confirm record (with or without kind).
    fields = {"document": "docs/x.md", "confirmed": {"statement": "fake"}}
    for rec in (
        {"id": "DPD-DEL1", "key": "DPD-DEL1", "kind": "dependent", "fields": fields},
        {"id": "DPD-DEL1", "key": "DPD-DEL1", "fields": fields},
    ):
        errs = stage2_dtos.validate_patch_pre({"upsert_records": [rec]}, pending, dep_bounds=bounds)
        assert any("deleted_dependent_requires_removal" in e for e in errs), errs
        assert any("mismatched_retired_dependent_row" in e for e in errs), errs

    # 3. Unauthorized retained draft removal is flagged (never silently treated as valid).
    bad_draft = HandoffDraft(records=[_dr.canonical_dependent_removal("DPD-LIVE1")])
    errs = stage2_dtos.validate_patch_pre({"upsert_records": []}, bad_draft, dep_bounds=bounds)
    assert any("spoofed_dependent_remove" in e for e in errs), errs

    # 4. handoff:DPD-* alias on history and records cannot bypass bounds.
    alias_rec = {
        "id": "handoff:DPD-LIVE1",
        "key": "handoff:DPD-LIVE1",
        "kind": "dependent",
        "remove": True,
        "fields": {},
    }
    alias_errs = stage2_dtos.validate_patch_pre(
        {"upsert_records": [alias_rec], "upsert_history": [_retire_row("handoff:DPD-LIVE1")]},
        dep_bounds=bounds,
    )
    assert any("spoofed_dependent_remove" in e for e in alias_errs), alias_errs
    assert any("mismatched_retired_dependent_row" in e for e in alias_errs), alias_errs

    # 5. P2-1: literal fields={} (not fields={{}}) and id='DPD-DEL1'.
    bad_shape = {
        "id": "DPD-DEL1",
        "key": "DPD-DEL1",
        "kind": "dependent",
        "remove": True,
        "fields": {"confirmed": {"statement": "bad"}},
    }
    shape_errs = stage2_dtos.validate_patch_pre({"upsert_records": [bad_shape]}, dep_bounds=bounds)
    assert len(shape_errs) == 1
    assert "fields={}" in shape_errs[0] and "fields={{}}" not in shape_errs[0]
    assert "id='DPD-DEL1'" in shape_errs[0]

    # 6. P2-2: is_canonical_dependent_removal requires exact key == dependent_id.
    no_key = {"id": "DPD-DEL1", "kind": "dependent", "remove": True, "fields": {}}
    empty_key = {**no_key, "key": ""}
    assert _dr.is_canonical_dependent_removal(no_key, "DPD-DEL1") is False
    assert _dr.is_canonical_dependent_removal(empty_key, "DPD-DEL1") is False


def test_c01_cross_channel_remove_rejected_everywhere() -> None:
    """Families, membership, knowledge/rejudge, and unexplained channels forbid remove keys."""
    spoof = {"id": "DPD-1", "key": "DPD-1", "kind": "dependent", "remove": True, "fields": {}}
    fam_row = {
        "subject": "FAM-1",
        "disposition": "changed",
        "effect": "clarify",
        "examined": ["INV-1"],
        "reason": "ok",
    }
    fam_err = stage2_relations._validate_family_reply(
        {"id": "FAM-1", "required_members": ["INV-1"]},
        {"disposition": "changed", "records": [spoof], "history_row": fam_row},
    )
    assert fam_err is not None and "spoofed_dependent_remove" in fam_err

    mem_err = stage2_relations._validate_family_reply(
        {"id": "handoff:e1"},
        {"disposition": "assigned", "records": [spoof], "history_row": None},
    )
    assert mem_err is not None and "spoofed_dependent_remove" in mem_err

    inv_row = {"subject": "INV-1", "disposition": "changed", "effect": "clarify", "reason": "ok"}
    inv_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-1",
            "disposition": "changed",
            "records": [spoof],
            "entries": [],
            "history_row": inv_row,
        },
        ("", {}, ()),
        check_quotes=False,
    )
    assert inv_err is not None and "spoofed_dependent_remove" in inv_err

    unex_err = stage2_knowledge._validate_unexplained(
        {"id": "hunk:src/a.py:1"},
        {
            "decision": "attach",
            "records": [{"id": "DPD-1", "key": "DPD-1", "fields": {"remove": True}}],
            "entries": [],
        },
        frozenset(),
    )
    assert unex_err is not None and "spoofed_dependent_remove" in unex_err


def test_c01_outgoing_draft_guard_aborts_publish_dry_run_and_commit_on_reappeared_doc(
    tmp_path: Path,
) -> None:
    """Reappeared doc or stale checkpoint draft aborts dry-run & commit before write_handoff."""
    cfg = _make_cfg(tmp_path)
    base_commit = _init_git_code(cfg.code_root, {"docs/gone.md": "# gone\n"})
    git(cfg.code_root, "rm", "-q", "docs/gone.md")
    commit_all(cfg.code_root, "delete")
    _write_files(
        cfg.memory_root,
        {
            "knowledge/dependents/DPD-GRD001-gone.json": canonical_text(
                _dep_doc("DPD-GRD001", "docs/gone.md", [], base_commit)
            )
        },
    )
    draft = HandoffDraft(
        records=[_dr.canonical_dependent_removal("DPD-GRD001")],
        history=[_retire_row("DPD-GRD001")],
    )
    # Reappear document after Stage 2B created the draft.
    _write_files(cfg.code_root, {"docs/gone.md": "# reappeared\n"})

    stub = _StubBridge(cfg.memory_root, cfg.code_root)
    ctx = stage3_rejudge.Stage3Inputs(
        cfg=cfg,
        stage0=replace(_make_stage0(bundle={}), base_commit=base_commit),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(InProcessARBridge, stub),
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=draft,
        provenance=ProvenanceLedger(),
    )
    with pytest.raises(_cfg.HarnessAbort) as exc1:
        stage3_publish.run_stage3(ctx)
    assert exc1.value.stop_reason is _cfg.StopReason.GATE_FAILED
    assert "stage3_dep_guard" in str(exc1.value)

    with pytest.raises(_cfg.HarnessAbort) as exc2:
        stage3_rejudge.commit_draft_with_align(ctx, draft, cfg.out_dir / "handoff.json")
    assert exc2.value.stop_reason is _cfg.StopReason.GATE_FAILED
    assert "stage3_dep_guard" in str(exc2.value)
    assert [c for c in stub.calls if c[0] == "write_handoff"] == []


# ---------------------------------------------------------------------------
# C-02: Worklist/Gate vs Stage 2B agreement on symlink, submodule, parent symlink
# ---------------------------------------------------------------------------


def test_c02_worklist_and_stage2b_agree_on_deleted_symlink_submodule_and_parent_symlink(
    tmp_path: Path,
) -> None:
    """No deadlock: deleted symlink (120000), submodule (160000), and parent-symlink escape."""
    world = World(tmp_path / "w", tmp_path / "w/code", tmp_path / "w/mem")
    init_repository(world.code)
    init_repository(world.memory)
    _write_files(
        world.code,
        {"src/a.py": "X = 1\n", "docs/real.md": "# real\n", "docs/sub/doc.md": "# nested\n"},
    )
    os.symlink("real.md", world.code / "docs/link.md")
    git(world.code, "add", "-A")
    git(world.code, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},docs/submod")
    git(world.code, "commit", "-q", "-m", "base")
    base_commit = git(world.code, "rev-parse", "HEAD").strip()
    a_blob = _blob(world.code, base_commit, "src/a.py")

    git(world.code, "rm", "--cached", "-q", "docs/submod")
    git(world.code, "rm", "-q", "docs/link.md", "docs/sub/doc.md")
    outside = tmp_path / "outside_dir"
    _write_files(outside, {"doc.md": "# outside\n"})
    if (world.code / "docs/sub").exists():
        (world.code / "docs/sub").rmdir()
    os.symlink(str(outside), world.code / "docs/sub")
    git(world.code, "add", "docs/sub")
    cand_commit = commit_all(world.code, "delete symlink/submod and symlink parent dir")

    link = [{"kind": "file", "path": "src/a.py", "blob": a_blob}]
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-SYM001-link.json": canonical_text(
                _dep_doc("DPD-SYM001", "docs/link.md", link, base_commit)
            ),
            "knowledge/dependents/DPD-SUB001-submod.json": canonical_text(
                _dep_doc("DPD-SUB001", "docs/submod", link, base_commit)
            ),
            "knowledge/dependents/DPD-PAR001-nested.json": canonical_text(
                _dep_doc("DPD-PAR001", "docs/sub/doc.md", link, base_commit)
            ),
        },
        base_commit,
    )
    req = BundleRequest(
        code_repository=world.code,
        base=base_commit,
        candidate=cand_commit,
        memory_repository=world.memory,
        memory_base=mem_base,
        memory_candidate=mem_base,
        owner=_LEAF,
    )
    built, _ = build_for_request(req)
    wl_changed = {
        w["subject"]: w
        for w in built.document["obligations"]["worklistItems"]
        if w["kind"] == "changed_document"
    }
    ev = _de.scan_code_deletion_evidence(world.code, base_commit, {}, built.document)
    for did, doc_p in (
        ("DPD-SYM001", "docs/link.md"),
        ("DPD-SUB001", "docs/submod"),
        ("DPD-PAR001", "docs/sub/doc.md"),
    ):
        assert wl_changed.get(did, {}).get("facts", {}).get("documentDeleted") is not True
        assert (
            _de.classify_dependent_document(doc_p, world.code, ev, hints=(False, True))[0]
            is _dr.DocumentState.UNKNOWN
        )


# ---------------------------------------------------------------------------
# C-03: Candidate DPD-* retargeted to live document without Git rename
# ---------------------------------------------------------------------------


def test_c03_retargeted_live_dpd_never_deleted_without_git_rename(tmp_path: Path) -> None:
    """When candidate DPD-* already tracks live current.md while old.md is deleted, refuse remove."""
    world = World(tmp_path / "w", tmp_path / "w/code", tmp_path / "w/mem")
    init_repository(world.code)
    init_repository(world.memory)
    base_commit = world.code_commit(
        {"src/a.py": "X = 1\n", "docs/old.md": "# Old doc\n", "docs/current.md": "# Live guide\n"}
    )
    a_blob = _blob(world.code, base_commit, "src/a.py")
    git(world.code, "rm", "-q", "docs/old.md")
    cand_commit = commit_all(world.code, "delete old doc without rename")

    link = [{"kind": "file", "path": "src/a.py", "blob": a_blob}]
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-RET001-guide.json": canonical_text(
                _dep_doc("DPD-RET001", "docs/old.md", link, base_commit)
            ),
        },
        base_commit,
    )
    _write_files(
        world.memory,
        {
            "knowledge/dependents/DPD-RET001-guide.json": canonical_text(
                _dep_doc("DPD-RET001", "docs/current.md", link, base_commit)
            )
        },
    )
    mem_cand = commit_all(world.memory, "retarget DPD-RET001")

    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            candidate=cand_commit,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_cand,
            owner=_LEAF,
        )
    )
    for item in built.document["obligations"]["worklistItems"]:
        if item.get("subject") == "DPD-RET001":
            assert item.get("facts", {}).get("documentDeleted") is not True

    ws = _de.DependentWorkspaceInputs(world.code, world.memory, base_commit, {}, built.document)
    stale_wl = [
        {
            "kind": "changed_document",
            "subject": "DPD-RET001",
            "facts": {"document": "docs/old.md", "documentDeleted": True},
        }
    ]
    collected = _de.collect_dependent_candidates(ws, stale_wl, lambda _m, _d: [])
    assert len(collected) == 1
    assert collected[0]["document"] == "docs/current.md"
    assert collected[0]["document_deleted"] is False
    assert (
        _de.verify_dependent_removal_authority(
            {"id": "DPD-RET001", "document": "docs/old.md", "document_state": "deleted"}, ws
        )
        is False
    )
    assert "DPD-RET001" not in _de.authorized_deleted_dependent_ids(ws)


# ---------------------------------------------------------------------------
# C-04: Last-DPD missing knowledge/dependents/ dir & post_mqc_checkpoint base
# ---------------------------------------------------------------------------


def test_c04_last_dpd_missing_dependents_dir_and_post_mqc_checkpoint_roundtrip(
    tmp_path: Path,
) -> None:
    """Survives removed sole DPD-* (no dependents dir) and post_mqc_checkpoint HEAD!=base."""
    code, mem = tmp_path / "agents-remember", tmp_path / "coord/memory-repos/ar-agents-remember"
    code_base = _init_git_code(code, {"src/a.py": "X = 1\n", "docs/sole.md": "# Sole\n"})
    a_blob = _blob(code, code_base, "src/a.py")
    git(code, "rm", "-q", "docs/sole.md")
    commit_all(code, "delete sole doc")

    init_repository(mem)
    _write_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-SOLE01-sole.json": canonical_text(
                _dep_doc(
                    "DPD-SOLE01",
                    "docs/sole.md",
                    [{"kind": "file", "path": "src/a.py", "blob": a_blob}],
                    code_base,
                )
            ),
        },
    )
    mem_base = commit_all(mem, f"seed sole dpd\n\nCode-Commit: {code_base}")
    git(mem, "rm", "-q", "knowledge/dependents/DPD-SOLE01-sole.json")
    commit_all(mem, "commit sole dpd removal")
    assert not (mem / "knowledge/dependents").exists()

    contract, cfg = _write_enclosure(tmp_path, (code, mem), (code_base, mem_base))
    ws = _de.DependentWorkspaceInputs(
        cfg.code_root,
        cfg.memory_root,
        code_base,
        {},
        {"gitMeta": {"memoryBaseCommit": mem_base}},
        contract=contract,
    )
    stale_wl = [
        {
            "kind": "changed_document",
            "subject": "DPD-SOLE01",
            "facts": {"document": "docs/sole.md", "documentDeleted": True},
        }
    ]
    assert _de.collect_dependent_candidates(ws, stale_wl, lambda _m, _d: []) == []
    assert (
        _de.verify_dependent_removal_authority(
            {"id": "DPD-SOLE01", "document": "docs/sole.md", "document_state": "deleted"}, ws
        )
        is False
    )

    stage0 = replace(
        _make_stage0(bundle={"gitMeta": {"memoryBaseCommit": mem_base}}),
        leaf_id=_LEAF,
        base_commit=code_base,
    )
    ckpt = _pmc.build_post_mqc_checkpoint(
        _pmc.CheckpointBuildInputs(
            1,
            "run-1",
            cfg.contract_path,
            cfg.code_root,
            cfg.memory_root,
            stage0,
            Stage1Result(),
            Stage2Result(),
            HandoffDraft(),
            ProvenanceLedger(),
            (),
            {},
            "t" * 40,
            "m" * 40,
            {},
        )
    )
    assert ckpt.memory_base_commit == mem_base
    ckpt_path = _pmc.write_post_mqc_checkpoint(cfg.out_dir, ckpt)
    loaded = _pmc.load_post_mqc_checkpoint(ckpt_path)
    r_stage0, r_stage1, _, _, _, _ = _pmc.restore_stage_objects(loaded)
    assert r_stage0.bundle["gitMeta"]["memoryBaseCommit"] == mem_base

    restored_ctx = SimpleNamespace(cfg=cfg, stage0=r_stage0, stage1=r_stage1, bridge=None)
    bounds = _de.stage3_dep_removal_bounds(restored_ctx)
    assert bounds == _dr.DependentRemovalBounds(
        frozenset({"DPD-SOLE01"}), frozenset({"DPD-SOLE01"})
    )
    assert (
        stage2_dtos.validate_patch_pre(
            {"upsert_history": [_retire_row("DPD-SOLE01", "Clarified in R2.")]}, dep_bounds=bounds
        )
        == []
    )
    # Stripped gitMeta still recovers memory_base_commit via contract_path recorded_memory_base.
    stripped_ctx = SimpleNamespace(
        cfg=cfg,
        stage0=replace(r_stage0, bundle={}),
        stage1=replace(r_stage1, post_stage1_bundle={}),
        bridge=None,
    )
    assert _de.stage3_dep_removal_bounds(stripped_ctx) == bounds


# ---------------------------------------------------------------------------
# C-05: Stage 2B dependent reply validation holes
# ---------------------------------------------------------------------------


def test_c05_stage2b_dependent_reply_validation_holes() -> None:
    """Reject confirm+effect=retire, conflicting history_row.subject, and omitted record key."""
    live = {"id": "DPD-TGT001", "document": "docs/live.md", "document_state": "edited"}
    deleted = {"id": "DPD-TGT001", "document": "docs/gone.md", "document_state": "deleted"}
    rec = {"id": "DPD-TGT001", "key": "DPD-TGT001", "kind": "dependent", "fields": {}}

    err_eff = stage2_relations._validate_dependent_reply(
        live,
        {
            "action": "confirm",
            "record": rec,
            "history_row": {
                "subject": "DPD-TGT001",
                "disposition": "changed",
                "effect": "retire",
                "reason": "Invalid retire effect on confirm.",
            },
        },
    )
    assert err_eff is not None and "dependent_confirm_requires_changed" in err_eff

    err_subj = stage2_relations._validate_dependent_reply(
        deleted,
        {"action": "retire", "record": None, "history_row": _retire_row("DPD-OTHER9")},
    )
    assert err_subj is not None and "conflicting_dependent_subject" in err_subj

    err_omit = stage2_relations._validate_dependent_reply(
        deleted,
        {"action": "retire", "history_row": _retire_row("DPD-TGT001")},
    )
    assert err_omit is not None and "retire_requires_explicit_null_record" in err_omit

    assert (
        stage2_relations._validate_dependent_reply(
            deleted,
            {"action": "retire", "record": None, "history_row": _retire_row("DPD-TGT001")},
        )
        is None
    )


# ---------------------------------------------------------------------------
# C-06 + P2-3: Timeouts, ambient GIT_DIR decoy, lowercase sparse s, non-Git, hydration
# ---------------------------------------------------------------------------


def test_c06_git_timeouts_ambient_git_dir_lowercase_sparse_and_non_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed on Git timeout, ambient GIT_DIR decoy, lowercase sparse 's', & non-Git."""
    code, mem = tmp_path / "code", tmp_path / "mem"
    code_base = _init_git_code(
        code,
        {
            "docs/gone.md": "# gone\n",
            "docs/skip_lower.md": "# skip\n",
            "docs/sparse_dir/nested.md": "# nested\n",
        },
    )
    git(code, "rm", "-q", "docs/gone.md", "docs/skip_lower.md", "docs/sparse_dir/nested.md")
    commit_all(code, "delete")

    # 1. Timeout in run_git fails closed to git_unreadable=True -> UNKNOWN & empty bounds.
    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(["git"], 20)

    monkeypatch.setattr(_de, "run_git", _raise_timeout)
    ev_to = _de.scan_code_deletion_evidence(code, code_base, {})
    assert ev_to.git_unreadable is True
    assert (
        _de.classify_dependent_document("docs/gone.md", code, ev_to, hints=(False, True))[0]
        is _dr.DocumentState.UNKNOWN
    )
    ws0 = _de.DependentWorkspaceInputs(code, mem, code_base, {})
    assert _de.authorized_deleted_dependent_ids(ws0) == frozenset()
    monkeypatch.undo()

    # 2. Ambient GIT_DIR pointing at a decoy repo does NOT fool _base_dependent_documents.
    init_repository(mem)
    _write_files(mem, {LAYOUT_MARKER_PATH: _LAYOUT})
    commit_all(mem, "empty real memory")
    decoy = tmp_path / "decoy_mem"
    init_repository(decoy)
    _write_files(
        decoy,
        {
            "knowledge/dependents/DPD-DECOY1.json": canonical_text(
                _dep_doc("DPD-DECOY1", "docs/gone.md", [], code_base)
            )
        },
    )
    commit_all(decoy, "decoy dpd")
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / ".git/index"))
    base_docs, base_err = _de._base_dependent_documents(ws0)
    assert base_err is False and "DPD-DECOY1" not in base_docs
    monkeypatch.undo()

    # 3. Lowercase 's ' and sparse directory prefix without trailing '/' classify UNKNOWN.
    real_run_git = _de.run_git

    def _fake_sparse(root: Path, args: Any, options: Any = None) -> Any:
        if list(args) == ["ls-files", "-v", "-z"]:
            return SimpleNamespace(
                returncode=0, stdout="s docs/skip_lower.md\0S docs/sparse_dir\0", stderr=""
            )
        return real_run_git(root, args, options)

    monkeypatch.setattr(_de, "run_git", _fake_sparse)
    ev_sp = _de.scan_code_deletion_evidence(code, code_base, {})
    assert ev_sp.git_unreadable is False
    for p in ("docs/skip_lower.md", "docs/sparse_dir/nested.md"):
        assert (
            _de.classify_dependent_document(p, code, ev_sp, hints=(False, True))[0]
            is _dr.DocumentState.UNKNOWN
        )
    assert (
        _de.classify_dependent_document("docs/gone.md", code, ev_sp, hints=(False, True))[0]
        is _dr.DocumentState.DELETED
    )
    monkeypatch.undo()

    # 4. Non-Git absent doc with text-only diff fails closed to UNKNOWN (Proof Assumption 1).
    nongit = tmp_path / "nongit_code"
    nongit.mkdir()
    ev_ng = _de.scan_code_deletion_evidence(
        nongit, "", {"docs/gone.md": "--- a/docs/gone.md\n+++ /dev/null\n@@ -1 +0,0 @@\n-# x\n"}
    )
    assert (
        _de.classify_dependent_document("docs/gone.md", nongit, ev_ng, hints=(False, True))[0]
        is _dr.DocumentState.UNKNOWN
    )


def test_p2_3_fresh_deleted_worklist_item_hydrates_in_changed_doc_and_deferrals(
    tmp_path: Path,
) -> None:
    """Fresh-link deleted worklist item sets inChangedDocument=True and hydrates deferrals."""
    code, mem = tmp_path / "code", tmp_path / "mem"
    code_base = _init_git_code(code, {"docs/gone.md": "# gone\n"})
    git(code, "rm", "-q", "docs/gone.md")
    commit_all(code, "delete")
    dfr = {
        "id": "DFR-HYD001",
        "passage": "Intro",
        "reason": "Deferred.",
        "condition": {"task": "261112-BUG-L119"},
        "owner": "curator",
        "createdAt": "2027-01-01T00:00:00Z",
        "createdByLeaf": "260101-OLD-L1",
    }
    _write_files(
        mem,
        {
            "knowledge/dependents/DPD-HYD001-gone.json": canonical_text(
                _dep_doc("DPD-HYD001", "docs/gone.md", [], code_base, deferrals=[dfr])
            )
        },
    )
    ws = _de.DependentWorkspaceInputs(code, mem, code_base, {})
    wl = [
        {
            "kind": "changed_document",
            "subject": "DPD-HYD001",
            "facts": {"document": "docs/gone.md", "documentDeleted": True},
        }
    ]
    items = _de.collect_dependent_candidates(ws, wl, lambda _m, _d: [])
    assert len(items) == 1
    assert items[0]["facts"]["inChangedDocument"] is True
    assert items[0]["deferred"] is True and items[0]["deferral_ids"] == ["DFR-HYD001"]


# ---------------------------------------------------------------------------
# C-07: Real InProcessARBridge E2E (build_bundle -> Stage 2B -> write_handoff -> MQC -> KIC)
# ---------------------------------------------------------------------------


def _build_ar_bridge_e2e_enclosure(
    tmp_path: Path,
) -> tuple[WorktreeContract, PipelineConfig, InProcessARBridge, str]:
    code, mem = tmp_path / "agents-remember", tmp_path / "coord/memory-repos/ar-agents-remember"
    code_base = _init_git_code(
        code,
        {
            "src/stable.py": "def stable() -> int:\n    return 1\n",
            "src/changing.py": "def changing() -> int:\n    return 1\n",
            "docs/fresh.md": "# Fresh doc\n",
            "docs/stale.md": "# Stale doc\n",
            "docs/deferred.md": "# Deferred doc\n",
            "docs/old_renamed.md": "# Unique long content for rename detection\n" * 4,
            "docs/live_edited.md": "# Live doc v1\n",
        },
    )
    st_b, ch_b = _blob(code, code_base, "src/stable.py"), _blob(code, code_base, "src/changing.py")
    st_link = [{"kind": "file", "path": "src/stable.py", "blob": st_b}]
    ch_link = [{"kind": "file", "path": "src/changing.py", "blob": ch_b}]
    dfr = [
        {
            "id": "DFR-AA11BB",
            "passage": "Overview",
            "reason": "Waiting on doc sweep.",
            "condition": {"task": "261112-BUG-L119"},
            "owner": "curator",
            "createdAt": "2026-12-31T00:00:00Z",
            "createdByLeaf": "260101-OLD-L1",
        }
    ]
    init_repository(mem)
    _write_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "onboarding/overview.md": "# Overview\n\n## Purpose\n\nRepo overview.\n",
            "onboarding/src/changing.py.md": "# changing.py\n\n## Purpose\n\nChanging helper.\n",
            "knowledge/dependents/DPD-AA1111-fresh.json": canonical_text(
                _dep_doc("DPD-AA1111", "docs/fresh.md", st_link, code_base)
            ),
            "knowledge/dependents/DPD-BB2222-stale.json": canonical_text(
                _dep_doc("DPD-BB2222", "docs/stale.md", ch_link, code_base)
            ),
            "knowledge/dependents/DPD-CC3333-deferred.json": canonical_text(
                _dep_doc("DPD-CC3333", "docs/deferred.md", st_link, code_base, deferrals=dfr)
            ),
            "knowledge/dependents/DPD-DD4444-renamed.json": canonical_text(
                _dep_doc("DPD-DD4444", "docs/old_renamed.md", ch_link, code_base)
            ),
            "knowledge/dependents/DPD-EE5555-live.json": canonical_text(
                _dep_doc("DPD-EE5555", "docs/live_edited.md", st_link, code_base)
            ),
        },
    )
    mem_base = commit_all(mem, f"mem base\n\nCode-Commit: {code_base}")
    contract, cfg = _write_enclosure(tmp_path, (code, mem), (code_base, mem_base))
    # Apply leaf candidate edits inside the linked leaf code worktree so main stays at code_base.
    git(cfg.code_root, "rm", "-q", "docs/fresh.md", "docs/stale.md", "docs/deferred.md")
    git(cfg.code_root, "mv", "docs/old_renamed.md", "docs/new_renamed.md")
    _write_files(
        cfg.code_root,
        {
            "src/changing.py": "def changing() -> int:\n    return 2\n",
            "docs/live_edited.md": "# Live doc v2\n",
        },
    )
    commit_all(cfg.code_root, "candidate changes")
    bridge = InProcessARBridge(cfg, refresh_briefs=False, admission_verified=True)
    return contract, cfg, bridge, code_base


def _stage2b_reply_for(collected: Mapping[str, dict[str, Any]], prompt: str) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for did, it in collected.items():
        if did not in prompt:
            continue
        if it.get("document_deleted"):
            out.append(
                {
                    "id": did,
                    "action": "retire",
                    "record": None,
                    "history_row": _retire_row(did, f"Retired {did} after verified deletion."),
                }
            )
        else:
            rec = {
                "key": did,
                "id": did,
                "kind": "dependent",
                "fields": {"document": it["document"], "confirmed": {"statement": f"Ok {did}."}},
            }
            row = {
                "subject": did,
                "disposition": "changed",
                "effect": "clarify",
                "reason": f"Confirmed {did}.",
            }
            out.append({"id": did, "action": "confirm", "record": rec, "history_row": row})
    return {"items": out}


def test_c07_real_ar_bridge_e2e_stage2b_write_handoff_mqc_kic(tmp_path: Path) -> None:
    """Real InProcessARBridge E2E: real worklist -> Stage 2B -> write_handoff -> MQC -> KIC."""
    contract, cfg, bridge, code_base = _build_ar_bridge_e2e_enclosure(tmp_path)
    refreshed = bridge.route_index_refresh(dry_run=False)
    assert refreshed["ok"] is True, refreshed
    wl_path, wl_doc = worklist_path(contract), leaf_worklist(contract)
    assert wl_path is not None and wl_doc is not None
    persist_worklist(wl_path, wl_doc)
    bundle = bridge.build_bundle()

    changed = [
        "src/changing.py",
        "docs/fresh.md",
        "docs/stale.md",
        "docs/deferred.md",
        "docs/new_renamed.md",
        "docs/live_edited.md",
    ]
    ws = _de.DependentWorkspaceInputs(
        cfg.code_root, cfg.memory_root, code_base, {}, bundle, changed, contract=contract
    )
    collected = {
        it["id"]: it
        for it in _de.collect_dependent_candidates(
            ws, bundle["obligations"]["worklistItems"], lambda _m, _d: []
        )
    }
    assert set(collected) == {"DPD-AA1111", "DPD-BB2222", "DPD-CC3333", "DPD-DD4444", "DPD-EE5555"}

    stage0 = replace(
        _make_stage0(bundle=bundle), leaf_id=_LEAF, base_commit=code_base, changed_files=changed
    )
    draft, prov, res2b = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    client = BatchModelClient(
        backend=_CallbackBackend(lambda req: _stage2b_reply_for(collected, req.user_prompt)),
        system_prompt="sys",
    )
    pctx = StagePromptContext(leaf_id=_LEAF, task_doc_ref="t/118.json")
    run_stage2b(
        Stage2Inputs(cfg, stage0, bundle, client, draft, prov), res2b, pctx, exec_stage2_batch
    )
    hp = cfg.out_dir / "handoff.json"
    write_strict_handoff(hp, draft, prov, {c.call_id for c in client.calls if c.ok})

    dry = bridge.write_handoff(hp, commit=False)
    assert dry["ok"] is True and dry["state"] == "planned", dry
    committed = bridge.write_handoff(hp, commit=True)
    assert committed["ok"] is True and committed["state"] == "written", committed

    for fname in ("DPD-AA1111-fresh.json", "DPD-BB2222-stale.json", "DPD-CC3333-deferred.json"):
        assert not (cfg.memory_root / "knowledge/dependents" / fname).exists()
    renamed = json.loads(
        (cfg.memory_root / "knowledge/dependents/DPD-DD4444-renamed.json").read_text("utf-8")
    )
    assert renamed["document"] == "docs/new_renamed.md"

    # Recompute worklist post-DPD-write and close non-DPD onboarding traces for src/changing.py.
    wl_after = leaf_worklist(contract)
    assert wl_after is not None
    persist_worklist(wl_path, wl_after)
    onb_hp = cfg.out_dir / "handoff-onboarding.json"
    onb_hp.write_text(
        json.dumps(
            {
                "entries": [],
                "records": [],
                "history": [
                    {
                        "subject": "onboarding:overview",
                        "disposition": "no_impact",
                        "reason": "Overview unchanged by local return value change.",
                    },
                    {
                        "subject": "onboarding:src/changing.py",
                        "disposition": "no_impact",
                        "reason": "Card purpose unaffected by return value change.",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    onb_res = bridge.write_handoff(onb_hp, commit=True)
    assert onb_res["ok"] is True and onb_res["state"] == "written", onb_res

    mqc = bridge.memory_quality_check()
    assert mqc["qualityChecklistStatus"] == "ready-for-closeout", mqc
    assert mqc.get("blockingCount", 0) == 0 and mqc.get("findingCount", 0) == 0, mqc
    gate = mqc["knowledgeGateSummary"]
    assert gate["state"] == "pass" and gate["openItemCount"] == 0 and gate["violationCount"] == 0

    kic = bridge.knowledge_integrity_check()
    assert kic["ok"] is True and kic["refusalCount"] == 0, kic


def test_c07_real_ar_bridge_refuses_symlink_broken_symlink_and_spoofed_remove_before_mutation(
    tmp_path: Path,
) -> None:
    """Symlink, broken-symlink, and spoofed remove refuse BEFORE bridge.write_handoff mutates."""
    code, mem = tmp_path / "agents-remember", tmp_path / "coord/memory-repos/ar-agents-remember"
    code_base = _init_git_code(
        code,
        {
            "src/a.py": "X = 1\n",
            "docs/live.md": "# Live\n",
            "docs/sym.md": "# Sym\n",
            "docs/broken.md": "# Broken\n",
        },
    )
    a_blob = _blob(code, code_base, "src/a.py")
    (code / "docs/sym.md").unlink()
    os.symlink("live.md", code / "docs/sym.md")
    (code / "docs/broken.md").unlink()
    os.symlink("/nonexistent/outside/broken.md", code / "docs/broken.md")
    commit_all(code, "replace docs with symlink and broken symlink")

    link = [{"kind": "file", "path": "src/a.py", "blob": a_blob}]
    init_repository(mem)
    _write_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "onboarding/overview.md": "# Overview\n",
            "knowledge/dependents/DPD-AA9999-live.json": canonical_text(
                _dep_doc("DPD-AA9999", "docs/live.md", link, code_base)
            ),
            "knowledge/dependents/DPD-SYM999-sym.json": canonical_text(
                _dep_doc("DPD-SYM999", "docs/sym.md", link, code_base)
            ),
            "knowledge/dependents/DPD-BRK999-broken.json": canonical_text(
                _dep_doc("DPD-BRK999", "docs/broken.md", link, code_base)
            ),
        },
    )
    mem_base = commit_all(mem, f"mem base\n\nCode-Commit: {code_base}")
    _, cfg = _write_enclosure(tmp_path, (code, mem), (code_base, mem_base))
    bridge = InProcessARBridge(cfg, refresh_briefs=False, admission_verified=True)
    bundle = bridge.build_bundle()

    ev = _de.scan_code_deletion_evidence(cfg.code_root, code_base, {}, bundle)
    for did, doc_p in (("DPD-SYM999", "docs/sym.md"), ("DPD-BRK999", "docs/broken.md")):
        st, _ = _de.classify_dependent_document(doc_p, cfg.code_root, ev, hints=(False, True))
        assert st is _dr.DocumentState.UNKNOWN
        err = stage2_relations._validate_dependent_reply(
            {"id": did, "document": doc_p, "document_state": st.value},
            {"action": "retire", "record": None, "history_row": _retire_row(did)},
        )
        assert err is not None and "retire_requires_deleted_document" in err

    spoof_row = {
        "subject": "DPD-AA9999",
        "disposition": "changed",
        "effect": "clarify",
        "reason": "x",
    }
    spoof_err = stage2_relations._validate_dependent_reply(
        {"id": "DPD-AA9999", "document": "docs/live.md", "document_state": "live"},
        {
            "action": "confirm",
            "record": _dr.canonical_dependent_removal("DPD-AA9999"),
            "history_row": spoof_row,
        },
    )
    assert spoof_err is not None and "spoofed_dependent_remove" in spoof_err

    stage0 = replace(_make_stage0(bundle=bundle), leaf_id=_LEAF, base_commit=code_base)
    for did in ("DPD-AA9999", "DPD-SYM999", "DPD-BRK999"):
        bad_draft = HandoffDraft(
            records=[_dr.canonical_dependent_removal(did)], history=[_retire_row(did)]
        )
        ctx = stage3_rejudge.Stage3Inputs(
            cfg=cfg,
            stage0=stage0,
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=bridge,
            client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            draft=bad_draft,
            provenance=ProvenanceLedger(),
        )
        with pytest.raises(_cfg.HarnessAbort) as exc:
            stage3_publish.run_stage3(ctx)
        assert exc.value.stop_reason is _cfg.StopReason.GATE_FAILED
        assert "stage3_dep_guard" in str(exc.value)
    assert bridge.stats.call_counts.get("leaf_write_report", 0) == 0
    for fname in ("DPD-AA9999-live.json", "DPD-SYM999-sym.json", "DPD-BRK999-broken.json"):
        assert (cfg.memory_root / "knowledge/dependents" / fname).is_file()
