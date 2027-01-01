"""Failure-injection tests for checkpoints, semantic prepare bindings, repair identity, and outcomes."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
import pytest
from agents_remember.application.curation_pipeline import apply as _apply
from agents_remember.application.curation_pipeline import coherence_binding as _cb
from agents_remember.application.curation_pipeline import lease as _lease
from agents_remember.application.curation_pipeline import orchestrator as _orch
from agents_remember.application.curation_pipeline import post_mqc_checkpoint as _ckpt
from agents_remember.application.curation_pipeline import publisher as _pub
from agents_remember.application.curation_pipeline import worktree_tx as _wt
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.repair import scoped_repair as _sr
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Result
from agents_remember.cli.pipeline import curate_execution as _ce
from agents_remember.cli.pipeline import formal_routing as _fr
from agents_remember.cli.pipeline.curate_outcome import (
    _build_completed_outcome,
    _outcome_surviving_work,
)
from agents_remember.cli.pipeline.seat_store import PipelineExecutionError
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.store import read_task_doc, write_task_doc
from agents_remember.worktrees.integration.closeout import curator_coherence_paths as _ccp
from agents_remember.worktrees.integration.lifecycle import lifecycle_operation_location as _loc
from agents_remember.worktrees.worktree_contract import WorktreeContract


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, obj: Any) -> Path:
    return _write_text(path, json.dumps(obj, indent=2, sort_keys=True) + "\n")


def _seed_coherence_topology(coord: Path, contract: WorktreeContract) -> None:
    base = {
        "slug": "task",
        "kind": "master",
        "status": "inProgress",
        "repo": contract.repo_name,
        "createdAt": "2026-12-12T00:00:00Z",
    }
    node = {"repository": contract.repo_name, "path": "261210_demo/task.json"}
    sub = {
        "number": contract.leaf_id,
        "name": "Demo Leaf",
        "file": "01_leaf.md",
        "status": "inProgress",
    }
    sprint = {
        **base,
        "id": "SPR-1",
        "title": "Sprint",
        "orchestrates": ["261210_demo"],
        "integrationBranch": "sprint/demo",
        "executionGraph": {"nodes": [node], "edges": []},
    }
    master = {
        **base,
        "id": "261210-DM",
        "title": "Demo Master",
        "executionNature": "organizational",
        "subTasks": [sub],
    }
    _write_text(contract.task_root / "task.md", "# Task\n")
    write_task_doc(
        coord / "tasks" / contract.repo_name / "sprint", TaskDocument.model_validate(sprint)
    )
    write_task_doc(contract.task_root, TaskDocument.model_validate(master))
    _loc.publish_new_lifecycle_operation_location(
        contract, contract_text=contract.contract_path.read_text(encoding="utf-8")
    )


# ---------------------------------------------------------------------------
# Area 2.1 & C-07: SIGTERM nesting, checkpoint byte verification & Round-1 order
# ---------------------------------------------------------------------------


def test_sigterm_nesting_shield_and_primary_error_preservation() -> None:
    with (
        _lease.sigterm_guard(),
        pytest.raises(ValueError, match="primary failure"),
        _lease.defer_sigterm_during_commit(),
    ):
        with _lease.defer_sigterm_during_commit():
            _lease._SIGTERM_STATE.handle(15, None)
        raise ValueError("primary failure")

    shield_completed = False
    with (
        _lease.sigterm_guard(),
        pytest.raises(_lease.TerminationRequested),
        _lease.defer_sigterm_during_commit(),
    ):
        _lease._SIGTERM_STATE.commit_started_at = 0.0
        with _lease.shield_sigterm():
            _lease._SIGTERM_STATE.handle(15, None)
            shield_completed = True
    assert shield_completed


def test_write_post_mqc_checkpoint_verifies_primary_bytes_and_rolls_back_both(
    tmp_path: Path,
) -> None:
    _config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "ckpt-c07")
    out_dir = tmp_path / "out"
    prior_ckpt, _ct, _mt = fx.sample_checkpoint(contract, out_dir)
    prior_refs_path = out_dir / _ckpt.CHECKPOINT_REFS_FILENAME
    prior_refs_bytes, prior_ckpt_bytes = prior_refs_path.read_bytes(), prior_ckpt.read_bytes()
    updated = replace(_ckpt.load_post_mqc_checkpoint(prior_ckpt), round_num=2)
    orig_atomic = _ckpt.atomic_write_bytes

    # 1. Corrupt primary bytes fail SHA-256 verification and restore BOTH prior_ckpt and prior_refs.
    corrupted = [False]

    def _corrupt_primary(path: Path, data: bytes, *, mode: int = 0o644) -> None:
        if path.name == _ckpt.CHECKPOINT_FILENAME and not corrupted[0]:
            corrupted[0] = True
            orig_atomic(path, b'{"corrupted": true}\n', mode=mode)
            return
        orig_atomic(path, data, mode=mode)

    with (
        patch.object(_ckpt, "atomic_write_bytes", _corrupt_primary),
        pytest.raises(HarnessAbort) as exc_info,
    ):
        _ckpt.write_post_mqc_checkpoint(out_dir, updated)
    assert exc_info.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert prior_refs_path.read_bytes() == prior_refs_bytes
    assert prior_ckpt.read_bytes() == prior_ckpt_bytes

    # 2. Fresh directory with corrupt primary leaves zero torn checkpoint files behind.
    corrupted[0] = False
    fresh_dir = tmp_path / "fresh-out"
    with (
        patch.object(_ckpt, "atomic_write_bytes", _corrupt_primary),
        pytest.raises(HarnessAbort),
    ):
        _ckpt.write_post_mqc_checkpoint(fresh_dir, updated)
    assert not (fresh_dir / _ckpt.CHECKPOINT_FILENAME).exists()
    assert not (fresh_dir / _ckpt.CHECKPOINT_REFS_FILENAME).exists()


def test_round1_checkpoint_failure_rolls_back_promotion_and_sigterm_persists_checkpoint(
    tmp_path: Path,
) -> None:
    config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "r1-order")
    assert contract.memory_worktree is not None
    mem = contract.memory_worktree
    pre_tree = _wt.capture_memory_tree(mem)
    out_fail = tmp_path / "out-fail"
    cfg = replace(
        fx.make_leaf_cfg(contract, config.config_path, config.coordination_root, out_fail),
        receipt_request_id="req-123",
        receipt_agent_id="agent-123",
    )

    def _fake_stages(
        env: _orch._StageExecEnv,
    ) -> tuple[Stage0State, Stage1Result, Stage2Result, Stage3Result]:
        _write_text(env.cfg.memory_root / "onboarding" / "src" / "app.py.md", "# Updated app\n")
        s0 = Stage0State(
            contract.leaf_id,
            "261210_demo/01_leaf.json",
            contract.code_base_commit or "",
            {},
            {},
            {},
            [],
            {},
        )
        return (
            s0,
            Stage1Result(edited_cards=["onboarding/src/app.py.md"]),
            Stage2Result(),
            Stage3Result(),
        )

    # 1. Corrupt checkpoint write rolls back live memory and leaves no checkpoint files.
    orig_atomic = _ckpt.atomic_write_bytes
    with (
        patch.object(_orch, "_run_stages_body", _fake_stages),
        patch.object(
            _ckpt,
            "atomic_write_bytes",
            lambda p, b, mode=0o644: orig_atomic(
                p, b"corrupt" if p.name == _ckpt.CHECKPOINT_FILENAME else b, mode=mode
            ),
        ),
        patch.object(InProcessARBridge, "require_leaf_writer_admission", return_value=None),
        patch.object(InProcessARBridge, "memory_quality_check", return_value={"ok": True}),
    ):
        res_bad = _orch.run_curation_pipeline(cfg, backend=fx.ScriptedBackend([]), fail_fast=False)
    assert not res_bad.ok and _wt.capture_memory_tree(mem) == pre_tree
    assert not (out_fail / _ckpt.CHECKPOINT_FILENAME).exists()
    assert not (out_fail / _ckpt.CHECKPOINT_REFS_FILENAME).exists()

    # 2. SIGTERM arriving during Round-1 promote persists and verifies checkpoint cleanly.
    out_term = tmp_path / "out-term"
    orig_write = _wt._write_candidate_bytes
    with (
        _lease.sigterm_guard(),
        patch.object(_orch, "_run_stages_body", _fake_stages),
        patch.object(
            _wt,
            "_write_candidate_bytes",
            lambda d, b, m=0o644: (_lease._SIGTERM_STATE.handle(15, None), orig_write(d, b, m))[1],
        ),
        patch.object(InProcessARBridge, "require_leaf_writer_admission", return_value=None),
        patch.object(InProcessARBridge, "memory_quality_check", return_value={"ok": True}),
        pytest.raises(_lease.TerminationRequested) as term_exc,
    ):
        _orch.run_curation_pipeline(replace(cfg, out_dir=out_term), backend=fx.ScriptedBackend([]))
    ckpt_p = out_term / _ckpt.CHECKPOINT_FILENAME
    loaded = _ckpt.load_post_mqc_checkpoint(ckpt_p)
    assert (loaded.round_num, loaded.receipt_request_id, loaded.receipt_agent_id) == (
        1,
        "req-123",
        "agent-123",
    )
    assert term_exc.value.run_result.checkpoint_path == ckpt_p.as_posix()


# ---------------------------------------------------------------------------
# Area 2.2 & C-06/C-08: Semantic prepare binding, fail-closed predecessor & repair identity
# ---------------------------------------------------------------------------


def test_semantic_coherence_prepare_detects_intent_topology_and_predecessor_drift(
    tmp_path: Path,
) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "coh-sem")
    assert contract.memory_worktree is not None
    _seed_coherence_topology(config.coordination_root, contract)
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        config.coordination_root,
        contract=contract,
    )
    with _wt.MemoryTransaction(tx_cfg) as tx:
        sc = tx.bind_scratch_contract(contract)
        _prep, cands, binding = _cb.prepare_scratch_coherence(contract, sc, tx.active_memory_root)
    assert binding.task_intent_digest and binding.task_topology_fingerprint
    assert binding.predecessor_authority_digest == ""

    # Mutating live task objective drifts taskIntent.digest.
    orig_doc = read_task_doc(task_dir / "01_leaf.json")
    write_task_doc(task_dir, orig_doc.model_copy(update={"objective": "Drifted objective"}))
    assert any(
        "task intent" in d for d in _cb.validate_scratch_coherence_binding(contract, binding)
    )
    write_task_doc(task_dir, orig_doc)

    # Mutating predecessor authority drifts predecessorAuthorityDigest.
    auth_p = _ccp.curator_coherence_paths(contract).canonical
    _write_text(auth_p, '{"concurrent": true}\n')
    assert any(
        "predecessor" in d for d in _cb.validate_scratch_coherence_binding(contract, binding)
    )
    auth_p.unlink()

    # taskTopologyFingerprint mismatch caught in verify_live_coherence_prepare.
    bad_topo = _write_json(
        tmp_path / "bad-topo.json",
        {
            "candidates": cands,
            "expected": {
                "codeCandidateTree": binding.code_tree,
                "memoryCandidateTree": binding.scratch_memory_tree,
                "taskTopologyFingerprint": "f" * 64,
                "taskIntent": {"schema": "task-intent/v1", "digest": binding.task_intent_digest},
                "predecessorAuthorityDigest": "",
            },
        },
    )
    err = _cb.verify_live_coherence_prepare({"candidatesPath": bad_topo.as_posix()}, binding)
    assert err is not None and "taskTopologyFingerprint" in err


def test_coherence_fail_closed_on_missing_predecessor_and_pre_promote_none_bindings(
    tmp_path: Path,
) -> None:
    config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "coh-c06")
    assert contract.memory_worktree is not None
    binding = _wt.ScratchCoherenceBinding(
        prepared_binding_digest="d",
        code_tree="c" * 40,
        scratch_memory_tree="m" * 40,
        candidates_digest=_cb.canonical_candidates_digest([]),
        task_intent_digest="i" * 64,
        task_topology_fingerprint="t" * 64,
        predecessor_authority_digest="",
    )
    # 1. Missing or None predecessorAuthorityDigest MUST NOT coerce to "" and match Round 1.
    for bad_exp in (
        {
            "codeCandidateTree": "c" * 40,
            "memoryCandidateTree": "m" * 40,
            "taskTopologyFingerprint": "t" * 64,
            "taskIntent": {"schema": "task-intent/v1", "digest": "i" * 64},
        },
        {
            "codeCandidateTree": "c" * 40,
            "memoryCandidateTree": "m" * 40,
            "taskTopologyFingerprint": "t" * 64,
            "taskIntent": {"schema": "task-intent/v1", "digest": "i" * 64},
            "predecessorAuthorityDigest": None,
        },
    ):
        cand_f = _write_json(
            tmp_path / f"pred-{len(bad_exp)}.json", {"candidates": [], "expected": bad_exp}
        )
        err = _cb.verify_live_coherence_prepare({"candidatesPath": cand_f.as_posix()}, binding)
        assert err is not None and "predecessorAuthorityDigest" in err

    # 2. Pre-promote refuses None semantic bindings BEFORE apply_delta_checked writes live memory.
    mem = contract.memory_worktree
    pre_tree = _wt.capture_memory_tree(mem)
    tx_cfg = _wt.TransactionConfig(
        mem, contract.code_worktree, config.coordination_root, contract=contract
    )
    with _wt.MemoryTransaction(tx_cfg) as tx:
        _write_text(tx.active_memory_root / "onboarding" / "new.md", "cand\n")
        tx.staged_coherence_publish = {"judgments": []}
        tx.staged_coherence_binding = replace(binding, task_intent_digest=None)
        coh_calls: list[Any] = []
        with pytest.raises(HarnessAbort) as exc:
            _pub.Publisher().promote_and_finalize(
                tx,
                publish_live_coherence=lambda p: (
                    coh_calls.append(p),
                    (CoherencePublicationOutcome.PUBLISHED, {"ok": True}),
                )[1],
                refresh_briefs=False,
            )
    assert exc.value.stop_reason is StopReason.CHECKPOINT_DRIFT and not coh_calls
    assert _wt.capture_memory_tree(mem) == pre_tree


def test_checkpoint_identity_strict_rounds_and_managed_round2_receipt_binding(
    tmp_path: Path,
) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "ckpt-c08")
    out_r1 = tmp_path / "round-1"
    ckpt_p, code_tree, mem_tree = fx.sample_checkpoint(contract, out_r1)
    bound_ckpt = replace(
        _ckpt.load_post_mqc_checkpoint(ckpt_p),
        receipt_request_id="req-A",
        receipt_agent_id="agent-A",
    )
    _ckpt.write_post_mqc_checkpoint(out_r1, bound_ckpt)
    good_exp = _ckpt.CheckpointIdentityExpectation(
        contract.leaf_id, contract.contract_path, 1, bound_ckpt.task_doc_rel, "req-A", "agent-A"
    )
    _ckpt.verify_checkpoint_identity(bound_ckpt, good_exp)
    for bad in (
        replace(good_exp, leaf_id="FOREIGN"),
        replace(good_exp, contract_path=tmp_path / "other.md"),
        replace(good_exp, expected_prior_round=2),
        replace(good_exp, receipt_request_id="req-B"),
    ):
        with pytest.raises(HarnessAbort) as exc:
            _ckpt.verify_checkpoint_identity(bound_ckpt, bad)
        assert exc.value.stop_reason is StopReason.CHECKPOINT_DRIFT

    # Verdict without leafId/contractPath fails closed; round mismatch fails closed; single-read bytes.
    vj, vs = fx.write_repair_verdict_fixture(tmp_path, ckpt_p, code_tree, mem_tree, task_dir)
    raw_v = json.loads(vj.read_text(encoding="utf-8"))
    for drop_k in ("leafId", "contractPath"):
        broken = {k: v for k, v in raw_v.items() if k != drop_k}
        with pytest.raises(HarnessAbort) as exc:
            _sr.parse_repair_verdict_bytes(json.dumps(broken).encode("utf-8"))
        assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT

    # Managed round-2 receipt MUST refuse omitted --repair-verdict (cannot dispatch Round 1).
    rec_r2 = {"repairRound": 2, "repairVerdictPath": vj.as_posix(), "repairVerdictSha256": vs}
    with pytest.raises(PipelineExecutionError, match="--repair-verdict"):
        _ce._validate_repair_mode_binding(rec_r2, None)
    with pytest.raises(PipelineExecutionError, match="repairRound >= 2"):
        _ce._validate_repair_mode_binding(
            {"repairRound": 1, "repairVerdictPath": vj.as_posix()}, vj
        )
    _ce._validate_repair_mode_binding(rec_r2, vj)

    # Mismatched expected_repair_round fails closed before restoring stage objects.
    cfg = replace(
        fx.make_leaf_cfg(contract, config.config_path, config.coordination_root, tmp_path / "r3"),
        receipt_request_id="req-A",
        receipt_agent_id="agent-A",
        expected_repair_round=3,
    )
    res = _sr.run_scoped_review_repair(cfg, repair_verdict_path=vj, backend=fx.ScriptedBackend([]))
    assert not res.ok and res.stop_reason == StopReason.CHECKPOINT_DRIFT.value


# ---------------------------------------------------------------------------
# Area 3 & C-09: Terminal outcome int-safety, scratch wording & late SIGTERM retention
# ---------------------------------------------------------------------------


def test_terminal_outcome_surviving_work_int_safe_and_scratch_wording(tmp_path: Path) -> None:
    receipt_p = _write_json(
        tmp_path / "receipt.json",
        {"requestId": str(uuid.uuid4()), "agentId": "cur-1", "innerSeats": []},
    )
    res_flush = _orch.CurationRunResult(
        ok=False,
        state="error",
        stop_reason="evidence_flush_failed",
        run_id="curate-late-1",
        computation_ok=True,
        evidence_flushed=False,
        inner_seats_archived=True,
        phases={
            "stage1_cards": {"editedCards": 2, "createdCards": 1},
            "publication": {
                "promotedDelta": {
                    "written": ["onboarding/src/a.py.md"],
                    "removed": ["onboarding/src/old.py.md"],
                },
                "promotedModified": ["onboarding/src/a.py.md"],
                "promotedCreated": [],
            },
            "publication_partial_effects": {
                "questionsPublished": ["INV-1"],
                "externalWritten": [],
                "compensationError": "busy",
            },
        },
    )
    outcome, ok = _build_completed_outcome(receipt_p, res_flush, "a" * 40, "b" * 40)
    assert (
        not ok
        and outcome["survivingWork"]
        == "edited=['onboarding/src/a.py.md'], deleted=['onboarding/src/old.py.md']"
    )
    assert outcome["partialExternalEffects"]["questionsPublished"] == ["INV-1"]

    # Scratch-only card failure never uses "surviving" wording and reports no survivingWork.
    detail = _apply.format_card_failures_detail(
        "stage1_cards",
        SimpleNamespace(
            card_failures={"onboarding/b.md": "err"},
            edited_cards=["onboarding/a.md"],
            created_cards=[],
            deleted_cards=[],
        ),
    )
    assert "surviving" not in detail and "scratch_edits edited=['onboarding/a.md']" in detail
    assert (
        _outcome_surviving_work(
            {"publication": {"promotedModified": 3, "promotedDelta": {"written": 5}}},
            overall_ok=False,
        )
        == ""
    )


def test_late_sigterm_in_finalize_and_tree_capture_preserves_publication_evidence(
    tmp_path: Path,
) -> None:
    config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "late-sigterm")
    assert contract.memory_worktree is not None
    out_dir = tmp_path / "out"
    cfg = fx.make_leaf_cfg(contract, config.config_path, config.coordination_root, out_dir)
    pub_summary = {
        "promotedDelta": {"written": ["onboarding/src/app.py.md"], "removed": []},
        "promotedModified": ["onboarding/src/app.py.md"],
        "promotedCreated": [],
    }

    # 1. TerminationRequested inside _finalize_run (evidence write) preserves publication & checkpoint.
    def _body_ok(env: _orch._StageExecEnv, _out: _orch.OutputPaths) -> None:
        env.result.ok, env.result.state, env.result.stop_reason = True, "completed", "completed"
        env.result.checkpoint_path = (out_dir / "post_mqc_checkpoint.json").as_posix()
        env.phases["publication"] = dict(pub_summary)

    orig_write_text = Path.write_text

    def _sigterm_on_llm_calls(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.name == "llm_calls.jsonl":
            raise _lease.TerminationRequested("late flush sigterm")
        return orig_write_text(self, data, *args, **kwargs)

    with (
        patch.object(Path, "write_text", _sigterm_on_llm_calls),
        pytest.raises(_lease.TerminationRequested) as f_exc,
    ):
        _orch._run_managed_curation(
            cfg, run_prefix="curate", backend=fx.ScriptedBackend([]), fail_fast=False, body=_body_ok
        )
    rr = f_exc.value.run_result
    assert isinstance(rr, _orch.CurationRunResult)
    assert not rr.ok and rr.stop_reason == "terminated" and not rr.evidence_flushed
    assert rr.checkpoint_path.endswith("post_mqc_checkpoint.json")
    assert rr.phases["publication"] == pub_summary

    # 2. TerminationRequested during _capture_tree retains prior result & marks terminated.
    prior_res = _orch.CurationRunResult(
        ok=True,
        state="completed",
        stop_reason="completed",
        run_id="r1",
        checkpoint_path=(out_dir / "post_mqc_checkpoint.json").as_posix(),
        phases={"publication": dict(pub_summary)},
        computation_ok=True,
    )
    loaded = _ce._LoadedExecutionInputs(
        config, contract, contract.memory_worktree, tmp_path / "rep.md", out_dir
    )
    rec = {"requestId": "req-1", "pipelineLaunchSpec": {"leafId": contract.leaf_id}}
    rec_p = _write_json(tmp_path / "rec.json", {"innerSeats": []})
    fin, ct, mt = _ce._handle_bound_termination(
        _lease.TerminationRequested("tree capture sigterm"), prior_res, rec_p, rec, loaded
    )
    assert not fin.ok and fin.stop_reason == "terminated"
    assert fin.checkpoint_path.endswith("post_mqc_checkpoint.json")
    assert fin.phases["publication"] == pub_summary and ct != "unreadable" and mt != "unreadable"
    outcome, overall_ok = _build_completed_outcome(rec_p, fin, ct, mt)
    assert (
        not overall_ok and outcome["status"] == "failed" and outcome["stopReason"] == "terminated"
    )
    assert "onboarding/src/app.py.md" in outcome["survivingWork"]


def test_preflight_verifies_verdict_sha_once_and_binds_cfg(tmp_path: Path) -> None:
    config, tref, contract, task_dir = fx.build_leaf_world(tmp_path / "f204")
    assert contract.memory_worktree is not None
    ckpt_p, code_tree, mem_tree = fx.sample_checkpoint(contract, tmp_path / "round-1")
    vj, vs = fx.write_repair_verdict_fixture(tmp_path, ckpt_p, code_tree, mem_tree, task_dir)
    rp, _rep, brec, stub = fx.make_repair_receipt_fixture(
        tmp_path, (config, tref, contract), (vj, vs), mem_tree
    )
    loaded = _ce._LoadedExecutionInputs(
        config, contract, contract.memory_worktree, tmp_path / "rep.md", tmp_path / "round-2"
    )
    orig_bytes = vj.read_bytes()
    vj.write_bytes(orig_bytes + b"\n")
    with (
        patch.object(_ce, "_verify_execution_authority"),
        patch.object(
            _ce, "check_formal_preflight_for_receipt", side_effect=AssertionError("must not run")
        ),
        pytest.raises(PipelineExecutionError, match="SHA-256 mismatch"),
    ):
        _ce._run_bound_pipeline(rp, brec, loaded, repair_verdict_path=vj)
    vj.write_bytes(orig_bytes)

    read_hits: list[Path] = []
    orig_read_bytes = Path.read_bytes

    def _count_reads(self: Path) -> bytes:
        if self.resolve() == vj.resolve():
            read_hits.append(self)
        return orig_read_bytes(self)

    mock_res = _orch.CurationRunResult(True, "completed", "completed", "r2")
    with (
        patch.object(_ce, "_verify_execution_authority"),
        patch.object(_ce, "load_agentic_settings", return_value=stub),
        patch.object(_ce, "build_backend", return_value=fx.ScriptedBackend([])),
        patch.object(_ce, "run_scoped_review_repair", return_value=mock_res) as rep_mock,
        patch.object(Path, "read_bytes", _count_reads),
    ):
        _ce._run_bound_pipeline(rp, brec, loaded, repair_verdict_path=vj)
    bound_spec = rep_mock.call_args.args[0].verified_repair_verdict
    assert len(read_hits) == 1 and isinstance(bound_spec, _sr.RepairVerdictSpec)
    assert _fr.directives_from_verdict_spec(bound_spec)


def test_round_finished_sink_sigterm_preserves_completed_dimensions_and_evidence(
    tmp_path: Path,
) -> None:
    config, tref, contract, task_dir = fx.build_leaf_world(tmp_path / "f205")
    assert contract.memory_worktree is not None
    ckpt_p, code_tree, mem_tree = fx.sample_checkpoint(contract, tmp_path / "round-1")
    vj, vs = fx.write_repair_verdict_fixture(tmp_path, ckpt_p, code_tree, mem_tree, task_dir)
    rp, _rep, brec, _stub = fx.make_repair_receipt_fixture(
        tmp_path, (config, tref, contract), (vj, vs), mem_tree
    )
    out_dir = tmp_path / "sink-out"
    loaded = _ce._LoadedExecutionInputs(
        config, contract, contract.memory_worktree, tmp_path / "rep.md", out_dir
    )
    pub_summary = {
        "promotedDelta": {"written": ["onboarding/src/app.py.md"], "removed": []},
        "promotedModified": ["onboarding/src/app.py.md"],
        "promotedCreated": [],
    }

    class _SinkRaisesOnFinish:
        def emit(self, event: Mapping[str, Any]) -> None:
            if event.get("kind") == "round_finished":
                raise _lease.TerminationRequested("round_finished sink sigterm")

    cfg = replace(
        fx.make_leaf_cfg(contract, config.config_path, config.coordination_root, out_dir),
        event_sink=_SinkRaisesOnFinish(),
    )

    def _body_ok(env: _orch._StageExecEnv, _out: _orch.OutputPaths) -> None:
        env.result.ok, env.result.state, env.result.stop_reason = True, "completed", "completed"
        env.result.checkpoint_path = (out_dir / "post_mqc_checkpoint.json").as_posix()
        env.phases["publication"] = dict(pub_summary)

    with pytest.raises(_lease.TerminationRequested) as sink_exc:
        _orch._run_managed_curation(
            cfg, run_prefix="curate", backend=fx.ScriptedBackend([]), fail_fast=False, body=_body_ok
        )
    rr = sink_exc.value.run_result
    assert isinstance(rr, _orch.CurationRunResult)
    assert (
        rr.ok,
        rr.stop_reason,
        rr.computation_ok,
        rr.evidence_flushed,
        rr.inner_seats_archived,
    ) == (False, "terminated", True, True, True)
    assert (
        rr.checkpoint_path.endswith("post_mqc_checkpoint.json")
        and rr.phases["publication"] == pub_summary
    )
    fin, ct, mt = _ce._handle_bound_termination(sink_exc.value, None, rp, brec, loaded)
    outcome, overall_ok = _build_completed_outcome(rp, fin, ct, mt)
    assert (
        not overall_ok and outcome["status"] == "failed" and outcome["stopReason"] == "terminated"
    )
    assert outcome["computationOk"] is True and outcome["evidenceFlushed"] is True
    assert "onboarding/src/app.py.md" in outcome["survivingWork"]
