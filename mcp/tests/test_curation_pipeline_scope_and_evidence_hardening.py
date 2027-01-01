"""Regression tests for repair scope bounds, cover merges, dependent aliases, and family prov."""

from __future__ import annotations

import os
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents_remember.application.curation_pipeline import config as _cfg
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    merge_history_rows,
)
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dependent_evidence as _de
from agents_remember.application.curation_pipeline.stage2 import dependent_removal as _dr
from agents_remember.application.curation_pipeline.stage2 import dtos as _dtos
from agents_remember.application.curation_pipeline.stage2 import family_history as _fh
from agents_remember.application.curation_pipeline.stage2 import knowledge as _s2k
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import mqc as _mqc
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_writer import WriteRequest, write_knowledge
from agents_remember.application.knowledge_writer.memory_state import Owner
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    default_contract,
    write_contract,
)
from knowledge_writer_test_support import commit_all, git
from test_knowledge_worklist import _init as init_repository
from test_knowledge_worklist import invariant as seed_invariant


def _write_text_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _make_cfg(root: Path) -> _cfg.PipelineConfig:
    for d in ("code", "mem", "out", "coord"):
        (root / d).mkdir(parents=True, exist_ok=True)
    cp = _write_text_files(root, {"contract.md": "# contract\n", "config.json": "{}\n"})
    del cp
    return _cfg.PipelineConfig(
        contract_path=root / "contract.md",
        code_root=root / "code",
        memory_root=root / "mem",
        out_dir=root / "out",
        config_path=root / "config.json",
        ar=_cfg.PipelineARSettings(repo_id="demo", coordination_root=root / "coord"),
    )


def _seed_deleted_dep_repos(root: Path) -> tuple[Path, Path, str, str]:
    code, mem = root / "code", root / "mem"
    init_repository(code)
    _write_text_files(code, {"src/a.py": "X = 1\n", "docs/gone.md": "# Gone\n"})
    cb = commit_all(code, "seed code")
    git(code, "rm", "-q", "docs/gone.md")
    commit_all(code, "delete docs/gone.md")
    init_repository(mem)
    _write_text_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: '{"schema":"ar-memory-layout/v1","version":1}\n',
            "knowledge/dependents/DPD-AA1111-gone.json": canonical_text(
                {
                    "schema": "ar-dependent/v1",
                    "id": "DPD-AA1111",
                    "document": "docs/gone.md",
                    "standsOn": [],
                    "lastConfirmed": cb,
                    "origin": {"leaf": "LEAF-1", "handoffEntry": "s2-0001"},
                }
            ),
        },
    )
    mb = commit_all(mem, f"seed mem\n\nCode-Commit: {cb}")
    return code, mem, cb, mb


# ---------------------------------------------------------------------------
# Item 1: build_repair_patch_scope omitted-invariant_id & canonical INV-*
# ---------------------------------------------------------------------------


def test_build_repair_patch_scope_derives_omitted_invariant_strictly_from_allowed_hist(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path / "scope")
    draft = HandoffDraft(
        entries=[
            {"id": "s2-0001", "title": "New omitted-inv rule 1"},
            {"id": "s2-0002", "title": "New omitted-inv rule 2"},
            {"id": "s2-0003", "invariant_id": "INV-111111", "keep": ["statement"]},
            {"id": "s2-0004", "invariant_id": "INV-222222", "keep": ["statement"]},
            {"id": "s2-0005", "invariant_id": "handoff:s2-0009", "keep": ["statement"]},
        ]
    )
    ctx = Stage3Inputs(
        cfg,
        Stage0State("LEAF-1", "t.json", "a" * 40, {}, {}, {}, [], {}),
        Stage1Result(),
        Stage2Result(),
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        draft,
        ProvenanceLedger(),
    )
    bounds = (
        frozenset({"s2-0001", "handoff:s2-0001", "INV-111111", "handoff:s2-0009"}),
        frozenset({"handoff:s2-0002"}),
        frozenset(),
    )
    scope = _mqc.build_repair_patch_scope(ctx, bounds)
    assert scope.allowed_entry_ids == frozenset({"s2-0002", "s2-0003"})
    scope2 = _mqc.build_repair_patch_scope(
        ctx, (frozenset({"INV-111111"}), frozenset({"handoff:s2-0009"}), frozenset())
    )
    assert scope2.allowed_entry_ids == frozenset({"s2-0003", "s2-0005"})


# ---------------------------------------------------------------------------
# Item 2, P2-2 & C-10/C06: Cover merge precedence + writer-compatible downgrade
# ---------------------------------------------------------------------------


def test_merge_history_rows_forbids_path_plus_remove_and_honors_winning_disposition() -> None:
    moving = {"id": "RLZ-1", "path": "src/moved.py"}
    removing = {"id": "RLZ-1", "remove": True}
    m1 = merge_history_rows(
        {"subject": "INV-1", "disposition": "changed", "effect": "clarify", "covers": [moving]},
        {"subject": "INV-1", "disposition": "moved", "covers": [removing]},
    )
    assert m1["covers"] == [moving] and "remove" not in m1["covers"][0]
    m2 = merge_history_rows(
        {"subject": "INV-1", "disposition": "moved", "covers": [moving]},
        {"subject": "INV-1", "disposition": "changed", "effect": "narrow", "covers": [removing]},
    )
    assert m2["covers"] == [removing] and "path" not in m2["covers"][0]
    # Stronger bare ID beats weaker remove:true in both argument orders.
    b1 = merge_history_rows(
        {"subject": "INV-1", "disposition": "changed", "effect": "clarify", "covers": ["RLZ-1"]},
        {"subject": "INV-1", "disposition": "moved", "covers": [removing]},
    )
    b2 = merge_history_rows(
        {"subject": "INV-1", "disposition": "moved", "covers": [removing]},
        {"subject": "INV-1", "disposition": "changed", "effect": "clarify", "covers": ["RLZ-1"]},
    )
    assert b1["covers"] == ["RLZ-1"] and b2["covers"] == ["RLZ-1"]
    # P2-2: moved bare-ID + changed remove:true -> stronger changed row retains remove:true.
    b3 = merge_history_rows(
        {"subject": "INV-1", "disposition": "moved", "covers": ["RLZ-1"]},
        {"subject": "INV-1", "disposition": "changed", "effect": "narrow", "covers": [removing]},
    )
    assert b3["disposition"] == "changed" and b3["covers"] == [removing]


def _sample_ungrounded_remove_ans() -> dict[str, Any]:
    return {
        "id": "INV-AAA111",
        "disposition": "changed",
        "diff_quote": "not in diff",
        "record_quote": "not in corpus",
        "entries": [],
        "records": [],
        "history_row": {
            "subject": "INV-AAA111",
            "disposition": "changed",
            "effect": "narrow",
            "covers": [{"id": "RLZ-111111", "remove": True}],
            "reason": "ungrounded claim",
        },
    }


def test_ungrounded_downgrade_refuses_retired_and_non_reanchored_covers() -> None:
    prov, ans = ProvenanceLedger(), _sample_ungrounded_remove_ans()
    for guard in (
        _s2k.DowngradeGuard(entry_set_change_ids=frozenset({"RLZ-111111"})),
        _s2k.DowngradeGuard(reanchored_cover_ids=frozenset()),
    ):
        err = _s2k.validate_invariant_reply(
            ans,
            ("Rule", {"src/a.py": "+x"}, ["RLZ-111111"], guard),
            check_quotes=False,
            owned_entry_ids=frozenset({"RLZ-111111"}),
        )
        assert err is not None and "incompatible_quote_downgrade" in err
        pctx_bad = _s2k.InvariantPrepContext(
            "moved",
            {"src/a.py": "+x"},
            "Rule",
            False,
            prov,
            ["RLZ-111111"],
            entry_set_change_ids=guard.entry_set_change_ids,
            reanchored_cover_ids=guard.reanchored_cover_ids,
        )
        with pytest.raises(_cfg.HarnessAbort) as exc:
            _s2k.prepare_invariant_payload("INV-AAA111", ans, pctx_bad)
        assert exc.value.stop_reason is _cfg.StopReason.GATE_FAILED


def _seed_reanchored_writer_world(root: Path) -> tuple[Path, Path]:
    code, mem = root / "c", root / "m"
    init_repository(code)
    _write_text_files(code, {"src/a.py": "def fn():\n    return 1\n"})
    cb = commit_all(code, "seed")
    _write_text_files(code, {"src/a.py": "# shifted\n\ndef fn():\n    return 1\n"})
    commit_all(code, "shift line")
    init_repository(mem)
    tree = git(code, "rev-parse", f"{cb}^{{tree}}")
    trees = CodeTrees.open(code, tree, tree)
    blob = trees.base()["src/a.py"]
    loc = {"kind": "symbol", "name": "fn"}
    resolved = trees.resolve("src/a.py", loc, blob, blob)
    assert resolved is not None
    rlz_entry = {
        "id": "RLZ-111111",
        "invariant": "INV-AAA111",
        "role": "primary-authority",
        "rationale": "Owns fn.",
        "anchor": {"locator": loc, "blob": blob, "content": resolved.content},
    }
    _write_text_files(
        mem,
        {
            LAYOUT_MARKER_PATH: canonical_text(
                {"schema": "ar-memory-layout/v2", "conversion": "1"}
            ),
            "knowledge/invariants/INV-AAA111-rule.json": seed_invariant("INV-AAA111"),
            "onboarding/src/a.py.json": canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": "src/a.py",
                    "references": {},
                    "realizes": [rlz_entry],
                }
            ),
        },
    )
    commit_all(mem, f"seed mem\n\nCode-Commit: {cb}")
    return code, mem


def test_ungrounded_downgrade_reanchored_entry_passes_real_writer_and_refuses_absent(
    tmp_path: Path,
) -> None:
    prov, ans = ProvenanceLedger(), _sample_ungrounded_remove_ans()
    code, mem = _seed_reanchored_writer_world(tmp_path)
    pctx_ok = _s2k.InvariantPrepContext(
        "moved",
        {"src/a.py": "+# shifted"},
        "Rule",
        True,
        prov,
        ["RLZ-111111"],
        reanchored_cover_ids=frozenset({"RLZ-111111"}),
        memory_root=mem,
    )
    disp, ents, recs, out_h, down = _s2k.prepare_invariant_payload("INV-AAA111", ans, pctx_ok)
    assert down and disp == "moved" and out_h["covers"] == [{"id": "RLZ-111111"}]
    wr = write_knowledge(
        WriteRequest(
            memory_root=mem,
            code_root=code,
            owner=Owner(task="T1", kind="leaf", id="L1"),
            handoff_path="h.json",
            document={"entries": ents, "records": recs, "history": [out_h]},
            commit=False,
            worklist={"schema": "ar-worklist/v1", "items": []},
        )
    )
    assert wr.state == "planned", (wr.problems, wr.violations)
    _write_text_files(
        mem,
        {
            "onboarding/src/a.py.json": canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": "src/a.py",
                    "references": {},
                    "realizes": [],
                }
            )
        },
    )
    with pytest.raises(_cfg.HarnessAbort):
        _s2k.prepare_invariant_payload("INV-AAA111", ans, pctx_ok)


def _seed_mixed_cover_writer_world(root: Path) -> tuple[Path, Path]:
    code, mem = root / "c", root / "m"
    init_repository(code)
    _write_text_files(
        code,
        {
            "src/live.py": "def live_fn():\n    return 2\n",
            "src/gone.py": "def gone_fn():\n    return 1\n",
        },
    )
    cb = commit_all(code, "seed both")
    (code / "src/gone.py").unlink()
    _write_text_files(code, {"src/live.py": "# moved\n\ndef live_fn():\n    return 2\n"})
    commit_all(code, "delete gone and shift live")
    init_repository(mem)
    tree = git(code, "rev-parse", f"{cb}^{{tree}}")
    trees = CodeTrees.open(code, tree, tree)

    def _entry(eid: str, rel: str, sym: str) -> dict[str, Any]:
        blob = trees.base()[rel]
        loc = {"kind": "symbol", "name": sym}
        res = trees.resolve(rel, loc, blob, blob)
        assert res is not None
        return {
            "id": eid,
            "invariant": "INV-AAA111",
            "role": "primary-authority",
            "rationale": f"Owns {sym}.",
            "anchor": {"locator": loc, "blob": blob, "content": res.content},
        }

    _write_text_files(
        mem,
        {
            LAYOUT_MARKER_PATH: canonical_text(
                {"schema": "ar-memory-layout/v2", "conversion": "1"}
            ),
            "knowledge/invariants/INV-AAA111-rule.json": seed_invariant("INV-AAA111"),
            "onboarding/src/live.py.json": canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": "src/live.py",
                    "references": {},
                    "realizes": [_entry("RLZ-222222", "src/live.py", "live_fn")],
                }
            ),
            "onboarding/src/gone.py.json": canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": "src/gone.py",
                    "references": {},
                    "realizes": [_entry("RLZ-111111", "src/gone.py", "gone_fn")],
                }
            ),
        },
    )
    commit_all(mem, f"seed mem\n\nCode-Commit: {cb}")
    return code, mem


def test_mixed_covers_with_live_path_and_deleted_remove_refuse_downgrade_and_real_writer(
    tmp_path: Path,
) -> None:
    code, mem = _seed_mixed_cover_writer_world(tmp_path)
    req_ids = ["RLZ-222222", "RLZ-111111"]
    mixed_ans = {
        "id": "INV-AAA111",
        "disposition": "changed",
        "diff_quote": "ungrounded",
        "record_quote": "ungrounded",
        "entries": [],
        "records": [],
        "history_row": {
            "subject": "INV-AAA111",
            "disposition": "changed",
            "effect": "narrow",
            "covers": [
                {"id": "RLZ-222222", "path": "src/live.py"},
                {"id": "RLZ-111111", "remove": True},
            ],
            "reason": "mixed ungrounded claim",
        },
    }
    guard = _s2k.DowngradeGuard(
        reanchored_cover_ids=frozenset({"RLZ-222222"}), memory_root=mem, code_root=code
    )
    err = _s2k.validate_invariant_reply(
        mixed_ans,
        ("Rule", {"src/live.py": "+# moved"}, req_ids, guard),
        check_quotes=False,
        owned_entry_ids=frozenset(req_ids),
    )
    assert err is not None and "incompatible_quote_downgrade" in err and "RLZ-111111" in err
    pctx_bad = _s2k.InvariantPrepContext(
        "moved",
        {"src/live.py": "+# moved"},
        "Rule",
        True,
        ProvenanceLedger(),
        req_ids,
        reanchored_cover_ids=frozenset({"RLZ-222222"}),
        memory_root=mem,
        code_root=code,
    )
    with pytest.raises(_cfg.HarnessAbort) as exc:
        _s2k.prepare_invariant_payload("INV-AAA111", mixed_ans, pctx_bad)
    assert exc.value.stop_reason is _cfg.StopReason.GATE_FAILED
    bad_row = {
        "subject": "INV-AAA111",
        "disposition": "moved",
        "covers": [{"id": "RLZ-222222", "path": "src/live.py"}, {"id": "RLZ-111111"}],
        "reason": "would fail writer",
    }
    wr_bad = write_knowledge(
        WriteRequest(
            memory_root=mem,
            code_root=code,
            owner=Owner(task="T1", kind="leaf", id="L1"),
            handoff_path="h.json",
            document={"entries": [], "records": [], "history": [bad_row]},
            commit=False,
            worklist={"schema": "ar-worklist/v1", "items": []},
        )
    )
    assert wr_bad.state == "refused"
    no_reanch = _s2k.DowngradeGuard(
        reanchored_cover_ids=frozenset(), memory_root=mem, code_root=code
    )
    assert _s2k.downgrade_incompatibility_reason(mixed_ans, ["RLZ-222222"], no_reanch) is not None
    ghost_ans = {
        **mixed_ans,
        "history_row": {
            "subject": "INV-AAA111",
            "disposition": "changed",
            "covers": [{"id": "RLZ-111111", "path": "src/ghost.py"}],
        },
    }
    assert _s2k.downgrade_incompatibility_reason(ghost_ans, req_ids, guard) is not None


# ---------------------------------------------------------------------------
# Item 3 & Item 4 / C-10 C08: Key-only shadow, scandir post-lstat & alias fail-closed
# ---------------------------------------------------------------------------


def test_key_only_dependent_record_shadows_stored_authorized_dpd_alias() -> None:
    bounds = _dr.DependentRemovalBounds(
        authorized=frozenset({"DPD-AUTH01"}),
        already_removed=frozenset({"DPD-AUTH01"}),
        handoff_aliases={"s2-0001": "DPD-AUTH01"},
    )
    key_only_dep = {"key": "s2-0001", "kind": "dependent", "fields": {"document": "docs/live.md"}}
    retire_row = {
        "subject": "handoff:s2-0001",
        "disposition": "retired",
        "effect": "retire",
        "reason": "borrow",
    }
    assert "s2-0001" not in _dr.effective_dependent_handoff_aliases(
        bounds.handoff_aliases, [key_only_dep]
    )
    pre_errs = _dtos.validate_patch_pre(
        {"upsert_records": [key_only_dep], "upsert_history": [retire_row]}, dep_bounds=bounds
    )
    out_errs = _dr.validate_outgoing_draft_dependent_removals(
        HandoffDraft(records=[key_only_dep], history=[retire_row]), bounds
    )
    ret_errs = _dtos.validate_patch_pre(
        {"upsert_history": [retire_row]},
        draft=HandoffDraft(records=[key_only_dep]),
        dep_bounds=bounds,
    )
    assert all(
        any("mismatched_retired_dependent_row" in e for e in es)
        for es in (pre_errs, out_errs, ret_errs)
    )


def test_dependent_evidence_scandir_chmod_post_lstat_and_alias_scan_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, mem, cb, mb = _seed_deleted_dep_repos(tmp_path / "scan")
    absent_mem = tmp_path / "empty-mem"
    absent_mem.mkdir()
    assert _de._collect_disk_dependent_docs(absent_mem)[3] is False
    dep_dir = mem / "knowledge" / "dependents"
    if os.geteuid() != 0:
        orig_mode = stat.S_IMODE(dep_dir.stat().st_mode)
        os.chmod(dep_dir, 0o000)
        try:
            assert _de._collect_disk_dependent_docs(mem)[3] is True
            assert (
                _de.authorized_deleted_dependent_ids(
                    _de.DependentWorkspaceInputs(code, mem, cb, {}, {})
                )
                == frozenset()
            )
        finally:
            os.chmod(dep_dir, orig_mode)
    sym_mem = tmp_path / "sym-mem"
    (sym_mem / "knowledge").mkdir(parents=True)
    os.symlink(dep_dir, sym_mem / "knowledge" / "dependents")
    assert _de._collect_disk_dependent_docs(sym_mem)[3] is True

    # C-10/C08: FileNotFoundError on os.scandir AFTER lstat succeeds must fail closed (True).
    monkeypatch.setattr(
        os, "scandir", lambda _p: (_ for _ in ()).throw(FileNotFoundError("vanished"))
    )
    assert _de._scan_dpd_json_paths(mem) == ([], True)
    ctx = SimpleNamespace(
        cfg=SimpleNamespace(code_root=code, memory_root=mem, contract_path=None),
        stage0=SimpleNamespace(
            leaf_id="LEAF-1",
            base_commit=cb,
            file_diffs={},
            bundle={"gitMeta": {"memoryBaseCommit": mb}},
        ),
        stage1=SimpleNamespace(post_stage1_bundle={"gitMeta": {"memoryBaseCommit": mb}}),
        stage2=Stage2Result(),
    )
    bounds = _de.stage3_dep_removal_bounds(ctx)
    assert bounds.aliases_unreadable is True
    hist_only = {
        "subject": "handoff:s2-0001",
        "disposition": "retired",
        "effect": "retire",
        "reason": "r",
    }
    out_errs = _dr.validate_outgoing_draft_dependent_removals(
        HandoffDraft(history=[hist_only]), bounds
    )
    patch_errs = _dtos.validate_patch_pre({"upsert_history": [hist_only]}, dep_bounds=bounds)
    assert any("ambiguous_retired_handoff_subject" in e for e in out_errs)
    assert any("ambiguous_retired_handoff_subject" in e for e in patch_errs)


def test_dependent_evidence_contract_precedence_and_ctx_contract(tmp_path: Path) -> None:
    code, mem, cb, mb = _seed_deleted_dep_repos(tmp_path / "contract")
    bundle_meta = {"gitMeta": {"memoryBaseCommit": mb}}
    ws_err = _de.DependentWorkspaceInputs(code, mem, cb, {}, bundle_meta, contract_error=True)
    assert _de._resolve_memory_base_ref(ws_err) == (None, True)
    assert _de.authorized_deleted_dependent_ids(ws_err) == frozenset()

    corrupt_c = tmp_path / "corrupt.md"
    corrupt_c.write_text("corrupt\n", encoding="utf-8")
    ws_corrupt = _de.DependentWorkspaceInputs(
        code, mem, cb, {}, bundle_meta, contract_path=corrupt_c
    )
    assert _de._resolve_memory_base_ref(ws_corrupt) == (None, True)

    ctask = ContractTask(
        name="261210_demo",
        repo_name="demo",
        coordination_root=tmp_path / "coord-encl",
        workflow_kind="light-task",
        memory_mode="external",
    )
    real_c = replace(
        default_contract(
            ctask,
            leaf=LeafIdentity("01_leaf", "LEAF-1", "lc-1"),
            code=RepoBranchPlan(code, "main", "main", cb),
            memory=RepoBranchPlan(mem, "main", "main", "deadbeef" * 5),
        ),
        code_worktree=code,
        memory_worktree=mem,
    )
    real_c.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(real_c.contract_path, real_c)
    ws_real = _de.DependentWorkspaceInputs(
        code, mem, cb, {}, bundle_meta, contract_path=real_c.contract_path
    )
    assert _de._resolve_memory_base_ref(ws_real) == (None, True)

    for bad_contract in (None, "not-a-contract", SimpleNamespace(leaf_id="LEAF-1")):
        ctx = SimpleNamespace(
            cfg=SimpleNamespace(code_root=code, memory_root=mem, contract_path=None),
            stage0=SimpleNamespace(
                leaf_id="LEAF-1", base_commit=cb, file_diffs={}, bundle=bundle_meta
            ),
            stage1=SimpleNamespace(post_stage1_bundle=bundle_meta),
            stage2=Stage2Result(),
            bridge=SimpleNamespace(contract=bad_contract),
        )
        assert _de._ctx_contract(ctx) == (None, True)
        assert _de.stage3_dep_removal_bounds(ctx).authorized == frozenset()


# ---------------------------------------------------------------------------
# Item 5 & C-10 C05: Family provenance parents merged even when both kinds exist
# ---------------------------------------------------------------------------


def test_family_history_merges_trigger_parents_across_opposite_and_existing_both_kinds(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    fdir = mem / "knowledge" / "families"
    fdir.mkdir(parents=True)
    (fdir / "FAM-0001-core.json").write_text(
        canonical_text(
            {
                "schema": "ar-family/v1",
                "id": "FAM-0001",
                "title": "Core Family",
                "routes": ["src/core"],
                "members": ["INV-0001", "INV-0002"],
            }
        ),
        encoding="utf-8",
    )
    draft = HandoffDraft(
        entries=[
            {"id": "e1", "invariant_id": "INV-0001", "path": "src/extra/helper.py"},
            {
                "id": "e2",
                "invariant_id": "INV-0002",
                "target": [{"path": "src/other/util.py", "locator": {"kind": "file"}}],
            },
        ],
        history=[{"subject": "FAM-0001", "disposition": "no_impact", "reason": "reviewed"}],
    )
    prov = ProvenanceLedger(
        items=[
            ProvenanceItem("history", "FAM-0001", "call-fam", "stage2b_families", "sha-fam"),
            ProvenanceItem("entry", "e1", "call-inv-1", "stage2a_knowledge", "sha-1"),
            ProvenanceItem("entry", "e2", "call-inv-2", "stage2a_knowledge", "sha-2"),
        ]
    )
    _fh.sync_family_member_routes(draft, memory_root=mem, provenance=prov)
    rec_prov = next(i for i in prov.items if i.item_kind == "record" and i.item_key == "FAM-0001")
    hist_prov = next(i for i in prov.items if i.item_kind == "history" and i.item_key == "FAM-0001")
    assert rec_prov.source_call_id == "call-fam"
    assert set(rec_prov.parent_call_ids) == {"call-inv-1", "call-inv-2"}
    assert set(hist_prov.parent_call_ids) == {"call-inv-1", "call-inv-2"}

    # C-10/C05: Incremental draft with BOTH provenance kinds already present merges new trigger call IDs.
    draft.entries.append({"id": "e3", "invariant_id": "INV-0001", "path": "src/third/mod.py"})
    prov.items.append(ProvenanceItem("entry", "e3", "call-inv-3", "stage3_repair", "sha-3"))
    _fh.sync_family_member_routes(draft, memory_root=mem, provenance=prov)
    rec_prov2 = next(i for i in prov.items if i.item_kind == "record" and i.item_key == "FAM-0001")
    hist_prov2 = next(
        i for i in prov.items if i.item_kind == "history" and i.item_key == "FAM-0001"
    )
    assert rec_prov2.source_call_id == "call-fam" and hist_prov2.source_call_id == "call-fam"
    assert set(rec_prov2.parent_call_ids) == {"call-inv-1", "call-inv-2", "call-inv-3"}
    assert set(hist_prov2.parent_call_ids) == {"call-inv-1", "call-inv-2", "call-inv-3"}
