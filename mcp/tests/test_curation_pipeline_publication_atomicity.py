"""Failure-injection tests for publication atomicity, CAS rollback, MQC ownership, and questions."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
import pytest
from agents_remember.application.curation_pipeline import apply as _apply
from agents_remember.application.curation_pipeline import lease as _lease
from agents_remember.application.curation_pipeline import publication_fs as _pfs
from agents_remember.application.curation_pipeline import publication_gates as _pg
from agents_remember.application.curation_pipeline import publisher as _pub
from agents_remember.application.curation_pipeline import worktree_tx as _wt
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.stage1.renderer import CardApplyPlan
from agents_remember.application.knowledge_writer import open_questions as _oq
from agents_remember.application.knowledge_writer.open_questions import TaskDocOpenQuestions
from agents_remember.cli.pipeline.curate_outcome import _exception_failure_outcome
from agents_remember.kernel import atomic_write as _aw
from agents_remember.memory_quality.curator_checklist import (
    ATTESTATION_FILE_NAME,
    REPORT_FILE_NAME,
    CuratorChecklist,
    report_path_for,
    write_curator_checklist,
    write_quality_pair_files,
)
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome
from agents_remember.models.lifecycles.memory_candidate import MemoryCandidatePairIdentity
from agents_remember.models.task_intent import AcceptanceObligationQuestion
from agents_remember.tasks.store import read_task_doc, write_task_doc


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _init_git(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    for rel, text in files.items():
        _write_text(repo / rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "seed")


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, obj: Any) -> Path:
    return _write_text(path, json.dumps(obj, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Fresh-interpreter circular-import proof for new publication helper modules
# ---------------------------------------------------------------------------


def test_new_publication_helper_modules_import_cleanly_in_fresh_interpreter() -> None:
    modules = (
        "agents_remember.application.curation_pipeline.publication_fs",
        "agents_remember.application.curation_pipeline.publication_gates",
        "agents_remember.application.curation_pipeline.coherence_binding",
        "agents_remember.application.curation_pipeline.publisher",
    )
    for mod in modules:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                f"import {mod}; print(len(getattr({mod}, '__all__', ())))",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"{mod}: {proc.stderr}"


# ---------------------------------------------------------------------------
# Area 1.1 & C-03: Single-buffer promote, FD ownership, exchange reversal
# ---------------------------------------------------------------------------


def test_single_buffer_promote_reads_scratch_once_and_falls_back_on_symlink(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    _init_git(mem, {"a.md": "base-a\n", "b.md": "base-b\n"})
    cfg = _wt.TransactionConfig(mem, tmp_path / "code", tmp_path / "coord")
    read_counts: dict[Path, int] = {}
    orig_read, orig_write = _pub._read_regular_file_bytes, _wt._write_candidate_bytes

    def _counting_read(path: Path) -> tuple[bytes, int] | None:
        read_counts[path] = read_counts.get(path, 0) + 1
        res = orig_read(path)
        if path.name == "a.md" and "curation-tx" in path.as_posix():
            path.write_text("tampered-after-read\n", encoding="utf-8")
        return res

    written_payloads: list[tuple[str, bytes]] = []

    def _spy_write(dst: Path, data: bytes, mode: int = 0o644) -> None:
        written_payloads.append((dst.name, data))
        orig_write(dst, data, mode)

    with (
        _wt.MemoryTransaction(cfg) as tx,
        patch.object(_pub, "_read_regular_file_bytes", _counting_read),
        patch.object(_wt, "_write_candidate_bytes", _spy_write),
    ):
        scratch_a, scratch_b = tx.active_memory_root / "a.md", tx.active_memory_root / "b.md"
        scratch_a.write_text("candidate-a\n", encoding="utf-8")
        scratch_b.write_text("candidate-b\n", encoding="utf-8")
        tx.freeze_validated_delta()
        outside = _write_text(tmp_path / "outside.txt", "secret\n")
        scratch_b.unlink()
        os.symlink(outside, scratch_b)
        _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)

    assert (mem / "a.md").read_text(encoding="utf-8") == "candidate-a\n"
    assert (mem / "b.md").read_text(encoding="utf-8") == "candidate-b\n"
    assert read_counts.get(scratch_a, 0) == 1
    assert ("a.md", b"candidate-a\n") in written_payloads
    assert ("b.md", b"candidate-b\n") in written_payloads


def test_non_regular_git_tree_mode_aborts_before_any_live_write(tmp_path: Path) -> None:
    mem = tmp_path / "mem"
    _init_git(mem, {"a.md": "base-a\n"})
    cfg = _wt.TransactionConfig(mem, tmp_path / "code", tmp_path / "coord")
    with _wt.MemoryTransaction(cfg) as tx:
        (tx.active_memory_root / "a.md").write_text("cand-a\n", encoding="utf-8")
        os.symlink("a.md", tx.active_memory_root / "link.md")
        with pytest.raises(HarnessAbort) as exc_info:
            _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)
    assert exc_info.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert (mem / "a.md").read_text(encoding="utf-8") == "base-a\n"
    assert not (mem / "link.md").exists() and not (mem / "link.md").is_symlink()


def test_fault_drifted_own_write_rolls_back_and_empty_dirs_pruned(tmp_path: Path) -> None:
    mem = tmp_path / "mem"
    _init_git(mem, {"a.md": "base-a\n", "b.md": "base-b\n"})
    cfg = _wt.TransactionConfig(mem, tmp_path / "code", tmp_path / "coord")
    orig_write = _wt._write_candidate_bytes

    def _faulty_write(dst: Path, data: bytes, mode: int = 0o644) -> None:
        if dst.name == "a.md":
            orig_write(dst, b"drifted-own-bytes\n", mode)
            return
        if dst.name == "new.md":
            dst.parent.mkdir(parents=True, exist_ok=True)
            raise OSError("simulated disk full")
        orig_write(dst, data, mode)

    with (
        _wt.MemoryTransaction(cfg) as tx,
        patch.object(_wt, "_write_candidate_bytes", _faulty_write),
    ):
        (tx.active_memory_root / "a.md").write_text("cand-a\n", encoding="utf-8")
        _write_text(tx.active_memory_root / "nested" / "sub" / "new.md", "cand-new\n")
        with pytest.raises(OSError, match="disk full"):
            _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)

    assert (mem / "a.md").read_text(encoding="utf-8") == "base-a\n"
    assert not (mem / "nested").exists()
    assert list(mem.rglob("*.tx-tmp")) == []


def test_read_failure_has_no_ebadf_and_exchange_reversal_preserves_peer2(tmp_path: Path) -> None:
    # 1. Read failure inside _read_regular_file_bytes closes fd exactly once (zero EBADF).
    target = _write_text(tmp_path / "file.txt", "original\n")
    orig_fdopen = os.fdopen

    class _BoomReader:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _BoomReader:
            return self

        def __exit__(self, *args: Any) -> None:
            self._inner.close()

        def read(self) -> bytes:
            raise OSError("simulated EIO on read")

    with patch.object(os, "fdopen", lambda fd, mode: _BoomReader(orig_fdopen(fd, mode))):
        assert _pfs._read_regular_file_bytes(target) is None

    # 2. Two-writer schedule: peer1 arrives before 1st exchange, peer2 arrives before reversal.
    dst = _write_text(tmp_path / "dst.md", "base\n")
    pre_entry = _pfs._TreeEntry(0o644, _pfs._git_blob_sha(b"base\n"))
    orig_r2 = _pfs._renameat2
    stage = [0]

    def _two_writer_r2(src: Path, dest: Path, flags: int) -> None:
        if dest == dst and flags == _pfs._RENAME_EXCHANGE and stage[0] == 0:
            stage[0] = 1
            dst.write_bytes(b"peer1\n")
            orig_r2(src, dest, flags)
            dst.write_bytes(b"peer2\n")
            return
        orig_r2(src, dest, flags)

    tok = _pfs._ACTIVE_PRE_CHECK.set(_pfs._ActivePreCheck(dst, "dst.md", pre_entry))
    try:
        with (
            patch.object(_pfs, "_renameat2", _two_writer_r2),
            pytest.raises(HarnessAbort) as exc_info,
        ):
            _pfs.write_atomic_bytes(dst, b"candidate\n")
    finally:
        _pfs._ACTIVE_PRE_CHECK.reset(tok)

    assert exc_info.value.stop_reason is StopReason.CHECKPOINT_DRIFT
    assert "preserved displaced bytes" in exc_info.value.detail
    assert dst.read_bytes() == b"peer2\n"
    preserved = [p for p in tmp_path.glob(".dst.md.*.tx-tmp") if p.read_bytes() == b"peer1\n"]
    assert len(preserved) == 1


# ---------------------------------------------------------------------------
# Area 1.2 & C-02/C-04/C-05: Quality-pair ownership, rollback isolation & openQuestions
# ---------------------------------------------------------------------------


def test_quality_pair_cas_rollback_protects_peer_on_initial_cas_and_late_failure(
    tmp_path: Path,
) -> None:
    _config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "w1")
    assert contract.memory_worktree is not None
    mem = contract.memory_worktree
    report_p = report_path_for(contract.worktree_group.resolve())
    att_p = report_p.with_name(ATTESTATION_FILE_NAME)
    _write_text(report_p, "# Peer Report v1\n")
    _write_json(att_p, {"schema": "peer-v1", "reportSha256": "peer"})
    tx_cfg = _wt.TransactionConfig(
        mem, contract.code_worktree, contract.coordination_root, contract=contract
    )
    # 1. Initial CAS refusal leaves peer quality pair untouched.
    with _wt.MemoryTransaction(tx_cfg) as tx:
        _write_text(tx.active_memory_root / "onboarding" / "note.md", "cand\n")
        _write_text(mem / "external_drift.md", "external\n")
        _write_text(report_p, "# Peer Report v2\n")
        with pytest.raises(HarnessAbort) as exc:
            _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)
    assert exc.value.stop_reason is StopReason.CHECKPOINT_DRIFT
    assert report_p.read_text(encoding="utf-8") == "# Peer Report v2\n"

    # 2. Late coherence failure restores untouched own write while preserving peer overwrite.
    (mem / "external_drift.md").unlink()
    _write_text(report_p, "# Prior Report\n")
    _write_text(att_p, '{"prior": true}\n')

    def _own_mqc() -> dict[str, Any]:
        write_quality_pair_files(report_p, "# Own MQC Report\n", '{"own": true}\n')
        return {"ok": True, "blockingCount": 0, "qualityChecklistStatus": "ready-for-closeout"}

    def _peer_overwrites_then_coh_fails(
        _req: dict[str, Any],
    ) -> tuple[CoherencePublicationOutcome, dict[str, Any]]:
        _write_text(report_p, "# Newer Peer Report\n")
        return CoherencePublicationOutcome.VALIDATION_FAILED, {"error": "coherence refused"}

    with _wt.MemoryTransaction(tx_cfg) as tx:
        _write_text(tx.active_memory_root / "onboarding" / "note.md", "cand\n")
        tx.staged_coherence_publish = {"judgments": []}
        with pytest.raises(HarnessAbort) as exc2:
            _pub.Publisher().promote_and_finalize(
                tx,
                run_live_mqc=_own_mqc,
                publish_live_coherence=_peer_overwrites_then_coh_fails,
                refresh_briefs=False,
            )
    assert exc2.value.stop_reason is StopReason.GATE_FAILED
    assert report_p.read_text(encoding="utf-8") == "# Newer Peer Report\n"
    assert att_p.read_text(encoding="utf-8") == '{"prior": true}\n'
    assert sorted(p.name for p in report_p.parent.iterdir()) == sorted(
        [REPORT_FILE_NAME, ATTESTATION_FILE_NAME]
    )
    assert (report_p.parent.parent / f".{report_p.parent.name}-{report_p.name}.lock").is_file()


def test_same_tree_peer_quality_not_claimed_and_snapshot_io_error_fails_closed(
    tmp_path: Path,
) -> None:
    _config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "same-tree-peer")
    assert contract.memory_worktree is not None
    mem = contract.memory_worktree
    report_p = report_path_for(contract.worktree_group.resolve())
    att_p = report_p.with_name(ATTESTATION_FILE_NAME)
    tx_cfg = _wt.TransactionConfig(
        mem, contract.code_worktree, contract.coordination_root, contract=contract
    )

    # 1. Peer writes same-tree quality pair before our run_live_mqc raises without writing.
    def _peer_races_then_mqc_raises() -> dict[str, Any]:
        _write_text(report_p, "# Same-Tree Peer Report\n")
        _write_json(att_p, {"schema": "ar-curator-memory-quality/v1", "peer": True})
        raise RuntimeError("mqc failed before writing")

    with _wt.MemoryTransaction(tx_cfg) as tx:
        _write_text(tx.active_memory_root / "onboarding" / "note.md", "cand\n")
        with pytest.raises(RuntimeError, match="mqc failed before writing"):
            _pub.Publisher().promote_and_finalize(
                tx, run_live_mqc=_peer_races_then_mqc_raises, refresh_briefs=False
            )
    assert report_p.read_text(encoding="utf-8") == "# Same-Tree Peer Report\n"
    assert json.loads(att_p.read_text(encoding="utf-8"))["peer"] is True

    # 2. Snapshot OSError (symlink/unreadable) fails closed instead of returning None.
    outside = _write_text(tmp_path / "target.md", "outside\n")
    report_p.unlink()
    os.symlink(outside, report_p)
    with pytest.raises(OSError):
        _pg._read_regular_snapshot(report_p)
    with pytest.raises(OSError):
        write_quality_pair_files(report_p, "# New\n", "{}\n")


def test_late_coherence_refusal_compensates_owned_open_questions_and_preserves_peer(
    tmp_path: Path,
) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "oq")
    assert contract.memory_worktree is not None
    doc = read_task_doc(task_dir / "01_leaf.json")
    obligation = AcceptanceObligationQuestion(id="AO-1", question="Keep acceptance obligation.")
    write_task_doc(
        task_dir,
        doc.model_copy(
            update={"master": None, "openQuestions": ["Existing human question", obligation]}
        ),
    )
    port = TaskDocOpenQuestions(
        config, contract.repo_name, contract.contract_path, contract.task_root, contract.leaf_id
    )
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree, contract.code_worktree, contract.coordination_root
    )

    def _peer_adds_then_fails(
        _req: dict[str, Any],
    ) -> tuple[CoherencePublicationOutcome, dict[str, Any]]:
        live = read_task_doc(task_dir / "01_leaf.json")
        assert "[INV-111111] Curator raised question." in live.openQuestions
        write_task_doc(
            task_dir,
            live.model_copy(update={"openQuestions": [*live.openQuestions, "Peer question"]}),
        )
        return CoherencePublicationOutcome.VALIDATION_FAILED, {"error": "coherence refused"}

    with _wt.MemoryTransaction(tx_cfg) as tx:
        tx.open_questions_port = port
        tx.staged_open_questions["[INV-111111]"] = "[INV-111111] Curator raised question."
        tx.staged_coherence_publish = {"judgments": []}
        _write_text(tx.active_memory_root / "onboarding" / "changed.md", "cand\n")
        with pytest.raises(HarnessAbort) as exc:
            _pub.Publisher().promote_and_finalize(
                tx, publish_live_coherence=_peer_adds_then_fails, refresh_briefs=False
            )
    assert exc.value.stop_reason is StopReason.GATE_FAILED
    assert tx.partial_external_effects is None
    assert read_task_doc(task_dir / "01_leaf.json").openQuestions == [
        "Existing human question",
        obligation,
        "Peer question",
    ]


def test_open_questions_uncertified_port_emits_partial_effect_receipt(tmp_path: Path) -> None:
    _config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "oq-uncert")
    assert contract.memory_worktree is not None
    leaf_json = task_dir / "01_leaf.json"
    write_task_doc(task_dir, read_task_doc(leaf_json).model_copy(update={"master": None}))
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        contract.coordination_root,
        contract=contract,
    )

    class _UncertifiedPort:
        written_paths = (leaf_json.as_posix(),)

        def check(self, _k: str, _q: str) -> str | None:
            return None

        def append(self, _k: str, _q: str) -> str | None:
            return None

        def append_many(self, _raised: list[tuple[str, str]]) -> str | None:
            return None

        def revert_owned(self, _changes: Any) -> str | None:
            return None

    with _wt.MemoryTransaction(tx_cfg) as tx:
        tx.open_questions_port = _UncertifiedPort()  # type: ignore[assignment]
        tx.staged_open_questions["[INV-9]"] = "[INV-9] Uncertified."
        tx.staged_coherence_publish = {"judgments": []}
        with pytest.raises(HarnessAbort) as exc:
            _pub.Publisher().promote_and_finalize(
                tx,
                publish_live_coherence=lambda _r: (
                    CoherencePublicationOutcome.VALIDATION_FAILED,
                    {"error": "coh failed"},
                ),
                refresh_briefs=False,
            )
    assert tx.partial_external_effects is not None
    assert "does not certify owned changes" in tx.partial_external_effects.compensation_error
    assert "uncompensated_open_questions=" in exc.value.detail


def test_open_questions_sigterm_shield_and_locked_preimage_digests(tmp_path: Path) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "oq-lock")
    assert contract.memory_worktree is not None
    leaf_json = task_dir / "01_leaf.json"
    write_task_doc(task_dir, read_task_doc(leaf_json).model_copy(update={"master": None}))
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        contract.coordination_root,
        contract=contract,
    )
    judged_sha = hashlib.sha256(leaf_json.read_bytes()).hexdigest()
    binding = _wt.ScratchCoherenceBinding(
        "d", "c", "m", "cd", evidence_digests=(("task:01_leaf.json", judged_sha),)
    )
    port = TaskDocOpenQuestions(
        config, contract.repo_name, contract.contract_path, contract.task_root, contract.leaf_id
    )
    write_task_doc(
        task_dir,
        read_task_doc(leaf_json).model_copy(update={"openQuestions": ["Concurrent peer Q"]}),
    )
    assert port.append_many([("[INV-7]", "[INV-7] Own Q.")]) is None
    with pytest.raises(HarnessAbort) as drift_exc:
        _pg.refresh_evidence_digests_for_written(
            contract, binding, port.written_paths, written_digests=port.last_written_digests
        )
    assert drift_exc.value.stop_reason is StopReason.CHECKPOINT_DRIFT

    orig_append_many = TaskDocOpenQuestions.append_many

    def _append_then_sigterm(
        self: TaskDocOpenQuestions, raised: list[tuple[str, str]]
    ) -> str | None:
        res = orig_append_many(self, raised)
        _lease._SIGTERM_STATE.commit_started_at = 0.0
        _lease._SIGTERM_STATE.handle(15, None)
        return res

    with (
        _lease.sigterm_guard(),
        _wt.MemoryTransaction(tx_cfg) as tx,
        patch.object(TaskDocOpenQuestions, "append_many", _append_then_sigterm),
    ):
        tx.open_questions_port = port
        tx.staged_open_questions["[INV-8]"] = "[INV-8] SIGTERM shielded."
        with pytest.raises(_lease.TerminationRequested):
            _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)
    assert "[INV-8] SIGTERM shielded." not in read_task_doc(leaf_json).openQuestions


def test_isolated_rollback_cascade_route_index_flag_and_non_abort_partial_effects(
    tmp_path: Path,
) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "c02")
    assert contract.memory_worktree is not None
    leaf_json = task_dir / "01_leaf.json"
    write_task_doc(task_dir, read_task_doc(leaf_json).model_copy(update={"master": None}))
    port = TaskDocOpenQuestions(
        config, contract.repo_name, contract.contract_path, contract.task_root, contract.leaf_id
    )
    report_p = report_path_for(contract.worktree_group.resolve())
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        contract.coordination_root,
        contract=contract,
    )
    # 1. Live rollback failure still restores quality pair, compensates openQuestions, clears tx.promoted,
    #    and preserves primary RuntimeError + partialExternalEffects on _exception_failure_outcome.
    with (
        _wt.MemoryTransaction(tx_cfg) as tx,
        patch.object(_pub, "rollback_live_promotion", side_effect=OSError("parent file exists")),
        patch.object(TaskDocOpenQuestions, "revert_owned", return_value="lock busy"),
    ):
        tx.open_questions_port = port
        tx.staged_open_questions["[INV-5]"] = "[INV-5] Non-abort receipt."
        tx.staged_coherence_publish = {"judgments": []}
        _write_text(tx.active_memory_root / "onboarding" / "changed.md", "cand\n")

        def _mqc_write() -> dict[str, Any]:
            write_quality_pair_files(report_p, "# Own\n", '{"own": true}\n')
            return {"ok": True, "blockingCount": 0, "qualityChecklistStatus": "ready-for-closeout"}

        with pytest.raises(RuntimeError, match="coherence crashed") as rt_exc:
            _pub.Publisher().promote_and_finalize(
                tx,
                run_live_mqc=_mqc_write,
                publish_live_coherence=lambda _r: (_ for _ in ()).throw(
                    RuntimeError("coherence crashed")
                ),
                refresh_briefs=False,
            )
    assert tx.promoted is False and tx.last_publication is None
    assert not report_p.exists() and not report_p.with_name(ATTESTATION_FILE_NAME).exists()
    assert tx.partial_external_effects is not None
    assert any("parent file exists" in e for e in tx.rollback_errors)
    rec_p = _write_json(tmp_path / "rec.json", {"innerSeats": []})
    outcome = _exception_failure_outcome(
        rt_exc.value, rec_p, contract.code_worktree, contract.memory_worktree
    )
    assert outcome["partialExternalEffects"]["questionsPublished"] == ["[INV-5]"]
    assert "uncompensated_open_questions=" in outcome["detail"]
    assert outcome["rollbackErrors"]

    # 2. Partial route-index build failure sets state.route_indexes_refreshed=True before raising.
    state = _pub._PromotionState(
        delta=_wt.TreeDelta("a" * 40, "b" * 40, written=("onboarding/x.md",))
    )
    with (
        _wt.MemoryTransaction(tx_cfg) as tx2,
        patch.object(_pg, "build_live_route_indexes", side_effect=OSError("partial index crash")),
        pytest.raises(OSError, match="partial index crash"),
    ):
        _pg.refresh_live_route_indexes(tx2, state)
    assert state.route_indexes_refreshed is True


# ---------------------------------------------------------------------------
# Area 1.3 & C-09 / P2-1: Atomic card-pair delete, SIGTERM BaseException & canonical path
# ---------------------------------------------------------------------------


def test_delete_card_pair_rolls_back_on_partial_unlink_sigterm_and_normalizes_plan(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    md_rel, sc_rel = "onboarding/src/gone.py.md", "onboarding/src/gone.py.json"
    md_p = _write_text(mem / md_rel, "# gone.py\n")
    sc_p = _write_json(mem / sc_rel, {"schema": "ar-onboarding-file/v1", "path": "src/gone.py"})
    orig_md, orig_sc = md_p.read_bytes(), sc_p.read_bytes()
    recorded: list[tuple[str, ...]] = []
    fake_tx = SimpleNamespace(
        record_authorized_effects=lambda *, paths=(): recorded.append(tuple(paths))
    )
    orig_unlink = Path.unlink

    def _fail_sidecar(err_cls: type[BaseException]) -> Any:
        def _inner(self: Path, *a: Any, **kw: Any) -> None:
            if self.name.endswith(".json"):
                raise err_cls("interrupted on sidecar")
            orig_unlink(self, *a, **kw)

        return _inner

    for err_cls in (PermissionError, _lease.TerminationRequested):
        with patch.object(Path, "unlink", _fail_sidecar(err_cls)), pytest.raises(err_cls):
            _apply.delete_card_pair(mem, md_rel, tx=fake_tx)  # type: ignore[arg-type]
        assert md_p.read_bytes() == orig_md and sc_p.read_bytes() == orig_sc and recorded == []

    # P2-1: unnormalized CardApplyPlan still reports changed_md=True, changed_sidecar=True.
    plan = CardApplyPlan("src/gone.py.md", "src/gone.py.json", "delete", None, changed=True)
    res = _apply.apply_card_plan(mem, tmp_path / "code", plan, author="curator")
    assert res.ok and res.changed_md and res.changed_sidecar

    # Symlink sidecar is refused before unlinking card markdown.
    md_p2 = _write_text(mem / md_rel, "# gone2\n")
    outside = _write_text(tmp_path / "outside.json", "{}\n")
    os.symlink(outside, mem / sc_rel)
    with pytest.raises(ValueError, match="symlink"):
        _apply.delete_card_pair(mem, md_rel)
    assert md_p2.read_text(encoding="utf-8") == "# gone2\n"


def test_quality_pair_post_replace_fsync_error_rolls_back_and_checklist_refuses_symlink(
    tmp_path: Path,
) -> None:
    config, _tref, contract, _task_dir = fx.build_leaf_world(tmp_path / "qp-fsync")
    assert contract.memory_worktree is not None
    report_p = report_path_for(contract.worktree_group.resolve())
    att_p = report_p.with_name(ATTESTATION_FILE_NAME)
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        config.coordination_root,
        contract=contract,
    )

    for fail_on_call, label in ((1, "report"), (2, "attestation")):
        _write_text(report_p, f"# Prior {label}\n")
        _write_json(att_p, {"schema": "ar-curator-memory-quality/v1", "prior": label})
        prior_rep, prior_att = report_p.read_bytes(), att_p.read_bytes()
        calls = [0]

        def _fsync_fails(_dir: Path, _target: int = fail_on_call, _c: list[int] = calls) -> None:
            _c[0] += 1
            if _c[0] == _target:
                raise OSError(errno.EIO, "simulated post-replace fsync failure")

        with _wt.MemoryTransaction(tx_cfg) as tx:
            _write_text(tx.active_memory_root / "onboarding" / "note.md", f"cand-{label}\n")
            with (
                patch.object(_aw, "_fsync_directory", _fsync_fails),
                pytest.raises(OSError, match="fsync failure"),
            ):
                _pub.Publisher().promote_and_finalize(
                    tx,
                    run_live_mqc=lambda: (
                        write_quality_pair_files(report_p, "# New\n", '{"new": true}\n'),
                        {"ok": True},
                    )[1],
                    refresh_briefs=False,
                )
        assert report_p.read_bytes() == prior_rep and att_p.read_bytes() == prior_att

    # write_curator_checklist refuses leaf symlink without dereferencing to target.
    outside = _write_text(tmp_path / "outside-report.md", "untouched\n")
    report_p.unlink()
    os.symlink(outside, report_p)
    pair_id = MemoryCandidatePairIdentity(
        repoId=contract.repo_name,
        contractPath=contract.contract_path.as_posix(),
        contractDigest="d" * 64,
        codeRoot=contract.code_worktree.as_posix(),
        memoryRoot=contract.memory_worktree.as_posix(),
        codeSourceBranch="main",
        codeWorkBranch="work",
        codeBaseCommit="a" * 40,
        memorySourceBranch="main",
        memoryWorkBranch="work",
        memoryBaseCommit="b" * 40,
        onboardingRoot=(contract.memory_worktree / "onboarding").as_posix(),
        ledgerPath=(contract.worktree_group / "ledger.json").as_posix(),
    )
    checklist = CuratorChecklist(
        report_path=report_p,
        repo_id=contract.repo_name,
        code_root=contract.code_worktree,
        onboarding_root=contract.memory_worktree / "onboarding",
        pair_identity=pair_id,
        code_candidate_tree="a" * 40,
        memory_candidate_tree="b" * 40,
        quality={},
        repair_findings=[],
        commit_owned_findings=[],
        missing_onboarding={},
        stale_route_indexes=[],
        source_candidates=(),
        drift_rows=[],
        report_only_findings=[],
    )
    with pytest.raises(OSError):
        write_curator_checklist(checklist)
    assert outside.read_text(encoding="utf-8") == "untouched\n"


def test_open_questions_post_commit_digest_failure_compensates_and_missing_preimage_fails(
    tmp_path: Path,
) -> None:
    config, _tref, contract, task_dir = fx.build_leaf_world(tmp_path / "oq-f202")
    assert contract.memory_worktree is not None
    leaf_json = task_dir / "01_leaf.json"
    write_task_doc(task_dir, read_task_doc(leaf_json).model_copy(update={"master": None}))
    port = TaskDocOpenQuestions(
        config, contract.repo_name, contract.contract_path, contract.task_root, contract.leaf_id
    )
    tx_cfg = _wt.TransactionConfig(
        contract.memory_worktree,
        contract.code_worktree,
        contract.coordination_root,
        contract=contract,
    )
    with (
        _wt.MemoryTransaction(tx_cfg) as tx,
        patch.object(_oq, "_capture_post_write_digests", side_effect=OSError(errno.EIO, "eio")),
    ):
        tx.open_questions_port = port
        tx.staged_open_questions["[INV-202]"] = "[INV-202] Must compensate after digest EIO."
        _write_text(tx.active_memory_root / "onboarding" / "note.md", "cand\n")
        with pytest.raises(HarnessAbort) as exc:
            _pub.Publisher().promote_and_finalize(tx, refresh_briefs=False)
    assert exc.value.stop_reason is StopReason.GATE_FAILED
    assert (
        "[INV-202] Must compensate after digest EIO." not in read_task_doc(leaf_json).openQuestions
    )

    # Missing preimage (None) for a judged cited path fails closed instead of refreshing.
    judged_sha = hashlib.sha256(leaf_json.read_bytes()).hexdigest()
    binding = _wt.ScratchCoherenceBinding(
        "d", "c", "m", "cd", evidence_digests=(("task:01_leaf.json", judged_sha),)
    )
    with pytest.raises(HarnessAbort) as pre_exc:
        _pg.refresh_evidence_digests_for_written(
            contract,
            binding,
            (leaf_json.as_posix(),),
            written_digests={leaf_json.resolve().as_posix(): (None, "a" * 64)},
        )
    assert pre_exc.value.stop_reason is StopReason.CHECKPOINT_DRIFT


def test_unreadable_eio_in_rollback_and_exchange_reports_unresolved_paths(tmp_path: Path) -> None:
    code, mem = tmp_path / "code", tmp_path / "mem"
    _init_git(code, {"src/app.py": "x = 1\n"})
    _init_git(mem, {"onboarding/src/app.py.md": "# v1\n"})
    tx_cfg = _wt.TransactionConfig(mem, code, tmp_path / "coord")

    # 1. EIO reading applied target during rollback reports exact unresolved path (not []).
    with _wt.MemoryTransaction(tx_cfg) as tx:
        _write_text(tx.active_memory_root / "onboarding/src/app.py.md", "# v2\n")
        delta = tx.freeze_validated_delta()
        state = _pub._PromotionState(delta=delta)
        _pub.apply_delta_checked(tx, state)
        orig_open = os.open

        def _eio_on_app(path: Any, flags: int, *a: Any, **kw: Any) -> int:
            if str(path).endswith("onboarding/src/app.py.md"):
                raise OSError(errno.EIO, "simulated rollback EIO")
            return orig_open(path, flags, *a, **kw)

        with patch("os.open", _eio_on_app):
            errs = _pub.rollback_live_promotion(tx, state)
        assert any("restore(onboarding/src/app.py.md)" in e for e in errs), errs

    # 2. EIO reading displaced temp after RENAME_EXCHANGE preserves both files & reports path.
    live_f = _write_text(tmp_path / "exch" / "target.md", "orig\n")
    pre_entry = _pfs._TreeEntry(0o644, _pfs._git_blob_sha(b"orig\n"))
    token = _pfs._ACTIVE_PRE_CHECK.set(_pfs._ActivePreCheck(live_f, "exch/target.md", pre_entry))
    orig_match = _pfs._matches_tree_entry

    def _eio_on_tmp(path: Path, entry: _pfs._TreeEntry, *, raise_io_error: bool = False) -> bool:
        if path.name.endswith(".tx-tmp"):
            raise OSError(errno.EIO, "simulated temp EIO")
        return orig_match(path, entry, raise_io_error=raise_io_error)

    try:
        with (
            patch.object(_pfs, "_matches_tree_entry", _eio_on_tmp),
            pytest.raises(HarnessAbort) as ex_err,
        ):
            _pfs.write_atomic_bytes(live_f, b"cand\n", 0o644)
    finally:
        _pfs._ACTIVE_PRE_CHECK.reset(token)
    assert ex_err.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert "exch/target.md" in ex_err.value.detail and live_f.read_bytes() == b"cand\n"
    preserved = [p for p in live_f.parent.iterdir() if p.name.endswith(".tx-tmp")]
    assert len(preserved) == 1 and preserved[0].read_bytes() == b"orig\n"
