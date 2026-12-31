"""Unit, end-to-end, negative-control, checkpoint, and table-parity tests for Stage 1 targets."""

from __future__ import annotations

import copy
import itertools
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import (
    STAGE1_DELETED_UNCARDED_PHASE,
    STAGE1_DELETED_UNCARDED_RULE,
    CallOrigin,
    DeterministicOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    apply_repair_patch,
    register_emitted,
    write_strict_handoff,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_FILENAME,
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.prompts import build_stage1_cards_prompt
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1 import targets as stage1_targets
from agents_remember.application.curation_pipeline.stage1.cards import (
    Stage1Inputs,
    Stage1Result,
    _CardWork,
    _chunk_work,
    _parse_and_plan,
    run_scoped_card_directives,
    run_stage1,
)
from agents_remember.application.curation_pipeline.stage1.targets import (
    CardPresence,
    PathLstatState,
    ScopeActionKind,
    Stage1TargetObs,
    Stage1TargetRoots,
    classify_stage1_targets,
    derive_allowed_actions,
    emit_deleted_uncarded_traces,
    inspect_confined_lstat,
    should_short_circuit_deleted_uncarded,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_worklist.leaf import (
    leaf_worklist,
    persist_worklist,
    worklist_path,
)
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.models.curation_pipeline.records import (
    ProvenanceAdmissionObs,
    ProvenanceItemKind,
    deterministic_provenance_exempt,
    provenance_item_admitted,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _git_fixture,
    _init_git_fixture,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)

_VALID_DIGEST = f"sha256:{'a' * 64}"


def _prov_by_key(prov: ProvenanceLedger) -> dict[tuple[str, str], ProvenanceItem]:
    return {(it.item_kind, it.item_key): it for it in prov.items}


def _hist_by_subject(draft: HandoffDraft) -> dict[str, dict[str, Any]]:
    return {str(h.get("subject") or ""): h for h in draft.history}


def _write_deleted_contract(
    tmp_path: Path, code: Path, mem: Path, code_base: str, mem_base: str
) -> Path:
    coord = tmp_path / "coord"
    task_root = coord / "tasks" / "agents-remember" / "261210_deleted-fixture"
    encl = task_root / "enclosures" / "261210-del-l1"
    encl.mkdir(parents=True)
    (task_root / "task.md").write_text("# Task\n", encoding="utf-8")
    contract_path = encl / "series-contract.md"
    contract_path.write_text(
        "---\n"
        "schema: ar-series-contract/v1\n"
        "schemaVersion: 1.0\n"
        "kind: leaf\n"
        "task_id: 261210_DELETED-FIXTURE\n"
        "task_name: 261210_deleted-fixture\n"
        "repo_name: agents-remember\n"
        "workflow_kind: light-task\n"
        "memory_mode: external\n"
        "coordination:\n"
        f"  root: {coord}\n"
        f"  task_root: {task_root}\n"
        f"  series_contract_path: {contract_path}\n"
        f"  task_artifact: {task_root / 'task.md'}\n"
        f"  worktree_group: {tmp_path}\n"
        "  leaf_id: 261210-DEL-L1\n"
        "code:\n"
        f"  repo_path: {code}\n"
        "  source_branch: main\n"
        "  work_branch: main\n"
        f"  base_commit: {code_base}\n"
        f"  worktree: {code}\n"
        "lifecycle:\n"
        "  id: lifecycle-fixture\n"
        "memory:\n"
        "  mode: external\n"
        f"  repo_path: {mem}\n"
        "  source_branch: main\n"
        "  work_branch: main\n"
        f"  base_commit: {mem_base}\n"
        f"  worktree: {mem}\n"
        f"  ledger: {mem / 'memory.md'}\n"
        "human_review:\n"
        "  status: pending-review\n"
        "  approved_for_commit: no\n"
        "closeout:\n"
        "  status: not-started\n"
        "---\n",
        encoding="utf-8",
    )
    return contract_path


def _deleted_uncarded_bundle(path: str = "src/old.py", **opts: Any) -> dict[str, Any]:
    candidate_blob = opts.get("candidate_blob")
    rec: dict[str, Any] = {
        "worklistItemId": "wl-1",
        "worklistItemKind": (
            "unexplained_file" if candidate_blob is not None else "unexplained_hunk"
        ),
        "path": path,
        "status": opts.get("status", "deleted"),
        "coverageState": "uncovered",
        "admits": ["onboarding_trace"],
        "satisfiedBy": None,
        "deleteOnly": True,
        "identicalGroupMembers": opts.get("members") or [],
    }
    if candidate_blob is not None:
        rec["candidateBlob"] = candidate_blob
    else:
        rec["candidateSha256"] = opts.get("candidate_sha", "absent")
    if extra_rec := opts.get("extra_rec"):
        rec.update(extra_rec)
    bundle: dict[str, Any] = {
        "unexplainedHunks": [rec, *(opts.get("extra_unexp") or ())],
        "obligations": {
            "worklistItems": list(opts.get("extra_wl") or ()),
            "referenceAnchors": {"bySidecar": list(opts.get("by_sidecar") or ())},
        },
    }
    return bundle


def _assert_stage1_obs_invariants(obs: Stage1TargetObs) -> bool:
    sc = should_short_circuit_deleted_uncarded(obs)
    expected_sc = (
        obs.scope_kind is ScopeActionKind.NORMAL
        and not obs.is_overview
        and obs.card_state is CardPresence.ABSENT
        and obs.sidecar_absent
        and not obs.memory_pair_other_side
        and not obs.has_ref_anchor_entry
        and not obs.sidecar_unreadable
        and not obs.counted_card_change
        and not obs.has_required_stale_refs
        and obs.has_bound_sources
        and obs.all_sources_bundle_deleted
        and obs.all_sources_lstat_absent
        and not obs.source_live_regular
        and not obs.rename_or_mixed_group
    )
    assert sc is expected_sc
    acts = derive_allowed_actions(obs)
    assert len(acts) >= 1
    if obs.card_state is CardPresence.REGULAR_FILE:
        assert "create" not in acts
        assert (obs.scope_kind is not ScopeActionKind.NORMAL) or ("delete" in acts)
    else:
        assert "update" not in acts and "delete" not in acts
    if obs.card_state is CardPresence.ABSENT and not obs.sidecar_absent:
        assert acts == ("unchanged",)
    if (
        obs.card_state is CardPresence.ABSENT
        and not obs.is_overview
        and (not obs.source_live_regular or obs.all_sources_bundle_deleted)
    ):
        assert "create" not in acts
    assert (obs.scope_kind is not ScopeActionKind.SCOPED_EDIT) or ("delete" not in acts)
    assert (obs.scope_kind is not ScopeActionKind.SCOPED_NOTE_ONLY) or (
        "delete" not in acts and "create" not in acts
    )
    assert (not obs.has_required_stale_refs) or ("unchanged" not in acts) or acts == ("unchanged",)
    return sc


def test_exhaustive_stage1_target_obs_table_parity() -> None:
    """Exhaustive 36,864-state sweep matching the pure finite Stage 1 policy model."""
    checked = 0
    short_circuit_count = 0
    for card_state in CardPresence:
        for scope in ScopeActionKind:
            for bits in itertools.product((False, True), repeat=12):
                obs = Stage1TargetObs(
                    is_overview=bits[0],
                    card_state=card_state,
                    sidecar_absent=bits[1],
                    memory_pair_other_side=bits[2],
                    has_ref_anchor_entry=bits[3],
                    sidecar_unreadable=bits[4],
                    counted_card_change=bits[5],
                    has_required_stale_refs=bits[6],
                    has_bound_sources=bits[7],
                    all_sources_bundle_deleted=bits[8],
                    all_sources_lstat_absent=bits[9],
                    source_live_regular=bits[10],
                    rename_or_mixed_group=bits[11],
                    scope_kind=scope,
                )
                checked += 1
                short_circuit_count += int(_assert_stage1_obs_invariants(obs))
    assert checked == 3 * 3 * (2**12)
    assert short_circuit_count == 1


def test_exhaustive_provenance_admission_obs_table_parity() -> None:
    """Exhaustive 3,072-state sweep matching the pure finite provenance admission policy."""
    checked = 0
    for kind in ProvenanceItemKind:
        for bits in itertools.product((False, True), repeat=10):
            (
                has_item,
                call_logged,
                has_call,
                is_onb,
                has_det,
                rule_ok,
                phase_ok,
                subj_ok,
                ev_ok,
                disp_ok,
            ) = bits
            obs = ProvenanceAdmissionObs(
                item_kind=kind,
                has_provenance_item=has_item,
                logged_call_present=call_logged,
                has_source_call_id=has_call,
                key_is_onboarding=is_onb,
                has_deterministic_origin=has_det,
                deterministic_rule_ok=rule_ok,
                deterministic_phase_ok=phase_ok,
                deterministic_subject_matches=subj_ok,
                deterministic_evidence_valid=ev_ok,
                history_disposition_no_impact=disp_ok,
            )
            checked += 1
            exempt = deterministic_provenance_exempt(obs)
            admitted = provenance_item_admitted(obs)
            expected_exempt = (
                has_item
                and kind is ProvenanceItemKind.HISTORY
                and is_onb
                and has_det
                and not has_call
                and rule_ok
                and phase_ok
                and subj_ok
                and ev_ok
                and disp_ok
            )
            assert exempt is expected_exempt
            if not has_item:
                assert not admitted
            if has_det and has_call:
                assert not admitted
            if kind in (ProvenanceItemKind.ENTRY, ProvenanceItemKind.RECORD):
                assert not exempt
                assert admitted is (has_item and not has_det and has_call and call_logged)
            if not call_logged:
                assert admitted is exempt
    assert checked == 3 * (2**10)


def _setup_deleted_e2e_repos(tmp_path: Path) -> tuple[Path, Path, str, Path, dict[str, Any]]:
    code, mem = tmp_path / "code", tmp_path / "memory"
    _init_git_fixture(code)
    _init_git_fixture(mem)
    (code / "docs" / "scratch").mkdir(parents=True)
    (code / "fixtures").mkdir(parents=True)
    (code / "assets").mkdir(parents=True)
    (code / "docs" / "scratch" / "run-001.final.md").write_text("# Old run\n", encoding="utf-8")
    same_text = "identical deleted content line 1\nline 2\n"
    (code / "fixtures" / "dup_a.txt").write_text(same_text, encoding="utf-8")
    (code / "fixtures" / "dup_b.txt").write_text(same_text, encoding="utf-8")
    (code / "assets" / "old.bin").write_bytes(b"\x00\x01\x02\xff\xfe\x00binary")
    _git_fixture(code, "add", "-A")
    _git_fixture(code, "commit", "-q", "-m", "base code")
    code_base = _git_fixture(code, "rev-parse", "HEAD")

    (mem / "knowledge").mkdir(parents=True)
    (mem / "knowledge" / "layout.json").write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}),
        encoding="utf-8",
    )
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"base memory\n\nCode-Commit: {code_base}")
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")
    for rel in (
        "docs/scratch/run-001.final.md",
        "fixtures/dup_a.txt",
        "fixtures/dup_b.txt",
        "assets/old.bin",
    ):
        (code / rel).unlink()
    contract_path = _write_deleted_contract(tmp_path, code, mem, code_base, mem_base)
    contract = load_contract(contract_path)
    wl_p, wl_doc = worklist_path(contract), leaf_worklist(contract)
    assert wl_p is not None and wl_doc is not None
    persist_worklist(wl_p, wl_doc)
    bundle = dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)
    assert bundle.get("state") == "complete"
    return code, mem, code_base, contract_path, bundle


def test_stage1_deleted_uncarded_zero_llm_e2e_single_group_binary_and_real_writer(
    tmp_path: Path,
) -> None:
    """Real Git + bundle + Stage 1 (0 LLM) + strict handoff + real writer + post-write bundle."""
    code, mem, code_base, contract_path, bundle = _setup_deleted_e2e_repos(tmp_path)
    contract = load_contract(contract_path)

    class _RealBundleBridge(_StubBridge):
        def build_bundle(self) -> dict[str, Any]:
            self.calls.append(("build_bundle", None))
            return dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)

    cfg = replace(
        _make_cfg(tmp_path),
        contract_path=contract_path,
        code_root=code,
        memory_root=mem,
        out_dir=tmp_path / "out",
    )
    backend = _ScriptedBackend(replies=[])
    client = BatchModelClient(backend=backend, system_prompt="sys")
    bridge = _RealBundleBridge(memory_root=mem, code_root=code, bundle=bundle)
    stage0 = replace(
        _make_stage0(bundle=bundle, file_diffs={}), base_commit=code_base, leaf_id="261210-DEL-L1"
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()

    res = run_stage1(
        Stage1Inputs(cfg, stage0, cast(InProcessARBridge, bridge), client, draft, prov)
    )
    assert len(backend.requests) == 0
    assert not any(name == "citation_fix" for name, _ in bridge.calls)
    assert not (mem / "onboarding").exists()
    assert res.short_circuited_cards == [
        "onboarding/assets/old.bin.md",
        "onboarding/docs/scratch/run-001.final.md.md",
        "onboarding/fixtures/dup_a.txt.md",
    ]
    by_subj, p_map = _hist_by_subject(draft), _prov_by_key(prov)
    assert set(by_subj) == {
        "onboarding:assets/old.bin",
        "onboarding:docs/scratch/run-001.final.md",
        "onboarding:fixtures/dup_a.txt",
    }
    for subj, row in by_subj.items():
        pi = p_map[("history", subj)]
        assert row["disposition"] == "no_impact" and pi.source_call_id == ""
        assert pi.phase == STAGE1_DELETED_UNCARDED_PHASE and pi.deterministic is not None
        assert pi.deterministic.rule == STAGE1_DELETED_UNCARDED_RULE
        assert pi.deterministic.subject == subj
        assert pi.deterministic.evidence_digest.startswith("sha256:")
    dup_al = next(
        a
        for a in prov.deterministic_alignments
        if a.get("subject") == "onboarding:fixtures/dup_a.txt"
    )
    assert dup_al["sources"] == ["fixtures/dup_a.txt", "fixtures/dup_b.txt"]

    handoff_p = tmp_path / "out" / "handoff.json"
    raw_handoff = write_strict_handoff(handoff_p, draft, prov, set())
    report = leaf_write_report(
        contract,
        WriteSubmission(
            document=raw_handoff,
            handoff_path=handoff_p.name,
            authorization_ref="261210-DEL-L1",
            commit=True,
        ),
    )
    assert not isinstance(report, str), f"leaf_write_report refused: {report}"
    doc = report.to_document()
    assert doc.get("problems") == [], f"real writer problems: {doc.get('problems')}"
    assert not [v for v in (doc.get("violations") or ()) if not v.get("reportOnly")]
    after_bundle = dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)
    open_items = [
        it
        for it in (after_bundle.get("obligations", {}).get("worklistItems") or ())
        if not it.get("satisfiedBy")
    ]
    assert open_items == []


def test_stage1_deleted_uncarded_not_reconfirmed_after_stage1_rebuild(tmp_path: Path) -> None:
    """If post-Stage-1 bundle drops or satisfies a short-circuited target, emit no row."""
    cfg = _make_cfg(tmp_path)
    init_bundle = _deleted_uncarded_bundle("src/old.py")
    plan = classify_stage1_targets(init_bundle, cfg.code_root, cfg.memory_root)
    assert "onboarding/src/old.py.md" in plan.short_circuited

    post_bundle = {"unexplainedHunks": [], "obligations": {"worklistItems": []}}
    draft, prov = HandoffDraft(), ProvenanceLedger()
    emitted = emit_deleted_uncarded_traces(
        draft,
        prov,
        plan.short_circuited,
        post_bundle,
        Stage1TargetRoots(cfg.code_root, cfg.memory_root),
    )
    assert emitted == [] and draft.history == [] and prov.items == []
    assert any(
        a.get("kind") == "stage1_deleted_uncarded_not_reconfirmed"
        for a in prov.deterministic_alignments
    )


def test_stage1_confined_lstat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Symlinks, non-regular entries, escape parents, and OSErrors fail closed."""
    root, outside = tmp_path / "lstat_root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "live.py").write_text("x = 1\n", encoding="utf-8")
    (root / "subdir").mkdir()
    os.symlink(root / "live.py", root / "live_link.py")
    os.symlink(root / "does_not_exist.py", root / "broken_link.py")
    os.symlink(outside, root / "escape_dir")
    assert inspect_confined_lstat(root, "missing.py") is PathLstatState.ABSENT
    assert inspect_confined_lstat(root, "live.py") is PathLstatState.REGULAR_FILE
    assert inspect_confined_lstat(root, "subdir") is PathLstatState.NON_REGULAR
    assert inspect_confined_lstat(root, "live_link.py") is PathLstatState.NON_REGULAR
    assert inspect_confined_lstat(root, "broken_link.py") is PathLstatState.NON_REGULAR
    assert (
        inspect_confined_lstat(root, "escape_dir/absent.py") is PathLstatState.UNCONFINED_OR_ERROR
    )
    assert inspect_confined_lstat(root, "../outside/x.py") is PathLstatState.UNCONFINED_OR_ERROR
    assert inspect_confined_lstat(root, "/abs/x.py") is PathLstatState.UNCONFINED_OR_ERROR

    def _boom(_path: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(stage1_targets.os, "lstat", _boom)
    assert inspect_confined_lstat(root, "missing.py") is PathLstatState.UNCONFINED_OR_ERROR


def test_stage1_card_sidecar_and_status_guards(tmp_path: Path) -> None:
    """Overview, existing/orphan/base cards, modified deleteOnly, missing status, non-regular."""
    code, mem = tmp_path / "c1", tmp_path / "m1"
    code.mkdir()
    mem.mkdir()
    ov_bundle = {
        "obligations": {
            "worklistItems": [
                {"kind": "onboarding_trace", "subject": "onboarding:overview", "facts": {}},
                {"kind": "onboarding_trace", "subject": "onboarding:pkg/overview", "facts": {}},
            ],
            "referenceAnchors": {"bySidecar": []},
        }
    }
    ov_plan = classify_stage1_targets(ov_bundle, code, mem)
    assert ov_plan.short_circuited == {}
    assert set(ov_plan.traces) == {"onboarding/overview.md", "onboarding/pkg/overview.md"}

    card_md = mem / "onboarding" / "src" / "has_md.py.md"
    card_md.parent.mkdir(parents=True)
    card_md.write_text("# Card\n", encoding="utf-8")
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/has_md.py"), code, mem
        ).short_circuited
        == {}
    )
    orphan_sc = mem / "onboarding" / "src" / "orphan.py.json"
    orphan_sc.write_text("{}", encoding="utf-8")
    orphan_plan = classify_stage1_targets(_deleted_uncarded_bundle("src/orphan.py"), code, mem)
    assert orphan_plan.short_circuited == {}
    assert derive_allowed_actions(orphan_plan.observations["onboarding/src/orphan.py.md"]) == (
        "unchanged",
    )

    git_mem = tmp_path / "git_mem"
    _init_git_fixture(git_mem)
    base_card = git_mem / "onboarding" / "src" / "was_carded.py.md"
    base_card.parent.mkdir(parents=True)
    base_card.write_text("# Base card\n", encoding="utf-8")
    _git_fixture(git_mem, "add", "-A")
    _git_fixture(git_mem, "commit", "-q", "-m", "base card")
    base_card.unlink()
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/was_carded.py"), code, git_mem
        ).short_circuited
        == {}
    )

    # Live modified file with deleteOnly=True + candidateSha256="absent" MUST NOT short-circuit.
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/mod.py", status="modified", candidate_sha="absent"),
            code,
            mem,
        ).short_circuited
        == {}
    )
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/nostatus.py", status=""), code, mem
        ).short_circuited
        == {}
    )

    (code / "src").mkdir()
    os.symlink(code / "missing_target", code / "src" / "broken.py")
    (code / "src" / "dir.py").mkdir()
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/broken.py"), code, mem
        ).short_circuited
        == {}
    )
    assert (
        classify_stage1_targets(_deleted_uncarded_bundle("src/dir.py"), code, mem).short_circuited
        == {}
    )
    os.symlink(mem / "no_such_card.md", mem / "onboarding" / "src" / "broken_card.py.md")
    os.symlink(mem / "no_such_sc.json", mem / "onboarding" / "src" / "broken_sc.py.json")
    for card_symlink_src in ("src/broken_card.py", "src/broken_sc.py"):
        p_sym = classify_stage1_targets(_deleted_uncarded_bundle(card_symlink_src), code, mem)
        assert p_sym.short_circuited == {}
        assert derive_allowed_actions(p_sym.observations[f"onboarding/{card_symlink_src}.md"]) == (
            "unchanged",
        )


def test_stage1_rename_group_and_fact_guards(tmp_path: Path) -> None:
    """Rename signals, mixed identicalGroupMembers, ref anchors, and worklist facts fail closed."""
    code, mem = tmp_path / "c2", tmp_path / "m2"
    (code / "src").mkdir(parents=True)
    card_md = mem / "onboarding" / "src" / "has_md.py.md"
    card_md.parent.mkdir(parents=True)
    card_md.write_text("# Card\n", encoding="utf-8")

    for rename_bundle in (
        _deleted_uncarded_bundle("src/r1.py", status="renamed"),
        _deleted_uncarded_bundle("src/r2.py", extra_rec={"renamedTo": "src/r2_new.py"}),
        _deleted_uncarded_bundle(
            "src/r4.py",
            extra_rec={"baseSha256": _VALID_DIGEST},
            extra_unexp=[
                {"path": "src/r4_new.py", "status": "added", "candidateSha256": _VALID_DIGEST}
            ],
        ),
    ):
        assert classify_stage1_targets(rename_bundle, code, mem).short_circuited == {}

    git_code = tmp_path / "git_code"
    _init_git_fixture(git_code)
    (git_code / "src").mkdir()
    (git_code / "src" / "moved.py").write_text("def moved():\n    return 42\n", encoding="utf-8")
    _git_fixture(git_code, "add", "-A")
    _git_fixture(git_code, "commit", "-q", "-m", "init")
    mv_base = _git_fixture(git_code, "rev-parse", "HEAD")
    _git_fixture(git_code, "mv", "src/moved.py", "src/moved_new.py")
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/moved.py"), git_code, mem, base_commit=mv_base
        ).short_circuited
        == {}
    )
    # Unreadable Git base ref fails closed on rename scan.
    assert (
        classify_stage1_targets(
            _deleted_uncarded_bundle("src/moved.py"),
            git_code,
            mem,
            base_commit="0" * 40,
        ).short_circuited
        == {}
    )

    (code / "src" / "live_peer.py").write_text("live\n", encoding="utf-8")
    for group_bundle in (
        _deleted_uncarded_bundle("src/del_rep.py", members=["src/del_rep.py", "src/live_peer.py"]),
        _deleted_uncarded_bundle(
            "src/g_rep.py",
            members=["src/g_rep.py", "src/g_peer.py"],
            extra_unexp=[
                {
                    "path": "src/g_rep.py",
                    "status": "deleted",
                    "coverageState": "uncovered",
                    "admits": ["onboarding_trace"],
                    "candidateSha256": "absent",
                    "identicalGroupMembers": ["src/g_rep.py", "src/other.py"],
                }
            ],
        ),
        _deleted_uncarded_bundle("src/del_rep2.py", members=["src/del_rep2.py", "src/has_md.py"]),
    ):
        assert classify_stage1_targets(group_bundle, code, mem).short_circuited == {}

    for guard_bundle in (
        _deleted_uncarded_bundle(
            "src/ref0.py",
            by_sidecar=[{"document": "onboarding/src/ref0.py.md", "judgmentCount": 0}],
        ),
        _deleted_uncarded_bundle(
            "src/unr.py",
            extra_wl=[
                {
                    "worklistItemId": "ot-unr",
                    "kind": "onboarding_trace",
                    "subject": "onboarding:src/unr.py",
                    "facts": {"markdown": "onboarding/src/unr.py.md", "sidecarUnreadable": True},
                }
            ],
        ),
        _deleted_uncarded_bundle(
            "src/cnt.py",
            extra_wl=[
                {
                    "worklistItemId": "ot-cnt",
                    "kind": "onboarding_trace",
                    "subject": "onboarding:src/cnt.py",
                    "facts": {"markdown": "onboarding/src/cnt.py.md", "countedChange": True},
                }
            ],
        ),
    ):
        assert classify_stage1_targets(guard_bundle, code, mem).short_circuited == {}


def test_stage1_real_bundle_untracked_edited_rename_and_worklist_guards(tmp_path: Path) -> None:
    """Real build_for_request bundle rejects edited untracked rename and wires real worklist facts."""
    code, mem = tmp_path / "code", tmp_path / "memory"
    _init_git_fixture(code)
    _init_git_fixture(mem)
    (code / "src").mkdir(parents=True)
    orig_lines = "".join(f"line_{i} = {i}\n" for i in range(1, 11))
    (code / "src" / "old.txt").write_text(orig_lines, encoding="utf-8")
    (code / "src" / "mod.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (code / "src" / "cnt.py").write_text("c = 1\n", encoding="utf-8")
    (code / "src" / "was_carded.py").write_text("w = 1\n", encoding="utf-8")
    (code / "src" / "pure_del.txt").write_text(
        "completely unique deleted content\n", encoding="utf-8"
    )
    _git_fixture(code, "add", "-A")
    _git_fixture(code, "commit", "-q", "-m", "base code")
    code_base = _git_fixture(code, "rev-parse", "HEAD")

    (mem / "knowledge").mkdir(parents=True)
    (mem / "knowledge" / "layout.json").write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    (mem / "onboarding" / "src").mkdir(parents=True)
    for stem in ("cnt.py", "was_carded.py"):
        (mem / "onboarding" / "src" / f"{stem}.md").write_text(
            f"# {stem}\n\nOld.\n", encoding="utf-8"
        )
        (mem / "onboarding" / "src" / f"{stem}.json").write_text(
            canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": f"src/{stem}",
                    "references": {},
                    "realizes": [],
                }
            ),
            encoding="utf-8",
        )
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"base memory\n\nCode-Commit: {code_base}")
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")

    # Plain mv + edit (UNTRACKED destination), live line-deletion edit, counted card edit, base-only card, pure deletion.
    (code / "src" / "old.txt").unlink()
    (code / "src" / "new.txt").write_text(orig_lines + "extra_line = 11\n", encoding="utf-8")
    (code / "src" / "mod.py").write_text("a = 1\n", encoding="utf-8")
    (code / "src" / "cnt.py").unlink()
    (code / "src" / "was_carded.py").unlink()
    (code / "src" / "pure_del.txt").unlink()
    (mem / "onboarding" / "src" / "cnt.py.md").write_text(
        "# cnt.py\n\nUpdated.\n", encoding="utf-8"
    )
    (mem / "onboarding" / "src" / "was_carded.py.md").unlink()
    (mem / "onboarding" / "src" / "was_carded.py.json").unlink()

    contract_path = _write_deleted_contract(tmp_path, code, mem, code_base, mem_base)
    contract = load_contract(contract_path)
    wl_p, wl_doc = worklist_path(contract), leaf_worklist(contract)
    assert wl_p is not None and wl_doc is not None
    persist_worklist(wl_p, wl_doc)
    bundle = dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)
    assert bundle.get("state") == "complete"
    assert "changes" not in bundle
    wl_items = bundle.get("obligations", {}).get("worklistItems") or []
    assert any(
        it.get("kind") == "onboarding_trace"
        and "worklistItemId" in it
        and "id" not in it
        and it.get("subject") == "onboarding:src/cnt.py"
        for it in wl_items
    )

    plan = classify_stage1_targets(bundle, code, mem)
    assert list(plan.short_circuited) == ["onboarding/src/pure_del.txt.md"]
    assert "onboarding/src/old.txt.md" not in plan.short_circuited
    assert plan.observations["onboarding/src/old.txt.md"].rename_or_mixed_group is True
    assert "onboarding/src/mod.py.md" not in plan.short_circuited
    assert "onboarding/src/cnt.py.md" not in plan.short_circuited
    assert plan.observations["onboarding/src/cnt.py.md"].counted_card_change is True
    assert "onboarding/src/was_carded.py.md" not in plan.short_circuited
    assert plan.observations["onboarding/src/was_carded.py.md"].memory_pair_other_side is True


def test_provenance_zero_call_strictness_and_mixed_runs(tmp_path: Path) -> None:
    """Zero-call handoff admits only the narrow deterministic onboarding no_impact allowlist."""
    subj = "onboarding:src/old.py"
    good_det = DeterministicOrigin(
        STAGE1_DELETED_UNCARDED_RULE, STAGE1_DELETED_UNCARDED_PHASE, subj, _VALID_DIGEST
    )

    ok_draft, ok_prov = HandoffDraft(), ProvenanceLedger()
    ok_draft.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "Deleted."})
    ok_prov.record(
        ProvenanceItem(
            "history", subj, "", STAGE1_DELETED_UNCARDED_PHASE, "", deterministic=good_det
        )
    )
    write_strict_handoff(tmp_path / "ok_zero.json", ok_draft, ok_prov, set())

    def _assert_gap(draft: HandoffDraft, prov: ProvenanceLedger, logged: set[str]) -> None:
        with pytest.raises(ValueError, match="handoff provenance incomplete"):
            write_strict_handoff(tmp_path / "bad.json", draft, prov, logged)

    cases: list[tuple[str, Any]] = [
        ("entry", lambda d, _p: d.upsert_entry({"id": "RLZ-1", "path": "src/a.py"})),
        ("record", lambda d, _p: d.upsert_record({"id": "INV-1", "kind": "invariant"})),
        (
            "non_onb_hist",
            lambda d, p: (
                d.upsert_history({"subject": "INV-1", "disposition": "no_impact", "reason": "r"}),
                p.record(
                    ProvenanceItem(
                        "history",
                        "INV-1",
                        "",
                        STAGE1_DELETED_UNCARDED_PHASE,
                        "",
                        deterministic=DeterministicOrigin(
                            STAGE1_DELETED_UNCARDED_RULE,
                            STAGE1_DELETED_UNCARDED_PHASE,
                            "INV-1",
                            _VALID_DIGEST,
                        ),
                    )
                ),
            ),
        ),
        (
            "updated_disp",
            lambda d, p: (
                d.upsert_history({"subject": subj, "disposition": "updated", "reason": "r"}),
                p.record(
                    ProvenanceItem(
                        "history",
                        subj,
                        "",
                        STAGE1_DELETED_UNCARDED_PHASE,
                        "",
                        deterministic=good_det,
                    )
                ),
            ),
        ),
        (
            "bad_rule",
            lambda d, p: (
                d.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "r"}),
                p.record(
                    ProvenanceItem(
                        "history",
                        subj,
                        "",
                        STAGE1_DELETED_UNCARDED_PHASE,
                        "",
                        deterministic=DeterministicOrigin(
                            "other.v1", STAGE1_DELETED_UNCARDED_PHASE, subj, _VALID_DIGEST
                        ),
                    )
                ),
            ),
        ),
        (
            "bad_digest",
            lambda d, p: (
                d.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "r"}),
                p.record(
                    ProvenanceItem(
                        "history",
                        subj,
                        "",
                        STAGE1_DELETED_UNCARDED_PHASE,
                        "",
                        deterministic=DeterministicOrigin(
                            STAGE1_DELETED_UNCARDED_RULE,
                            STAGE1_DELETED_UNCARDED_PHASE,
                            subj,
                            "sha256:nothex",
                        ),
                    )
                ),
            ),
        ),
        (
            "hybrid_call_and_det",
            lambda d, p: (
                d.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "r"}),
                p.record(
                    ProvenanceItem(
                        "history",
                        subj,
                        "call-0001",
                        STAGE1_DELETED_UNCARDED_PHASE,
                        "sha",
                        deterministic=good_det,
                    )
                ),
            ),
        ),
    ]
    for kind, mutate in cases:
        d, p = HandoffDraft(), ProvenanceLedger()
        mutate(d, p)
        _assert_gap(d, p, set())
        if kind == "hybrid_call_and_det":
            _assert_gap(d, p, {"call-0001"})

    mixed_d, mixed_p = HandoffDraft(), ProvenanceLedger()
    mixed_d.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "Deleted."})
    mixed_p.record(
        ProvenanceItem(
            "history", subj, "", STAGE1_DELETED_UNCARDED_PHASE, "", deterministic=good_det
        )
    )
    register_emitted(
        mixed_d,
        mixed_p,
        EmittedBatch(
            history_rows=[{"subject": "INV-1", "disposition": "no_impact", "reason": "Unchanged."}]
        ),
        CallOrigin("call-0001", "stage2_invariants", "p", "r"),
    )
    write_strict_handoff(tmp_path / "ok_mixed.json", mixed_d, mixed_p, {"call-0001"})
    _assert_gap(mixed_d, mixed_p, {"call-9999"})


def test_post_mqc_checkpoint_roundtrip_compat_and_repair_invalidation(tmp_path: Path) -> None:
    """DeterministicOrigin survives checkpoint round-trip, legacy loads, and repair invalidation."""
    cfg = _make_cfg(tmp_path)
    subj = "onboarding:src/old.py"
    det = DeterministicOrigin(
        STAGE1_DELETED_UNCARDED_RULE, STAGE1_DELETED_UNCARDED_PHASE, subj, _VALID_DIGEST
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    draft.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "Deleted."})
    prov.record(
        ProvenanceItem("history", subj, "", STAGE1_DELETED_UNCARDED_PHASE, "", deterministic=det)
    )
    ckpt = build_post_mqc_checkpoint(
        CheckpointBuildInputs(
            round_num=1,
            run_id="run-1",
            contract_path=cfg.contract_path,
            code_root=cfg.code_root,
            memory_root=cfg.memory_root,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            draft=draft,
            provenance=prov,
            logged_call_ids=[],
            code_tree_id="0" * 40,
            memory_tree_id="1" * 40,
        )
    )
    ckpt_p = write_post_mqc_checkpoint(cfg.out_dir, ckpt)
    _, _, _, r_draft, r_prov, r_logged = restore_stage_objects(load_post_mqc_checkpoint(ckpt_p))
    assert r_logged == set() and _prov_by_key(r_prov)[("history", subj)].deterministic == det
    write_strict_handoff(tmp_path / "r1_restored.json", r_draft, r_prov, r_logged)

    # Backward compatibility: legacy checkpoint omitting deterministicOrigin loads as None.
    raw_doc = json.loads((cfg.out_dir / CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    raw_doc["provenance"]["items"][0].pop("deterministicOrigin", None)
    legacy_p = cfg.out_dir / "legacy_ckpt.json"
    legacy_p.write_text(json.dumps(raw_doc), encoding="utf-8")
    _, _, _, leg_draft, leg_prov, leg_logged = restore_stage_objects(
        load_post_mqc_checkpoint(legacy_p)
    )
    assert leg_logged == set() and _prov_by_key(leg_prov)[("history", subj)].deterministic is None
    with pytest.raises(ValueError, match="handoff provenance incomplete"):
        write_strict_handoff(tmp_path / "leg_fail.json", leg_draft, leg_prov, set())

    # Tampered deterministicOrigin in checkpoint fails closed under zero-call verification.
    tamp_doc = json.loads((cfg.out_dir / CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    tamp_doc["provenance"]["items"][0]["deterministicOrigin"]["rule"] = "forged.v1"
    tamp_p = cfg.out_dir / "tampered_ckpt.json"
    tamp_p.write_text(json.dumps(tamp_doc), encoding="utf-8")
    _, _, _, tamp_draft, tamp_prov, tamp_logged = restore_stage_objects(
        load_post_mqc_checkpoint(tamp_p)
    )
    with pytest.raises(ValueError, match="handoff provenance incomplete"):
        write_strict_handoff(tmp_path / "tamp_fail.json", tamp_draft, tamp_prov, tamp_logged)

    # Repair replacement overwrites deterministic provenance with CallOrigin.
    res_rep = apply_repair_patch(
        r_draft,
        {"upsert_history": [{"subject": subj, "disposition": "updated", "reason": "Repaired."}]},
        r_prov,
        CallOrigin("call-0002", "stage3_repair", "p2", "r2"),
    )
    assert res_rep.applied
    replaced_pi = _prov_by_key(r_prov)[("history", subj)]
    assert replaced_pi.deterministic is None and replaced_pi.source_call_id == "call-0002"
    write_strict_handoff(tmp_path / "r2_replaced.json", r_draft, r_prov, {"call-0002"})

    # Repair removal purges deterministic provenance; transactional rollback restores it.
    d_rm, p_rm = copy.deepcopy(draft), copy.deepcopy(prov)
    snap_d, snap_p = copy.deepcopy(d_rm), copy.deepcopy(p_rm)
    res_rm = apply_repair_patch(
        d_rm,
        {"remove_history_subjects": [subj]},
        p_rm,
        CallOrigin("call-0003", "stage3_repair", "p3", "r3"),
        allowed_remove_history_subjects=frozenset({subj}),
    )
    assert res_rm.applied and ("history", subj) not in _prov_by_key(p_rm)
    d_rm.upsert_history({"subject": subj, "disposition": "no_impact", "reason": "Re-added."})
    with pytest.raises(ValueError, match="handoff provenance incomplete"):
        write_strict_handoff(tmp_path / "readd_fail.json", d_rm, p_rm, set())
    assert _prov_by_key(snap_p)[("history", subj)].deterministic == det
    write_strict_handoff(tmp_path / "rollback_ok.json", snap_d, snap_p, set())


def test_stage1_allowed_actions_chunks_scoped_repair_and_prompt_prefix(tmp_path: Path) -> None:
    """Enforce allowed_actions across absent/orphan/overview/chunks/scoped repair & prompts."""
    cfg = _make_cfg(tmp_path)
    (cfg.code_root / "src").mkdir(parents=True)
    (cfg.code_root / "src" / "live.py").write_text("x = 1\n", encoding="utf-8")
    ov_path = cfg.memory_root / "onboarding" / "overview.md"
    ov_path.parent.mkdir(parents=True)
    ov_path.write_text("# Overview\n\n## Role\n\nSummary. [1]\n", encoding="utf-8")
    orphan_sc = cfg.memory_root / "onboarding" / "src" / "orphan.py.json"
    orphan_sc.parent.mkdir(parents=True)
    orphan_sc.write_text("{}", encoding="utf-8")

    work_del = _CardWork(
        "onboarding/src/orphan.py.md", None, {}, [], {}, (), allowed_actions=("unchanged",)
    )
    for forbidden in ("create", "delete", "update"):
        _, _, err = _parse_and_plan(
            work_del, {"card": work_del.card_rel, "action": forbidden}, cfg.code_root
        )
        assert err is not None and f"action {forbidden!r} not in ['unchanged']" in err
    dec_ok, plan_ok, err_ok = _parse_and_plan(
        work_del, {"card": work_del.card_rel, "action": "unchanged"}, cfg.code_root
    )
    assert err_ok is None and dec_ok is not None and plan_ok is not None

    ov_obs = Stage1TargetObs(
        is_overview=True, card_state=CardPresence.REGULAR_FILE, sidecar_absent=True
    )
    ov_work = _CardWork(
        "onboarding/overview.md",
        ov_path.read_text(encoding="utf-8"),
        {},
        [{"ref": "1"}],
        {},
        ("1",),
        allowed_actions=derive_allowed_actions(ov_obs),
        target_obs=ov_obs,
    )
    assert ov_work.allowed_actions == ("unchanged", "update", "delete")
    assert _chunk_work(cfg.memory_root, ov_path, ov_work, ("1",)).allowed_actions == (
        "update",
        "delete",
    )
    assert _chunk_work(cfg.memory_root, ov_path, ov_work, ()).allowed_actions == (
        "unchanged",
        "update",
        "delete",
    )

    seen: list[dict[str, Any]] = []
    orig_exec = stage1_cards._execute_work

    def _capture_exec(ctx: Stage1Inputs, work: _CardWork, **kwargs: Any) -> Any:
        del ctx, kwargs
        seen.append({"card": work.card_rel, "allowed": work.allowed_actions})
        return None

    stage1_cards._execute_work = _capture_exec
    try:
        client = BatchModelClient(backend=_ScriptedBackend(replies=[]), system_prompt="sys")
        ctx = Stage1Inputs(
            cfg,
            _make_stage0(),
            cast(InProcessARBridge, _StubBridge(cfg.memory_root, cfg.code_root)),
            client,
            HandoffDraft(),
            ProvenanceLedger(),
        )
        run_scoped_card_directives(
            ctx,
            edit_cards=[
                "onboarding/overview.md",
                "onboarding/src/live.py.md",
                "onboarding/src/orphan.py.md",
                "onboarding/src/deleted.py.md",
            ],
            revise_notes={"onboarding/src/note_missing.py.md": [1]},
        )
    finally:
        stage1_cards._execute_work = orig_exec

    assert {p["card"]: p["allowed"] for p in seen} == {
        "onboarding/overview.md": ("unchanged", "update"),
        "onboarding/src/live.py.md": ("unchanged", "create"),
        "onboarding/src/orphan.py.md": ("unchanged",),
        "onboarding/src/deleted.py.md": ("unchanged",),
        "onboarding/src/note_missing.py.md": ("unchanged",),
    }

    p1 = build_stage1_cards_prompt(
        [{"card": "onboarding/a.md", "exists": False, "path": "/tmp/r1/a.md"}],
        strip_roots=("/tmp/r1",),
    )
    p2 = build_stage1_cards_prompt(
        [{"card": "onboarding/b.md", "exists": True, "path": "/tmp/r2/b.md"}],
        strip_roots=("/tmp/r2",),
    )
    assert "allowed_actions" in p1 and "exists=false" in p1
    assert p1.split("--- CARDS ---")[0] == p2.split("--- CARDS ---")[0]
