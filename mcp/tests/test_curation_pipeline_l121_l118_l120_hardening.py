"""L121 regressions: L118/L120 micro-hardening and Council C-07..C-10."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents_remember.application.curation_pipeline import bundle_gate
from agents_remember.application.curation_pipeline import config as _cfg
from agents_remember.application.curation_pipeline import post_mqc_checkpoint as _pmc
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import StagePromptContext
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dependent_evidence as _de
from agents_remember.application.curation_pipeline.stage2 import dependent_removal as _dr
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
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
)
from knowledge_writer_test_support import commit_all, git
from test_knowledge_worklist import ORIGIN
from test_knowledge_worklist import _init as init_repository

_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"})
_LEAF = "261112-BUG-L121"


def write_text_files(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")


def _blob(repo: Path, commit: str, path: str) -> str:
    return git(repo, "rev-parse", f"{commit}:{path}").strip()


def _dep_doc(did: str, document: str, link: list[dict[str, Any]], commit: str) -> dict[str, Any]:
    return {
        "schema": "ar-dependent/v1",
        "id": did,
        "revision": 1,
        "document": document,
        "stands_on": link,
        "confirmed": {
            "task": "260101-OLD-L1",
            "role": "curator",
            "commit": commit,
            "statement": document,
        },
        "origin": ORIGIN,
    }


def _init_code(root: Path, files: Mapping[str, str]) -> str:
    _init_git_fixture(root)
    write_text_files(root, dict(files))
    return commit_all(root, "base")


def _write_enclosure(
    root: Path, repos: tuple[Path, Path], bases: tuple[str, str]
) -> tuple[WorktreeContract, Any]:
    code, mem = repos
    code_base, mem_base = bases
    coord = root / "coord"
    ctask = ContractTask(
        coordination_root=coord,
        repo_name="agents-remember",
        name="261112_bug",
        workflow_kind="light-task",
        memory_mode="external",
    )
    contract = default_contract(
        ctask,
        leaf=LeafIdentity(worktree_name="121_l121", leaf_id=_LEAF, lifecycle_id="lc-121"),
        code=RepoBranchPlan(
            repo_path=code, source_branch="main", work_branch="main", base_commit=code_base
        ),
        memory=RepoBranchPlan(
            repo_path=mem, source_branch="main", work_branch="main", base_commit=mem_base
        ),
    )
    contract = replace(contract, code_worktree=code, memory_worktree=mem)
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    cfg = replace(
        _make_cfg(root / "run"),
        code_root=code,
        memory_root=mem,
        contract_path=contract.contract_path,
    )
    return contract, cfg


def test_l118_1_l118_2_and_c07_aliases_ancestor_and_key_only_retire(tmp_path: Path) -> None:
    """L118-1 stored/bound aliases, L118-2 file-replaces-dir, and C-07 key-only dependent retire."""
    code, mem = tmp_path / "l118/code", tmp_path / "l118/mem"
    code_base = _init_code(
        code, {"src/a.py": "X = 1\n", "docs/live.md": "# Live\n", "docs/sub/d.md": "# Nested\n"}
    )
    a_blob = _blob(code, code_base, "src/a.py")
    git(code, "rm", "-q", "docs/sub/d.md")
    (code / "docs/sub").write_text("regular file replacing dir\n", encoding="utf-8")
    cand_code = commit_all(code, "replace docs/sub dir with regular file")

    link = [{"kind": "file", "path": "src/a.py", "blob": a_blob}]
    live_dep = {
        **_dep_doc("DPD-LIVE01", "docs/live.md", link, code_base),
        "origin": {"task": "261112-BUG", "leaf": _LEAF, "handoffEntry": "s2-0001"},
    }
    sub_dep = _dep_doc("DPD-SUB001", "docs/sub/d.md", link, code_base)
    init_repository(mem)
    write_text_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "onboarding/overview.md": "# Overview\n",
            "knowledge/dependents/DPD-LIVE01-live.json": canonical_text(live_dep),
            "knowledge/dependents/DPD-SUB001-sub.json": canonical_text(sub_dep),
        },
    )
    mem_base = commit_all(mem, f"seed\n\nCode-Commit: {code_base}")
    _, cfg = _write_enclosure(tmp_path / "l118", (code, mem), (code_base, mem_base))

    built, _ = build_for_request(
        BundleRequest(
            code_repository=code,
            base=code_base,
            candidate=cand_code,
            memory_repository=mem,
            memory_base=mem_base,
            memory_candidate="HEAD",
            owner=_LEAF,
        )
    )
    for it in built.document["obligations"]["worklistItems"]:
        if it.get("subject") == "DPD-SUB001":
            assert it.get("facts", {}).get("documentDeleted") is not True

    s0 = replace(_make_stage0(bundle=dict(built.document)), leaf_id=_LEAF, base_commit=code_base)
    ctx_a = SimpleNamespace(
        cfg=cfg, stage0=s0, stage1=Stage1Result(), stage2=Stage2Result(), bridge=None
    )
    bounds_a = _de.stage3_dep_removal_bounds(ctx_a)
    assert bounds_a.handoff_aliases.get("s2-0001") == "DPD-LIVE01"
    alias_errs = stage2_dtos.validate_patch_pre(
        {
            "upsert_history": [
                {
                    "subject": "handoff:s2-0001",
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "x",
                }
            ]
        },
        dep_bounds=bounds_a,
    )
    assert any("mismatched_retired_dependent_row" in e for e in alias_errs)
    with pytest.raises(_cfg.HarnessAbort) as g_exc:
        _de.guard_outgoing_draft_dependent_removals(
            ctx_a,
            HandoffDraft(
                history=[{"subject": "handoff:s2-0001", "disposition": "retired", "reason": "x"}]
            ),
        )
    assert g_exc.value.stop_reason is _cfg.StopReason.GATE_FAILED
    _assert_c07_key_only_dependent_retirement_blocked(bounds_a)


def _assert_c07_key_only_dependent_retirement_blocked(bounds_a: _dr.DependentRemovalBounds) -> None:
    key_only_rec = {"key": "s2-keydep", "kind": "dependent", "fields": {"document": "docs/live.md"}}
    ret_row = {
        "subject": "handoff:s2-keydep",
        "disposition": "retired",
        "effect": "retire",
        "reason": "bypass",
    }
    pre_errs = stage2_dtos.validate_patch_pre(
        {"upsert_records": [key_only_rec], "upsert_history": [ret_row]},
        dep_bounds=_dr.DependentRemovalBounds(),
    )
    assert any("mismatched_retired_dependent_row" in e for e in pre_errs), pre_errs
    out_errs = _dr.validate_outgoing_draft_dependent_removals(
        HandoffDraft(records=[key_only_rec], history=[ret_row]),
        _dr.DependentRemovalBounds(),
    )
    assert any("mismatched_retired_dependent_row" in e for e in out_errs), out_errs
    # Unrelated non-dependent record kinds stay allowed.
    non_dep_rec = {"key": "s2-fam99", "kind": "family", "fields": {"title": "F"}}
    non_dep_row = {
        "subject": "handoff:s2-fam99",
        "disposition": "retired",
        "effect": "retire",
        "reason": "ok",
    }
    non_dep_errs = _dr.validate_outgoing_draft_dependent_removals(
        HandoffDraft(records=[non_dep_rec], history=[non_dep_row]),
        bounds_a,
    )
    assert non_dep_errs == []


def test_l118_3_l118_5_and_c08_strict_dpd_filename_unreadable_and_contract_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-08: canonical split_record_filename only, unreadable_unknown + contract errors fail closed."""
    assert _dr.parse_dpd_filename_id("DPD-M4NF01-guide.json") == "DPD-M4NF01"
    for bad_name in ("DPD-broken.json", "DPD-corrupt-file.json", "DPD-X-guide.json"):
        assert _dr.parse_dpd_filename_id(bad_name) == ""

    code_m, mem_m = tmp_path / "malf/code", tmp_path / "malf/mem"
    cb_m = _init_code(code_m, {"src/a.py": "X = 1\n", "docs/gone.md": "# Gone\n"})
    b_m = _blob(code_m, cb_m, "src/a.py")
    git(code_m, "rm", "-q", "docs/gone.md")
    commit_all(code_m, "delete gone.md")
    init_repository(mem_m)
    write_text_files(
        mem_m,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-M4NF01-guide.json": canonical_text(
                _dep_doc(
                    "DPD-M4NF01",
                    "docs/gone.md",
                    [{"kind": "file", "path": "src/a.py", "blob": b_m}],
                    cb_m,
                )
            ),
        },
    )
    mb_m = commit_all(mem_m, f"seed\n\nCode-Commit: {cb_m}")
    contract, cfg_m = _write_enclosure(tmp_path / "malf", (code_m, mem_m), (cb_m, mb_m))

    # Corrupt canonical DPD file is unreadable != absent.
    dpd_file = cfg_m.memory_root / "knowledge/dependents/DPD-M4NF01-guide.json"
    orig_txt = dpd_file.read_text(encoding="utf-8")
    dpd_file.write_text("{broken json", encoding="utf-8")
    ctx_m = SimpleNamespace(
        cfg=cfg_m,
        stage0=replace(
            _make_stage0(bundle={"gitMeta": {"memoryBaseCommit": mb_m}}), base_commit=cb_m
        ),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=None,
    )
    bounds_m = _de.stage3_dep_removal_bounds(ctx_m)
    assert "DPD-M4NF01" not in bounds_m.authorized and "DPD-M4NF01" not in bounds_m.already_removed

    # Restore valid DPD and drop unidentifiable DPD-broken.json -> unreadable_unknown fails closed.
    dpd_file.write_text(orig_txt, encoding="utf-8")
    (cfg_m.memory_root / "knowledge/dependents/DPD-broken.json").write_text(
        "{bad", encoding="utf-8"
    )
    assert _de.stage3_dep_removal_bounds(ctx_m).authorized == frozenset()
    (cfg_m.memory_root / "knowledge/dependents/DPD-broken.json").unlink()
    _assert_c08_contract_and_dir_oserror_fail_closed(tmp_path, monkeypatch, contract, cfg_m, cb_m)


def _assert_c08_contract_and_dir_oserror_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: WorktreeContract,
    cfg_m: Any,
    cb_m: str,
) -> None:
    # Missing explicit contract_path and corrupt explicit contract_path fail closed.
    missing_c = tmp_path / "no-such-contract.md"
    corrupt_c = tmp_path / "corrupt-contract.md"
    corrupt_c.write_text("not a valid yaml frontmatter\n", encoding="utf-8")
    for cpath in (missing_c, corrupt_c):
        ws_c = _de.DependentWorkspaceInputs(
            cfg_m.code_root, cfg_m.memory_root, cb_m, {}, {}, contract_path=cpath
        )
        assert _de._resolve_memory_base_ref(ws_c) == (None, True)
        assert _de.authorized_deleted_dependent_ids(ws_c) == frozenset()

    # Rejected recorded_memory_base fails closed.
    ws_bad = _de.DependentWorkspaceInputs(
        cfg_m.code_root,
        cfg_m.memory_root,
        cb_m,
        {},
        {},
        contract=replace(contract, memory_base_commit="deadbeef" * 5),
    )
    assert _de._resolve_memory_base_ref(ws_bad) == (None, True)
    assert _de.authorized_deleted_dependent_ids(ws_bad) == frozenset()

    # Raising bridge.contract fails closed instead of falling open to HEAD.
    class _BrokenBridge:
        @property
        def contract(self) -> WorktreeContract:
            raise ValueError("corrupt bridge contract")

    ctx_brk = SimpleNamespace(
        cfg=SimpleNamespace(
            code_root=cfg_m.code_root, memory_root=cfg_m.memory_root, contract_path=None
        ),
        stage0=replace(_make_stage0(bundle={}), base_commit=cb_m),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=_BrokenBridge(),
    )
    assert _de.stage3_dep_removal_bounds(ctx_brk).authorized == frozenset()

    # Directory scan OSError via os.scandir sets unreadable_unknown=True and fails closed.
    orig_scandir = os.scandir

    def _boom_scandir(path: Any = ".") -> Any:
        if Path(path).name == "dependents":
            raise PermissionError("permission denied")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _boom_scandir)
    _, _, _, unk = _de._collect_disk_dependent_docs(cfg_m.memory_root)
    assert unk is True


def _seed_reverse_retarget_fixture(
    tmp_path: Path,
) -> tuple[Any, str, str, list[dict[str, Any]], Path]:
    code_r, mem_r = tmp_path / "rret/code", tmp_path / "rret/mem"
    cb_r = _init_code(code_r, {"src/a.py": "X = 1\n", "docs/a.md": "# A\n", "docs/b.md": "# B\n"})
    b_r = _blob(code_r, cb_r, "src/a.py")
    git(code_r, "rm", "-q", "docs/b.md")
    commit_all(code_r, "delete docs/b.md")
    init_repository(mem_r)
    link = [{"kind": "file", "path": "src/a.py", "blob": b_r}]
    write_text_files(
        mem_r,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-RRET01-doc.json": canonical_text(
                _dep_doc("DPD-RRET01", "docs/a.md", link, cb_r)
            ),
        },
    )
    mb_r = commit_all(mem_r, f"seed\n\nCode-Commit: {cb_r}")
    _, cfg_r = _write_enclosure(tmp_path / "rret", (code_r, mem_r), (cb_r, mb_r))
    dpd_p = cfg_r.memory_root / "knowledge/dependents/DPD-RRET01-doc.json"
    dpd_p.write_text(
        canonical_text(_dep_doc("DPD-RRET01", "docs/b.md", link, cb_r)), encoding="utf-8"
    )
    return cfg_r, cb_r, mb_r, link, dpd_p


def _roundtrip_checkpoint(cfg_r: Any, s0_r: Any, s2_r: Stage2Result) -> tuple[Any, Any, Any]:
    ckpt = _pmc.build_post_mqc_checkpoint(
        _pmc.CheckpointBuildInputs(
            1,
            "run-r",
            cfg_r.contract_path,
            cfg_r.code_root,
            cfg_r.memory_root,
            s0_r,
            Stage1Result(),
            s2_r,
            HandoffDraft(),
            ProvenanceLedger(),
            (),
            {},
            "c" * 40,
            "m" * 40,
            {},
        )
    )
    loaded = _pmc.load_post_mqc_checkpoint(_pmc.write_post_mqc_checkpoint(cfg_r.out_dir, ckpt))
    rs0, rs1, rs2, _, _, _ = _pmc.restore_stage_objects(loaded)
    return rs0, rs1, rs2


def test_l118_4_reverse_retarget_checkpoint_and_live_recheck(tmp_path: Path) -> None:
    """Reverse-retarget (a.md->b.md, b.md deleted) persists across checkpoint and rechecks disk."""
    cfg_r, cb_r, mb_r, link, dpd_p = _seed_reverse_retarget_fixture(tmp_path)
    s0_r = replace(
        _make_stage0(bundle={"gitMeta": {"memoryBaseCommit": mb_r}}),
        leaf_id=_LEAF,
        base_commit=cb_r,
    )
    s2_r = Stage2Result()
    retire_row = {
        "subject": "DPD-RRET01",
        "disposition": "retired",
        "effect": "retire",
        "reason": "gone",
    }
    be_r = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "DPD-RRET01",
                        "action": "retire",
                        "record": None,
                        "history_row": retire_row,
                    }
                ]
            }
        ]
    )
    bundle_r = {
        "gitMeta": {"memoryBaseCommit": mb_r},
        "obligations": {
            "worklistItems": [
                {
                    "kind": "changed_document",
                    "subject": "DPD-RRET01",
                    "facts": {"document": "docs/b.md", "documentDeleted": True},
                }
            ]
        },
    }
    run_stage2b(
        Stage2Inputs(
            cfg_r,
            s0_r,
            bundle_r,
            BatchModelClient(backend=be_r, system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        ),
        s2_r,
        StagePromptContext(leaf_id=_LEAF, task_doc_ref="leaf.json"),
        exec_stage2_batch,
    )
    assert s2_r.deleted_dependent_docs_by_id == {"DPD-RRET01": "docs/b.md"}
    dpd_p.unlink()
    rs0, rs1, rs2 = _roundtrip_checkpoint(cfg_r, s0_r, s2_r)
    ctx_r2 = SimpleNamespace(cfg=cfg_r, stage0=rs0, stage1=rs1, stage2=rs2, bridge=None)
    bounds_r2 = _de.stage3_dep_removal_bounds(ctx_r2)
    assert "DPD-RRET01" in bounds_r2.authorized and "DPD-RRET01" in bounds_r2.already_removed
    (cfg_r.code_root / "docs/b.md").write_text("# Recreated\n", encoding="utf-8")
    assert "DPD-RRET01" not in _de.stage3_dep_removal_bounds(ctx_r2).authorized
    (cfg_r.code_root / "docs/b.md").unlink()
    dpd_p.write_text(
        canonical_text(_dep_doc("DPD-RRET01", "docs/a.md", link, cb_r)), encoding="utf-8"
    )
    assert "DPD-RRET01" not in _de.stage3_dep_removal_bounds(ctx_r2).authorized


def test_l120_1_c09_c10_canonical_diff_interhunk_recreate_headers_and_strict_hunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-09 interHunkContext=300 + C-10 contiguous headers + strict hunk fallback."""
    code = tmp_path / "code"
    init_repository(code)
    lines = [f"line_{i:02d} = {i}\n" for i in range(1, 26)]
    write_text_files(
        code, {"src/multi.py": "".join(lines), "src/eof_only.py": "a=1\n", "src/same.py": "b=2\n"}
    )
    base_sha = commit_all(code, "seed")
    git(code, "config", "diff.context", "12")
    git(code, "config", "diff.interHunkContext", "300")
    monkeypatch.setenv("GIT_DIFF_OPTS", "-u12")
    mod = list(lines)
    mod[1], mod[19] = "line_02 = 200\n", "line_20 = 2000\n"
    write_text_files(code, {"src/multi.py": "".join(mod), "src/brand_new.py": "x = 1\ny = 2\n"})
    git(code, "rm", "-q", "src/eof_only.py")
    (code / "src/eof_only.py").write_text("a=1", encoding="utf-8")
    git(code, "rm", "-q", "src/same.py")
    (code / "src/same.py").write_text("b=2\n", encoding="utf-8")

    _, diffs = stage0_prep.capture_file_diffs(code, base_sha)
    multi_headers = [ln for ln in diffs["src/multi.py"].splitlines() if ln.startswith("@@ ")]
    assert len(multi_headers) == 2, multi_headers
    assert "@@ -0,0 +1,2 @@" in diffs["src/brand_new.py"]
    extracted = bundle_gate.extract_hunk_block_from_diff(
        diffs["src/brand_new.py"], {"diffBlockHeader": "@@ -0,0 +1,2 @@"}
    )
    assert extracted is not None and "+x = 1" in extracted

    # C-10: contiguous unified headers with zero blank lines after --- / +++.
    eof_lines = diffs["src/eof_only.py"].splitlines()
    assert eof_lines[:3] == ["--- a/src/eof_only.py", "+++ b/src/eof_only.py", "@@ -1 +1 @@"]
    assert r"\ No newline at end of file" in eof_lines
    assert "src/same.py" not in diffs
    _assert_strict_hunk_fallback_and_clamped_aborts(diffs)


def _assert_strict_hunk_fallback_and_clamped_aborts(diffs: Mapping[str, str]) -> None:
    assert bundle_gate.extract_hunk_block_from_diff(diffs["src/multi.py"], {}) is None
    assert (
        bundle_gate.extract_hunk_block_from_diff(
            "Binary files a/img.png and b/img.png differ\n",
            {"diffBlockHeader": "@@ -1,1 +1,1 @@"},
        )
        is None
    )
    assert (
        bundle_gate.extract_hunk_block_from_diff(
            "--- a/x.py\n+++ b/x.py\n+no hunk header\n",
            {"baseSpan": [1, 1], "candidateSpan": [1, 1]},
        )
        is None
    )
    clamped_b = {"truncationReason": "diff_text_clamped"}
    with pytest.raises(HarnessAbort) as meta_exc:
        bundle_gate.resolve_stage2_hunk_diff(
            {"diffText": "[diff clamped]", "diffTruncated": True},
            "src/multi.py",
            (diffs, frozenset()),
            bundle=clamped_b,
            subject="hunk:no-meta",
        )
    assert meta_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    with pytest.raises(HarnessAbort) as bin_exc:
        bundle_gate.resolve_invariant_hunk_diffs(
            "INV-BIN001",
            [
                {
                    "path": "src/bin.dat",
                    "diffBlockHeader": "@@ -1,1 +1,1 @@",
                    "diffText": "[diff clamped]",
                    "diffTruncated": True,
                }
            ],
            ["src/bin.dat"],
            {"src/bin.dat": "Binary files a/src/bin.dat and b/src/bin.dat differ\n"},
            bundle=clamped_b,
        )
    assert bin_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT


def test_l120_3_early_redefer_disposition_parity() -> None:
    """Pure redefer rejects deferred; pure defer rejects re_deferred; mixed/lift parity holds."""
    live_dep = {
        "id": "DPD-DEF001",
        "document": "docs/a.md",
        "document_state": "live",
        "stale": True,
    }
    redef = {
        "targetId": "DFR-000001",
        "reason": "Wait.",
        "owner": "worker",
        "condition": {"note": "n"},
    }
    defer = {"passage": "S1", "reason": "Defer.", "owner": "worker", "condition": {"note": "later"}}
    lift = {"targetId": "DFR-000001", "reason": "Done."}

    def _reply(fields: dict[str, Any], disp: str) -> str | None:
        return stage2_relations._validate_dependent_reply(
            live_dep,
            {
                "action": "redefer",
                "record": {
                    "id": "DPD-DEF001",
                    "key": "DPD-DEF001",
                    "kind": "dependent",
                    "fields": fields,
                },
                "history_row": {"subject": "DPD-DEF001", "disposition": disp, "reason": "x"},
            },
        )

    assert "dependent_redefer_requires_deferred" in (_reply({"redefer": redef}, "deferred") or "")
    assert _reply({"redefer": redef}, "re_deferred") is None
    assert "dependent_redefer_requires_deferred" in (_reply({"defer": defer}, "re_deferred") or "")
    assert _reply({"defer": defer}, "deferred") is None
    assert _reply({"defer": defer, "redefer": redef}, "deferred") is None
    assert _reply({"defer": defer, "redefer": redef}, "re_deferred") is None
    assert _reply({"lift": lift, "redefer": redef}, "re_deferred") is not None
    assert _reply({"lift": lift, "redefer": redef}, "deferral_lifted") is None
