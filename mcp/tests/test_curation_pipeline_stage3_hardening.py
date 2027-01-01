"""Unit tests for Stage 3 sidecar indexing, prompt budgeting, redaction, and repair invariants."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import lease as cp_lease
from agents_remember.application.curation_pipeline.backends.token_gate import (
    sanitize_extra_body_for_fingerprint,
    sanitize_profile_fingerprint,
)
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import CURATOR_DISPOSITIONS
from agents_remember.application.curation_pipeline.repair import scoped_repair
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as stage3_coherence
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import mqc_findings as stage3_mf
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3 import rejudge_context as stage3_rctx
from agents_remember.application.curation_pipeline.stage3 import sidecar_index as stage3_si
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _wjson(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _ok_call(call_id: str) -> Any:
    return type(
        "_C", (), {"call_id": call_id, "ok": True, "to_document": lambda self: {"callId": call_id}}
    )()


class _WritingSidecarBridge(_StubBridge):
    """Stub bridge that updates one onboarding sidecar on commit and reports ``written``."""

    def __init__(self, *args: Any, update_sidecar: tuple[Path, dict[str, Any]], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._update_sidecar = update_sidecar
        self._did_write = False

    def write_handoff(self, handoff_path: Path, *, commit: bool) -> dict[str, Any]:
        reply = super().write_handoff(handoff_path, commit=commit)
        if commit and not self._did_write:
            self._did_write = True
            target, doc = self._update_sidecar
            _wjson(target, doc)
            return {**reply, "written": ["onboarding/src/a.py.json"]}
        return reply


class _RawSecretBackend(_ScriptedBackend):
    """Backend whose fingerprint returns a raw ``extraBody`` dict for redaction verification."""

    def __init__(self, extra_body: dict[str, Any], *, budget: int = 80) -> None:
        super().__init__(replies=[], budget=budget)
        self._extra_body = extra_body

    def profile_fingerprint(self) -> dict[str, Any]:
        return {"kind": "raw_custom", "model": "local-test", "extraBody": dict(self._extra_body)}

    def __enter__(self) -> _RawSecretBackend:
        return self


def _seed_multi_sidecar_memory(memory_root: Path) -> Path:
    inv_dir = memory_root / "knowledge" / "invariants"
    onb_dir = memory_root / "onboarding" / "src"
    for tag, iid, rid in (("a", "INV-111111", "RLZ-111111"), ("b", "INV-222222", "RLZ-222222")):
        _wjson(
            inv_dir / f"{iid}-rule-{tag}.json",
            {"id": iid, "kind": "invariant", "title": f"Inv {tag}", "statement": f"Keep {tag}."},
        )
        _wjson(
            onb_dir / f"{tag}.py.json",
            {
                "path": f"src/{tag}.py",
                "realizes": [{"id": rid, "invariant": iid, "note": f"realizes {tag}"}],
            },
        )
    _wjson(
        onb_dir / "untouched.py.json",
        {
            "path": "src/untouched.py",
            "realizes": [{"id": "RLZ-999999", "invariant": "INV-999999", "note": "other"}],
        },
    )
    return onb_dir / "a.py.json"


def _o1_stage3_replies() -> list[Any]:
    return [
        {
            "items": [
                {
                    "id": "INV-111111",
                    "disposition": "no_impact",
                    "history_row": {
                        "subject": "INV-111111",
                        "disposition": "no_impact",
                        "reason": "a holds",
                        "covers": [{"id": "RLZ-111111"}],
                    },
                }
            ]
        },
        {
            "items": [
                {
                    "id": "INV-222222",
                    "disposition": "no_impact",
                    "history_row": {
                        "subject": "INV-222222",
                        "disposition": "no_impact",
                        "reason": "b holds",
                        "covers": [{"id": "RLZ-222222"}],
                    },
                }
            ]
        },
        {
            "upsert_history": [
                {
                    "subject": "INV-111111",
                    "disposition": "no_impact",
                    "reason": "mqc a",
                    "covers": [{"id": "RLZ-111111"}],
                }
            ]
        },
        {
            "upsert_history": [
                {
                    "subject": "INV-222222",
                    "disposition": "no_impact",
                    "reason": "mqc b",
                    "covers": [{"id": "RLZ-222222"}],
                }
            ]
        },
    ]


def _make_o1_stage3_ctx(tmp_path: Path) -> stage3_rejudge.Stage3Inputs:
    cfg = _make_cfg(tmp_path)
    (cfg.code_root / "src").mkdir(parents=True, exist_ok=True)
    (cfg.code_root / "src" / "a.py").write_text("A = 2\n", encoding="utf-8")
    (cfg.code_root / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
    sc_a = _seed_multi_sidecar_memory(cfg.memory_root)
    updated_sc_a = {
        "path": "src/a.py",
        "realizes": [
            {"id": "RLZ-111111", "invariant": "INV-111111", "note": "realizes a"},
            {"id": "RLZ-NEW111", "invariant": "INV-111111", "note": "added by batch 1"},
        ],
    }
    mqc_bad = {
        "ok": False,
        "blocking": [
            {"rule": "R4", "severity": "error", "item": "INV-111111", "reason": "fix a"},
            {"rule": "R4", "severity": "error", "item": "INV-222222", "reason": "fix b"},
        ],
    }
    bridge = _WritingSidecarBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        update_sidecar=(sc_a, updated_sc_a),
        mqc_replies=[mqc_bad, {"ok": True, "blocking": []}],
        write_replies=[
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
    )
    client = BatchModelClient(
        backend=_ScriptedBackend(_o1_stage3_replies(), max_batch=1), system_prompt="sys"
    )
    client.calls.append(_ok_call("call-0001"))
    s0 = _make_stage0(file_diffs={"src/a.py": "+A = 2\n", "src/b.py": "+B = 2\n"})
    s2 = Stage2Result(
        invariant_outcomes={
            "INV-111111": {"disposition": "no_impact"},
            "INV-222222": {"disposition": "no_impact"},
        }
    )
    return stage3_rejudge.Stage3Inputs(
        cfg, s0, Stage1Result(), s2, cast(Any, bridge), client, HandoffDraft(), ProvenanceLedger()
    )


def test_sidecar_index_single_scan_across_rejudgments_and_mqc_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _make_o1_stage3_ctx(tmp_path)
    scan_calls = 0
    real_scan = stage3_si._scan_onboarding_sidecars

    def _counting_scan(
        memory_root: Path, needles: tuple[bytes, ...], skip_srcs: set[str]
    ) -> list[tuple[str, Any]]:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(memory_root, needles, skip_srcs)

    monkeypatch.setattr(stage3_si, "_scan_onboarding_sidecars", _counting_scan)
    stage3_rejudge._execute_rejudgments(
        ctx,
        [{"subject": "INV-111111"}, {"subject": "INV-222222"}],
        rn=2,
    )
    assert scan_calls == 1
    assert ctx.sidecar_index is not None and ctx.sidecar_index.complete
    stage3_mqc._run_mqc_gate(ctx, round_num=2)
    assert scan_calls == 1
    assert ctx.sidecar_index.owned_ids_for("INV-111111") == frozenset({"RLZ-111111", "RLZ-NEW111"})
    assert ctx.sidecar_index.owned_ids_for("INV-222222") == frozenset({"RLZ-222222"})


def test_sidecar_normalization_literal_paths_and_non_enoent_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert stage3_si._norm_sidecar_src("onboarding/docs/guide.md.json") == "docs/guide.md"
    assert stage3_si._norm_sidecar_src("docs/guide.md") == "docs/guide.md"
    assert (
        stage3_si._norm_sidecar_src("onboarding/config/schema-v1.json.json")
        == "config/schema-v1.json"
    )
    assert stage3_si._norm_sidecar_src("config/schema-v1.json") == "config/schema-v1.json"
    assert stage3_si._norm_sidecar_src("onboarding/src/a.py") == "onboarding/src/a.py"
    mem = tmp_path / "mem"
    _wjson(
        mem / "onboarding" / "src" / "a.py.json",
        {"path": "src/a.py", "realizes": [{"id": "RLZ-A1", "invariant": "INV-A1"}]},
    )
    idx = stage3_si.CommittedSidecarIndex.build(
        mem, inv_ids=("INV-A1",), candidate_paths=("onboarding/src/a.py",)
    )
    assert idx.owned_ids_for("INV-A1") == frozenset({"RLZ-A1"})

    def _deny_scandir(_path: Any) -> Any:
        raise PermissionError("blocked dir")

    monkeypatch.setattr(os, "scandir", _deny_scandir)
    with pytest.raises(HarnessAbort) as exc_dir:
        stage3_si._iter_confined_sidecar_files(mem / "onboarding")
    assert exc_dir.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    monkeypatch.undo()

    def _deny_read(self: Path) -> bytes:
        raise PermissionError(f"blocked file {self}")

    monkeypatch.setattr(Path, "read_bytes", _deny_read)
    with pytest.raises(HarnessAbort) as exc_file:
        stage3_si._scan_onboarding_sidecars(mem, (b"INV-A1",), set())
    assert exc_file.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT


def test_canonical_knowledge_paths_and_entry_where_selection() -> None:
    assert (
        stage3_si.record_id_from_knowledge_path("knowledge/invariants/INV-ABC123-slug-name.json")
        == "INV-ABC123"
    )
    assert (
        stage3_si.record_id_from_knowledge_path("knowledge/dependents/DPD-999AAA-doc-watch.json")
        == "DPD-999AAA"
    )
    assert stage3_si.record_id_from_knowledge_path("knowledge/invariants/INV-ABC123.md") == ""
    assert stage3_mf.typed_record_ids(
        [{"document": "knowledge/invariants/INV-ABC123-slug-name.json"}]
    ) == {"INV-ABC123"}
    invs, eids, paths = stage3_si._extract_one_finding_targets(
        {
            "path": "knowledge/invariants/INV-ABC123-slug-name.json",
            "where": "entry RLZ-XYZ999.keep",
        }
    )
    assert (invs, eids, paths) == ({"INV-ABC123"}, {"RLZ-XYZ999"}, set())
    draft = HandoffDraft(
        entries=[
            {"id": "e1", "invariant_id": "INV-ABC123", "kind": "realization"},
            {"id": "RLZ-KEEP1", "invariant_id": "INV-OTHER", "kind": "realization"},
        ],
        history=[{"subject": "INV-ABC123", "disposition": "no_impact", "reason": "ok"}],
    )
    sel_both = stage3_mqc._select_affected(
        draft, [{"target_id": "INV-ABC123", "where": "entry handoff:e1.keep"}]
    )
    assert [e["id"] for e in sel_both["entries"]] == ["e1"]
    assert [h["subject"] for h in sel_both["history"]] == ["INV-ABC123"]
    sel_where = stage3_mqc._select_affected(draft, [{"where": "entry RLZ-KEEP1.keep"}])
    assert [e["id"] for e in sel_where["entries"]] == ["RLZ-KEEP1"]


def test_dynamic_repack_every_iteration_and_attempt2_feedback_fitting(tmp_path: Path) -> None:
    overhead_state = {"pad": ""}
    seen_batches: list[list[str]] = []

    def _render_batch(batch: list[dict[str, Any]]) -> str:
        body = json.dumps({"items": batch, "prior": overhead_state["pad"]}, separators=(",", ":"))
        return f"PROMPT:{body}"

    client = BatchModelClient(
        backend=_ScriptedBackend([], budget=140, max_batch=2), system_prompt="sys"
    )
    items = [{"id": f"item-{i}", "text": "alpha beta gamma " * 4} for i in range(4)]
    spec = stage3_rctx.PackedBatchSpec(
        shell="PROMPT:{}",
        out_tokens=64,
        phase="mqc_test",
        prefix="mqc_",
        render_batch=_render_batch,
    )

    def _run_batch(batch: list[dict[str, Any]], _lbl: str) -> None:
        assert (
            stage3_rctx.count_tokens("sys") + stage3_rctx.count_tokens(_render_batch(batch)) <= 140
        )
        seen_batches.append([str(it["id"]) for it in batch])

    def _after_batch() -> None:
        overhead_state["pad"] = "refusal detail word " * 30

    stage3_rctx.run_packed_batches_impl(client, items, spec, _run_batch, after_batch=_after_batch)
    assert [i for grp in seen_batches for i in grp] == ["item-0", "item-1", "item-2", "item-3"]
    assert seen_batches[0] == ["item-0", "item-1"]
    assert seen_batches[1:] == [["item-2"], ["item-3"]]
    _assert_attempt2_repair_and_coherence_feedback_fit(tmp_path)


def _assert_attempt2_repair_and_coherence_feedback_fit(tmp_path: Path) -> None:
    client_ok = BatchModelClient(backend=_ScriptedBackend([], budget=960), system_prompt="sys")
    big_fb = [{"reason": f"refusal-{i} " + ("detail " * 120)} for i in range(4)]
    fitted = stage3_mf.render_stage3_repair_prompt_fitted(
        client_ok,
        (),
        ("mqc_repair", 2, "stage3_mqc_repair"),
        {
            "context": {"leaf_id": "L1"},
            "problems": [{"code": "R4"}],
            "previous_write_refusals": big_fb,
        },
    )
    assert stage3_rctx.count_tokens("sys") + stage3_rctx.count_tokens(fitted) <= 960
    assert "refusal-0" not in fitted and "refusal-3" in fitted
    client_tiny = BatchModelClient(backend=_ScriptedBackend([], budget=20), system_prompt="sys")
    with pytest.raises(HarnessAbort) as exc_mqc:
        stage3_mf.render_stage3_repair_prompt_fitted(
            client_tiny,
            (),
            ("mqc_repair", 2, "stage3_mqc_repair"),
            {
                "context": {"leaf_id": "L1"},
                "problems": [{"code": "R4"}],
                "previous_patch_errors": ["e"],
            },
        )
    assert exc_mqc.value.stop_reason is StopReason.SLICE_OVERFLOW
    assert exc_mqc.value.overflow_kind == "prompt_budget"
    _assert_coherence_retry_missing_feedback_budget(tmp_path)


def _assert_coherence_retry_missing_feedback_budget(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    (cfg.code_root / "src").mkdir(parents=True, exist_ok=True)
    (cfg.code_root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    cand = {"sourceFile": "src/a.py", "onboardingFile": "src/a.py.md", "classification": "updated"}
    judg = {
        "sourceFile": "src/a.py",
        "onboardingFile": "src/a.py.md",
        "classification": "updated",
        "disposition": CURATOR_DISPOSITIONS[0],
        "rationale": "aligned with source",
        "evidenceRef": "code:src/a.py",
    }
    be = _ScriptedBackend([{"judgments": [judg]}], budget=1_400)
    ctx = stage3_rejudge.Stage3Inputs(
        cfg,
        _make_stage0(),
        Stage1Result(),
        Stage2Result(),
        cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        BatchModelClient(backend=be, system_prompt="sys"),
        HandoffDraft(),
        ProvenanceLedger(),
    )
    coh = stage3_coherence._CoherenceEnv([], {}, 1)
    valid: dict[tuple[str, str, str], dict[str, Any]] = {}
    ref_errs = [{"error": f"bad ref {i} " + ("extra " * 250)} for i in range(4)]
    stage3_coherence._retry_missing(ctx, coh, (set(), valid, ref_errs), [cand], "r1")
    assert ("src/a.py", "src/a.py.md", "updated") in valid and len(be.requests) == 1
    assert (
        stage3_rctx.count_tokens("sys") + stage3_rctx.count_tokens(be.requests[0].user_prompt)
        <= 1_400
    )
    be_tiny = _ScriptedBackend([], budget=20)
    ctx_tiny = stage3_rejudge.Stage3Inputs(
        cfg,
        _make_stage0(),
        Stage1Result(),
        Stage2Result(),
        cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        BatchModelClient(backend=be_tiny, system_prompt="sys"),
        HandoffDraft(),
        ProvenanceLedger(),
    )
    with pytest.raises(HarnessAbort) as exc_coh:
        stage3_coherence._retry_missing(ctx_tiny, coh, (set(), {}, list(ref_errs)), [cand], "r2")
    assert exc_coh.value.stop_reason is StopReason.SLICE_OVERFLOW and len(be_tiny.requests) == 0


def test_batch_client_budget_redaction_and_unspoofable_extra_body() -> None:
    secret = "sk-top-secret-bearer-token-9988"
    backend = _RawSecretBackend({"api_key": secret, "nested": {"auth": secret}}, budget=50)
    client = BatchModelClient(backend=backend, system_prompt="sys")
    with pytest.raises(HarnessAbort) as exc:
        client._check_prompt_budget("stage3_test", "s1", "", "overflow payload word " * 80)
    assert exc.value.stop_reason is StopReason.SLICE_OVERFLOW
    assert secret not in str(exc.value)
    assert '"keys":["api_key","nested"]' in str(exc.value)
    spoof_secret = "leaked_spoofed_value_42"
    spoof_raw = {"keys": [spoof_secret], "sha256": "0" * 64}
    sanitized = sanitize_extra_body_for_fingerprint(spoof_raw)
    assert spoof_secret not in json.dumps(sanitized)
    assert sanitized["keys"] == ["keys", "sha256"] and sanitized["sha256"] != "0" * 64
    assert sanitize_extra_body_for_fingerprint(sanitized) == sanitized
    fp_spoof = sanitize_profile_fingerprint(
        {"kind": "custom", "extraBody": spoof_raw, "sha256": "old"}
    )
    assert spoof_secret not in json.dumps(fp_spoof)
    assert fp_spoof["extraBody"] == sanitized and fp_spoof["sha256"] != "old"


def test_scoped_repair_row_validation_sigterm_nesting_cover_union_and_import(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    hdir = mem / "knowledge" / "history"
    _wjson(hdir / "bad_rows.json", {"rows": "not-a-list"})
    with pytest.raises(HarnessAbort) as exc_list:
        scoped_repair._resolve_row_ids(mem, {"ROW-1"})
    assert exc_list.value.stop_reason is StopReason.REPAIR_TARGET_VIOLATION
    (hdir / "bad_rows.json").unlink()
    _wjson(hdir / "bad_subj.json", {"rows": [{"id": "ROW-1", "subject": 123}]})
    with pytest.raises(HarnessAbort) as exc_subj:
        scoped_repair._resolve_row_ids(mem, {"ROW-1"})
    assert exc_subj.value.stop_reason is StopReason.REPAIR_TARGET_VIOLATION
    (hdir / "bad_subj.json").unlink()
    _wjson(hdir / "a.json", {"rows": [{"id": "ROW-DUP", "subject": "INV-111111"}]})
    _wjson(hdir / "b.json", {"rows": [{"id": "ROW-DUP", "subject": "INV-222222"}]})
    with pytest.raises(HarnessAbort) as exc_dup:
        scoped_repair._resolve_row_ids(mem, {"ROW-DUP"})
    assert exc_dup.value.stop_reason is StopReason.REPAIR_TARGET_VIOLATION
    _assert_sigterm_nesting_cover_union_and_import(tmp_path)


def _assert_sigterm_nesting_cover_union_and_import(tmp_path: Path) -> None:
    st = cp_lease._SIGTERM_STATE
    with cp_lease.sigterm_guard():
        assert st.installed and st._guard_depth == 1
        with cp_lease.sigterm_guard():
            assert st.installed and st._guard_depth == 2
        assert st.installed and st._guard_depth == 1
    assert not st.installed and st._guard_depth == 0
    assert (
        stage3_coherence._judgment_index_from_problem(
            {"where": "judgments[999999999999999999999]"}, 3
        )
        is None
    )
    assert stage3_coherence._judgment_index_from_problem({"where": "judgments[1]"}, 3) == 0
    mem = tmp_path / "mem_union"
    _wjson(
        mem / "onboarding" / "src" / "u.py.json",
        {"path": "src/u.py", "realizes": [{"id": "RLZ-U1", "invariant": "INV-STORED1"}]},
    )
    s2 = Stage2Result(stored_base_by_id={"INV-STORED1": {"id": "INV-STORED1"}})
    owned, _ = stage3_rctx.merge_checkpoint_cover_maps(s2, {}, memory_root=mem)
    assert owned.get("INV-STORED1") == ["RLZ-U1"]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import agents_remember.application.curation_pipeline.stage3.sidecar_index",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
