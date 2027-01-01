"""Unit tests for Stage 3 handoff commit, route-index refresh, rejudgment, and repair accounting."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient, CallRecord
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.prompts import StagePromptContext
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2.closure import (
    sync_attached_invariant_covers,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    InvariantPrepContext,
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
    prepare_invariant_payload,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs, run_stage3
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.models.knowledge_files.history import MOVED_REANCHOR_REQUIREMENT
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _ok_call(call_id: str) -> Any:
    return type(
        "_C", (), {"call_id": call_id, "ok": True, "to_document": lambda self: {"callId": call_id}}
    )()


def test_stage3_dry_run_commit_mqc_repair_and_coherence_publish(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text(
        json.dumps(
            {
                "candidates": [
                    {
                        "sourceFile": "src/a.py",
                        "onboardingFile": "onboarding/src/a.py.md",
                        "classification": "updated",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (cfg.code_root / "src").mkdir(parents=True)
    (cfg.code_root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    backend = _ScriptedBackend(
        replies=[
            # MQC repair patch adds missing history row for DEC-1 cleanly via typed patch
            {
                "upsert_history": [
                    {
                        "subject": "DEC-1",
                        "disposition": "no_impact",
                        "reason": "Decision stands unchanged.",
                    }
                ]
            },
            # Coherence batch judgment
            {
                "judgments": [
                    {
                        "sourceFile": "src/a.py",
                        "onboardingFile": "onboarding/src/a.py.md",
                        "classification": "updated",
                        "disposition": "reconciled",
                        "rationale": "Matches code",
                        "evidenceRef": "code:src/a.py",
                    }
                ]
            },
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "planned"},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[
            {
                "ok": False,
                "blockingCount": 1,
                "repairFindings": [
                    {
                        "check": "knowledge",
                        "code": "knowledge-item-open",
                        "subject": "DEC-1",
                        "reason": "DEC-1 missing history row",
                    }
                ],
            },
            {
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGateSummary": {"state": "pass", "openItemCount": 0, "violationCount": 0},
            },
        ],
        coherence_replies=[
            {
                "ok": True,
                "state": "prepared",
                "preparedBindingDigest": "digest-1",
                "candidatesPath": str(candidates_file),
            },
            {"ok": True, "state": "published"},
            {"ok": True, "state": "valid", "closeoutReady": True},
        ],
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(history_rows=[{"subject": "INV-1", "disposition": "moved", "reason": "ok"}]),
        CallOrigin("call-0001", "stage2a_invariants", "sha"),
    )
    client.calls.append(_ok_call("call-0001"))
    res = run_stage3(
        Stage3Inputs(
            cfg,
            _make_stage0(),
            Stage1Result(),
            Stage2Result(invariant_outcomes={"INV-1": {"disposition": "moved"}}),
            cast(InProcessARBridge, bridge),
            client,
            draft,
            prov,
        )
    )
    assert any(h["subject"] == "DEC-1" for h in draft.history)
    assert res.coherence_judgments == 1
    assert res.coherence_validate["closeoutReady"] is True


def test_stage3_refreshes_route_index_before_mqc_and_raises_on_failure(tmp_path: Path) -> None:
    """route_index_refresh runs after commit and MQC incremental write, and fails loudly."""
    cfg = _make_cfg(tmp_path)
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text('{"candidates": []}', encoding="utf-8")
    stage0 = _make_stage0()
    prov = ProvenanceLedger()
    draft = HandoffDraft(
        history=[{"subject": "INV-AAAAAA", "disposition": "no_impact", "reason": "Unchanged."}]
    )
    prov.record(ProvenanceItem("history", "INV-AAAAAA", "call-0001", "stage2a", "sha"))

    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "planned"},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[
            {
                "ok": False,
                "blockingCount": 1,
                "repairFindings": [
                    {
                        "code": "touched_record",
                        "subject": "DEC-FC437Q",
                        "message": "Record DEC-FC437Q was touched without a history row.",
                    }
                ],
            },
            {
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGateSummary": {
                    "state": "pass",
                    "openItemCount": 0,
                    "violationCount": 0,
                },
            },
        ],
        coherence_replies=[
            {
                "ok": True,
                "state": "prepared",
                "preparedBindingDigest": "d1",
                "candidatesPath": str(candidates_file),
            },
            {"ok": True, "state": "published"},
            {"ok": True, "state": "valid", "closeoutReady": True},
        ],
    )
    backend = _ScriptedBackend(
        replies=[
            {
                "upsert_history": [
                    {
                        "subject": "DEC-FC437Q",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "Decision revision advanced after reconsideration refresh.",
                    }
                ]
            }
        ]
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    client.calls.append(
        CallRecord(
            call_id="call-0001",
            phase="stage2a",
            slice_label="s",
            prompt_sha256="sha",
            parsed_json={},
            reasoning_text="",
            prompt_tokens=1,
            completion_tokens=1,
            cached_tokens=0,
            elapsed_seconds=0.0,
        )
    )
    stage3_publish.run_stage3(
        Stage3Inputs(
            cfg=cfg,
            stage0=stage0,
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(InProcessARBridge, bridge),
            client=client,
            draft=draft,
            provenance=prov,
        )
    )
    names = [name for name, _ in bridge.calls]
    assert names.count("route_index_refresh") == 2
    first_refresh = names.index("route_index_refresh")
    first_mqc = names.index("memory_quality_check")
    second_refresh = names.index("route_index_refresh", first_refresh + 1)
    second_mqc = names.index("memory_quality_check", first_mqc + 1)
    assert first_refresh < first_mqc < second_refresh < second_mqc

    # Refused route_index_refresh must abort loudly instead of being swallowed.
    bad_bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        route_index_replies=[{"ok": False, "status": "refused", "detail": "broken index"}],
    )
    with pytest.raises(HarnessAbort) as exc:
        stage3_publish.run_stage3(
            Stage3Inputs(
                cfg=cfg,
                stage0=stage0,
                stage1=Stage1Result(),
                stage2=Stage2Result(),
                bridge=cast(InProcessARBridge, bad_bridge),
                client=client,
                draft=draft,
                provenance=prov,
            )
        )
    assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert "route_index_refresh" in exc.value.detail


def test_stage3_executes_requested_rejudgments_and_rejects_non_deferred_skip(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    cands_file = tmp_path / "c.json"
    cands_file.write_text(json.dumps({"candidates": []}), encoding="utf-8")
    backend = _ScriptedBackend(
        replies=[
            # Writer repair requests fresh rejudgment for INV-1 instead of silent flip.
            {
                "request_fresh_rejudgment_subjects": [
                    {"subject": "INV-1", "trigger": "writer_rule_3"}
                ]
            },
            # Fresh Stage-2A rejudgment returns grounded `changed`.
            {
                "items": [
                    {
                        "id": "INV-1",
                        "disposition": "changed",
                        "diff_quote": "return x >= 1",
                        "record_quote": 'Requires "positive"\ninput value',
                        "reasoning": "Threshold tightened",
                        "records": [
                            {
                                "key": "inv-1",
                                "kind": "invariant",
                                "id": "INV-1",
                                "fields": {"statement": "Requires positive x >= 1."},
                            }
                        ],
                        "history_row": {
                            "subject": "INV-1",
                            "disposition": "changed",
                            "effect": "strengthen",
                            "reason": "Threshold tightened",
                        },
                    }
                ]
            },
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "planned"},
            {"ok": False, "violations": [{"where": "history[1]", "message": "INV-1 needs change"}]},
            {"ok": True, "state": "written"},
        ],
        coherence_replies=[
            {
                "ok": True,
                "state": "prepared",
                "preparedBindingDigest": "b1",
                "candidatesPath": str(cands_file),
            },
            {"ok": True, "state": "published"},
            {"ok": True, "state": "valid", "closeoutReady": True},
        ],
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            history_rows=[
                {
                    "subject": "INV-1",
                    "disposition": "moved",
                    "covers": [{"id": "RLZ-1"}],
                    "reason": "init",
                }
            ]
        ),
        CallOrigin("call-0000", "stage2a_invariants", "sha"),
    )
    client.calls.append(_ok_call("call-0000"))
    run_stage3(
        Stage3Inputs(
            cfg,
            _make_stage0(file_diffs={"pkg/gate.py": "+    return x >= 1\n"}),
            Stage1Result(),
            Stage2Result(
                invariant_outcomes={"INV-1": {"disposition": "moved"}},
                stored_base_by_id={
                    "INV-1": {"id": "INV-1", "statement": 'Requires "positive"\ninput value'}
                },
                owned_entry_ids_by_inv={"INV-1": ["RLZ-1"]},
            ),
            cast(InProcessARBridge, bridge),
            client,
            draft,
            prov,
        )
    )
    assert draft.history[0]["disposition"] == "changed"
    assert draft.history[0].get("covers") == [{"id": "RLZ-1"}]
    assert (
        len(prov.disposition_flips) == 1
        and prov.disposition_flips[0]["afterDisposition"] == "changed"
    )

    # Non-deferred dependent cannot use skip_deferred_unedited.
    bad_backend = _ScriptedBackend(
        replies=[
            {"items": [{"id": "DPD-1", "action": "skip_deferred_unedited"}]},
            {"items": [{"id": "DPD-1", "action": "skip_deferred_unedited"}]},
        ]
    )
    bundle = {
        "obligations": {
            "worklistItems": [],
            "touchedStaleDependents": [
                {"recordId": "DPD-1", "document": "docs/a.md", "deferred": False}
            ],
        }
    }
    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json")
    with pytest.raises(HarnessAbort) as dep_exc:
        run_stage2b(
            Stage2Inputs(
                cfg,
                _make_stage0(bundle=bundle),
                bundle,
                BatchModelClient(backend=bad_backend, system_prompt="sys"),
                HandoffDraft(),
                ProvenanceLedger(),
            ),
            Stage2Result(),
            pctx,
            exec_stage2_batch,
        )
    assert dep_exc.value.stop_reason is StopReason.LLM_SCHEMA_INVALID


def test_rejudge_extended_registers_entries_and_propagates_mqc(tmp_path: Path) -> None:
    """_rejudge_one_invariant validates+registers entries & propagates them into MQC inc."""
    diff_text = "diff --git a/src/census.py b/src/census.py\n+register_owner('prewarm_cache')\n"
    base_rec = {
        "id": "INV-KE2ZHT",
        "title": "Process-mutable owners are registered in the census",
        "statement": "Every process-mutable owner is registered in the reset census.",
    }
    bad_reply = {
        "items": [
            {
                "id": "INV-KE2ZHT",
                "disposition": "extended",
                "diff_quote": "register_owner('prewarm_cache')",
                "record_quote": "Every process-mutable owner is registered in the reset census.",
                "entries": [
                    {
                        "id": "ENT-KE2ZHT-L15-1",
                        "invariant_id": "INV-KE2ZHT",
                        "target": [{"path": "src/census.py", "locator": {"path": "src/census.py"}}],
                    }
                ],
                "history_row": {
                    "subject": "INV-KE2ZHT",
                    "disposition": "extended",
                    "covers": [{"handoff": "ENT-KE2ZHT-L15-1"}],
                    "reason": "New census owner registered.",
                },
            }
        ]
    }
    good_reply = {
        "items": [
            {
                "id": "INV-KE2ZHT",
                "disposition": "extended",
                "diff_quote": "register_owner('prewarm_cache')",
                "record_quote": "Every process-mutable owner is registered in the reset census.",
                "entries": [
                    {
                        "id": "ENT-KE2ZHT-L15-1",
                        "invariant_id": "INV-KE2ZHT",
                        "keep": ["statement"],
                        "target": [
                            {
                                "path": "src/census.py",
                                "locator": {"kind": "line_range", "start": 10, "end": 12},
                                "rationale": "Registers prewarm_cache in the owner census.",
                            }
                        ],
                        "proofs": [],
                    }
                ],
                "history_row": {
                    "subject": "INV-KE2ZHT",
                    "disposition": "extended",
                    "covers": [{"handoff": "ENT-KE2ZHT-L15-1"}],
                    "reason": "New census owner registered.",
                },
            }
        ]
    }

    class _ScriptedClient:
        def __init__(self, replies: list[dict[str, Any]]) -> None:
            self._replies = list(replies)
            self._idx = 0
            self.telemetry = SimpleNamespace(item_reasks=0)
            self.calls: list[CallRecord] = [
                CallRecord(
                    call_id="call-0001",
                    phase="stage2a_invariants",
                    slice_label="init",
                    prompt_sha256="sha0",
                    parsed_json={},
                )
            ]

        def call_json(
            self,
            *,
            phase: str,
            slice_label: str,
            user_prompt: str,
            use_shared_prefix: bool = False,
        ) -> CallRecord:
            del user_prompt, use_shared_prefix
            self._idx += 1
            rec = CallRecord(
                call_id=f"call-{self._idx + 1:04d}",
                phase=phase,
                slice_label=slice_label,
                prompt_sha256=f"sha-{self._idx + 1}",
                parsed_json=self._replies.pop(0),
            )
            self.calls.append(rec)
            return rec

    cfg = _make_cfg(tmp_path)
    fake_client = _ScriptedClient([bad_reply, good_reply])
    written_docs: list[dict[str, Any]] = []

    class _CommitBridge:
        def write_handoff(self, path: Path, *, commit: bool = True) -> dict[str, Any]:
            del commit
            written_docs.append(json.loads(path.read_text(encoding="utf-8")))
            return {"ok": True, "state": "written"}

        def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
            del dry_run
            return {"ok": True}

    draft = HandoffDraft(
        history=[
            {
                "subject": "INV-KE2ZHT",
                "disposition": "moved",
                "covers": [{"id": "RLZ-1563PY"}],
                "reason": "initial",
            }
        ]
    )
    prov = ProvenanceLedger(
        items=[ProvenanceItem("history", "INV-KE2ZHT", "call-0001", "stage2a_invariants", "sha0")],
        baseline_dispositions={"INV-KE2ZHT": "moved"},
    )
    stage0 = _make_stage0(file_diffs={"src/census.py": diff_text})
    stage2 = Stage2Result(
        stored_base_by_id={"INV-KE2ZHT": base_rec},
        invariant_outcomes={"INV-KE2ZHT": {"disposition": "moved", "reason": "initial"}},
    )
    ctx = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=stage0,
        stage1=Stage1Result(),
        stage2=stage2,
        bridge=cast(Any, _CommitBridge()),
        client=cast(Any, fake_client),
        draft=draft,
        provenance=prov,
        result=stage3_publish.Stage3Result(),
    )
    patch = {
        "request_fresh_rejudgment_subjects": [
            {"subject": "INV-KE2ZHT", "trigger": "rejudge moved row"}
        ]
    }
    req = stage3_mqc._MqcPatchCommit(
        patch, CallOrigin("call-0001", "stage3_mqc_repair", "sha1"), [], 1
    )
    probs = stage3_mqc._stage_and_commit_mqc_patch(ctx, req)
    assert probs == []
    assert len(fake_client.calls) == 3  # init + bad attempt 1 + repaired attempt 2
    assert len(written_docs) == 1
    inc_doc = written_docs[0]
    assert len(inc_doc["entries"]) == 1
    ns_entry = inc_doc["entries"][0]
    assert ns_entry["id"] == "s3-0001"
    assert ns_entry["keep"] == ["statement"]
    _, shape_problems = ar_handoff.read_handoff_shapes({"entries": [ns_entry]})
    assert shape_problems == []
    inc_row = next(h for h in inc_doc["history"] if h["subject"] == "INV-KE2ZHT")
    assert inc_row["disposition"] == "extended"
    assert {"handoff": "s3-0001"} in inc_row["covers"]
    assert any(e["id"] == "s3-0001" for e in draft.entries)


def test_strip_dangling_handoff_covers_on_moved() -> None:
    """moved rows drop hallucinated {'handoff': ...} covers in Stage 2 and pre-write sync."""
    prov = ProvenanceLedger()
    ans = {
        "disposition": "moved",
        "history_row": {
            "subject": "INV-1K90VW",
            "disposition": "moved",
            "covers": [
                {"id": "RLZ-1G7NAF"},
                {"handoff": "E-1k90vw-stages-line-anchor"},
            ],
            "reason": "anchor shifted",
        },
    }
    pctx = InvariantPrepContext("moved", {}, "", True, prov)
    disp, _, _, row, _ = prepare_invariant_payload("INV-1K90VW", ans, pctx)
    assert disp == "moved"
    assert row["covers"] == [{"id": "RLZ-1G7NAF"}]

    # Typed validator also flags dangling handoff covers on moved rows.
    probs = stage2_dtos.validate_covers_ownership(
        ans["history_row"]["covers"],
        subject="INV-1K90VW",
        owned_entry_ids=frozenset({"RLZ-1G7NAF"}),
        disposition="moved",
    )
    assert any(p.code == "dangling_handoff_cover" for p in probs)

    # Pre-write sync strips dangling handoff covers cleanly.
    draft = HandoffDraft(
        history=[
            {
                "subject": "INV-QP9MEZ",
                "disposition": "moved",
                "covers": [{"id": "RLZ-1"}, {"handoff": "ENT-GHOST"}],
                "reason": "shifted",
            },
            {
                "subject": "INV-EXT-MISSING",
                "disposition": "extended",
                "covers": [{"handoff": "ENT-MISSING"}],
                "reason": "missing entry",
            },
        ]
    )
    prov2 = ProvenanceLedger()
    sync_attached_invariant_covers(draft, prov2)
    assert draft.history[0]["covers"] == [{"id": "RLZ-1"}]
    assert "covers" not in draft.history[1]


def test_deterministic_alignment_does_not_burn_writer_repair_rounds(tmp_path: Path) -> None:
    """bounded 1x/attempt det alignment runs before incrementing writer_repair_rounds."""
    cfg = _make_cfg(tmp_path)

    class _SeqBridge:
        def __init__(self, replies: list[dict[str, Any]]) -> None:
            self._replies = list(replies)
            self.calls = 0

        def write_handoff(self, path: Path, *, commit: bool = True) -> dict[str, Any]:
            del path, commit
            self.calls += 1
            return self._replies.pop(0)

    class _RepairClient:
        def __init__(self, replies: list[dict[str, Any]]) -> None:
            self._replies = list(replies)
            self.telemetry = SimpleNamespace(item_reasks=0)
            self.calls: list[CallRecord] = [
                CallRecord("call-0001", "stage2a_invariants", "init", "sha0", {})
            ]

        def call_json(
            self,
            *,
            phase: str,
            slice_label: str,
            user_prompt: str,
            use_shared_prefix: bool = False,
        ) -> CallRecord:
            del user_prompt, use_shared_prefix
            rec = CallRecord(
                f"call-{len(self.calls) + 1:04d}",
                phase,
                slice_label,
                f"sha-{len(self.calls) + 1}",
                self._replies.pop(0),
            )
            self.calls.append(rec)
            return rec

    draft_a = HandoffDraft(
        history=[
            {
                "subject": "INV-17MDGK",
                "disposition": "moved",
                "covers": [{"id": "RLZ-1"}],
                "reason": "shifted",
            }
        ]
    )
    prov_a = ProvenanceLedger(
        items=[ProvenanceItem("history", "INV-17MDGK", "call-0001", "stage2a_invariants", "sha0")],
        baseline_dispositions={"INV-17MDGK": "moved"},
    )
    client_a = _RepairClient([])
    bridge_a = _SeqBridge(
        [
            {
                "ok": False,
                "problems": [
                    {
                        "where": "history[1]",
                        "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}",
                    }
                ],
            },
            {"ok": True, "state": "written"},
        ]
    )
    ctx_a = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(invariant_outcomes={"INV-17MDGK": {"disposition": "moved"}}),
        bridge=cast(Any, bridge_a),
        client=cast(Any, client_a),
        draft=draft_a,
        provenance=prov_a,
        result=stage3_publish.Stage3Result(),
    )
    stage3_publish._commit_with_bounded_repair(ctx_a)
    assert ctx_a.result.writer_repair_rounds == 0
    assert len(client_a.calls) == 1
    assert bridge_a.calls == 2
    assert draft_a.history[0]["disposition"] == "no_impact"

    draft_b = HandoffDraft(
        history=[
            {
                "subject": "INV-17MDGK",
                "disposition": "moved",
                "covers": [{"id": "RLZ-1"}],
                "reason": "shifted",
            },
            {
                "subject": "INV-222222",
                "disposition": "moved",
                "covers": [{"id": "RLZ-2"}],
                "reason": "shifted",
            },
            {
                "subject": "DPD-AAAAAA",
                "disposition": "changed",
                "effect": "clarify",
                "reason": "old",
            },
        ]
    )
    prov_b = ProvenanceLedger(
        items=[
            ProvenanceItem("history", "INV-17MDGK", "call-0001", "stage2a_invariants", "sha0"),
            ProvenanceItem("history", "INV-222222", "call-0001", "stage2a_invariants", "sha0"),
            ProvenanceItem("history", "DPD-AAAAAA", "call-0001", "stage2b_dependents", "sha0"),
        ],
        baseline_dispositions={
            "INV-17MDGK": "moved",
            "INV-222222": "moved",
            "DPD-AAAAAA": "changed",
        },
    )
    client_b = _RepairClient(
        [
            {
                "upsert_history": [
                    {
                        "subject": "DPD-AAAAAA",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "fixed",
                    }
                ]
            }
        ]
    )
    bridge_b = _SeqBridge(
        [
            {
                "ok": False,
                "problems": [
                    {
                        "where": "history[1]",
                        "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}",
                    }
                ],
            },
            {
                "ok": False,
                "problems": [{"where": "history[3]", "message": "DPD-AAAAAA needs repair"}],
            },
            {
                "ok": False,
                "problems": [
                    {
                        "where": "history[2]",
                        "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}",
                    }
                ],
            },
            {"ok": True, "state": "written"},
        ]
    )
    ctx_b = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(
            invariant_outcomes={
                "INV-17MDGK": {"disposition": "moved"},
                "INV-222222": {"disposition": "moved"},
            }
        ),
        bridge=cast(Any, bridge_b),
        client=cast(Any, client_b),
        draft=draft_b,
        provenance=prov_b,
        result=stage3_publish.Stage3Result(),
    )
    stage3_publish._commit_with_bounded_repair(ctx_b)
    assert ctx_b.result.writer_repair_rounds == 1
    assert len(client_b.calls) == 2
    assert bridge_b.calls == 4
    assert draft_b.history[0]["disposition"] == "no_impact"
    assert draft_b.history[1]["disposition"] == "no_impact"
    _assert_writer_abort_and_scoped_rejudgment(tmp_path, cfg, _RepairClient, _SeqBridge)


def _assert_writer_abort_and_scoped_rejudgment(
    tmp_path: Path, cfg: Any, repair_client_cls: type[Any], seq_bridge_cls: type[Any]
) -> None:
    # Twice-invalid writer repair patch aborts LLM_SCHEMA_INVALID with zero mutation to draft.
    draft_bad = HandoffDraft(
        history=[{"subject": "INV-KEEP1", "disposition": "no_impact", "reason": "valid sibling"}]
    )
    prov_bad = ProvenanceLedger(
        items=[ProvenanceItem("history", "INV-KEEP1", "c0", "stage2a", "sha")],
        baseline_dispositions={"INV-KEEP1": "no_impact"},
    )
    client_bad = repair_client_cls(
        [{"upsert_entries": [{"title": "x" * 81}]}, {"upsert_entries": [{"title": "y" * 81}]}]
    )
    bridge_bad = seq_bridge_cls(
        [{"ok": False, "problems": [{"where": "entries[1]", "message": "bad"}]}]
    )
    ctx_bad = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(Any, bridge_bad),
        client=cast(Any, client_bad),
        draft=draft_bad,
        provenance=prov_bad,
        result=stage3_publish.Stage3Result(),
        prior_logged_call_ids=frozenset({"c0"}),
    )
    with pytest.raises(HarnessAbort) as ab_wr:
        stage3_publish._commit_with_bounded_repair(ctx_bad)
    assert ab_wr.value.stop_reason == StopReason.LLM_SCHEMA_INVALID
    assert draft_bad.entries == [] and draft_bad.history[0]["subject"] == "INV-KEEP1"

    # Scoped rejudgment: checkpoint restores linked_paths_by_inv across disjoint files, rejects wrong-ID
    # without relabeling, processes 9 subjects in bounded groups, preserves per-call origins & sibling
    # covers on non-destructive withdrawal, and forwards directive reason.
    s0_dis = _make_stage0(
        file_diffs={"src/a.py": "+a_change\n", "src/b.py": "+b_change\n"},
        bundle={
            "linkedItems": [{"invariantId": "INV-A00001", "anchors": [{"path": "src/a.py"}]}],
            "invariantCatalog": {"INV-A00001": {"statement": "a_change rule"}},
        },
    )
    ck_p = write_post_mqc_checkpoint(
        tmp_path / "ck-dis",
        build_post_mqc_checkpoint(
            CheckpointBuildInputs(
                round_num=1,
                run_id="r1",
                contract_path=cfg.contract_path,
                code_root=cfg.code_root,
                memory_root=cfg.memory_root,
                stage0=s0_dis,
                stage1=Stage1Result(post_stage1_bundle=s0_dis.bundle),
                stage2=Stage2Result(stored_base_by_id={"INV-A00001": {"id": "INV-A00001"}}),
                draft=HandoffDraft(),
                provenance=ProvenanceLedger(),
                logged_call_ids=[],
                code_tree_id="a" * 40,
                memory_tree_id="b" * 40,
            )
        ),
    )
    r_s0, r_s1, r_s2, _, _, _ = restore_stage_objects(load_post_mqc_checkpoint(ck_p))
    assert r_s2.linked_paths_by_inv == {"INV-A00001": ["src/a.py"]}
    scoped_d = stage3_rejudge.build_scoped_rejudgment_diffs(
        "INV-A00001",
        r_s0,
        r_s1.post_stage1_bundle,
        {"id": "INV-A00001"},
        linked_paths=r_s2.linked_paths_by_inv.get("INV-A00001", ()),
    )
    assert list(scoped_d) == ["src/a.py"]

    # Wrong-ID rejudgment reply is rejected without relabeling & aborts LLM_SCHEMA_INVALID after re-ask.
    be_wid = _ScriptedBackend(
        replies=[
            {"items": [{"id": "INV-WRONG1", "disposition": "no_impact"}]},
            {"items": [{"id": "INV-WRONG2", "disposition": "no_impact"}]},
        ]
    )
    ctx_wid = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=r_s0,
        stage1=r_s1,
        stage2=r_s2,
        bridge=cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        client=BatchModelClient(backend=be_wid, system_prompt="sys"),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )
    with pytest.raises(HarnessAbort) as ab_rj:
        stage3_rejudge._execute_rejudgments(
            ctx_wid, [{"subject": "INV-A00001", "trigger": "MF-1", "reason": "Check a.py"}], 2
        )
    assert ab_rj.value.stop_reason == StopReason.LLM_SCHEMA_INVALID
    assert "Check a.py" in be_wid.requests[0].user_prompt

    # Nine subjects processed in bounded groups + non-destructive withdrawal + per-call origins!
    nine_ids = [f"INV-{i:06d}" for i in range(1, 10)]
    be_nine = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": inv,
                        "disposition": "no_impact",
                        "withdraw_entry_ids": ["RLZ-OLD1"] if inv == "INV-000001" else [],
                        "history_row": {
                            "subject": inv,
                            "disposition": "no_impact",
                            "reason": f"Checked {inv}",
                            "covers": [{"id": "RLZ-OLD1"}] if inv == "INV-000001" else [],
                        },
                    }
                ]
            }
            for inv in nine_ids
        ]
    )
    d_nine = HandoffDraft(
        history=[
            {
                "subject": "INV-000001",
                "disposition": "moved",
                "reason": "prior",
                "covers": [{"id": "RLZ-OLD1"}, {"id": "RLZ-SIB2"}],
            }
        ]
    )
    p_nine = ProvenanceLedger()
    s2_nine = Stage2Result(
        stored_base_by_id={inv: {"id": inv, "statement": "s"} for inv in nine_ids},
        invariant_outcomes={inv: {"disposition": "moved"} for inv in nine_ids},
        owned_entry_ids_by_inv={"INV-000001": ["RLZ-OLD1", "RLZ-SIB2"]},
    )
    ctx_nine = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=r_s0,
        stage1=r_s1,
        stage2=s2_nine,
        bridge=cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        client=BatchModelClient(backend=be_nine, system_prompt="sys"),
        draft=d_nine,
        provenance=p_nine,
    )
    re_h, _, _ = stage3_rejudge._execute_rejudgments(
        ctx_nine,
        [{"subject": inv, "trigger": "MF-9", "reason": f"Why {inv}"} for inv in nine_ids],
        2,
    )
    assert len(re_h) == 9 and len(be_nine.requests) == 9
    h1 = next(h for h in d_nine.history if h["subject"] == "INV-000001")
    assert {"id": "RLZ-OLD1", "remove": True} in h1["covers"]
    assert {"id": "RLZ-SIB2"} in h1["covers"]
    call_ids_by_inv = {
        it.item_key: it.source_call_id for it in p_nine.items if it.item_kind == "history"
    }
    assert len(set(call_ids_by_inv.values())) == 9
    _assert_incremental_scoped_withdrawal(cfg)


def _assert_incremental_scoped_withdrawal(cfg: Any) -> None:
    """Incremental scoped withdrawal preserves retained sibling handoff covers without duplicating unrelated entries."""
    tgt_spec = [
        {
            "path": "src/a.py",
            "locator": {"kind": "file"},
            "rationale": "Attach.",
            "role": "enforcement",
        }
    ]
    ent_a = {"id": "a", "invariant_id": "INV-111111", "keep": ["statement"], "target": tgt_spec}
    ent_b = {"id": "b", "invariant_id": "INV-111111", "keep": ["statement"], "target": tgt_spec}
    ent_c = {"id": "c", "invariant_id": "INV-222222", "keep": ["statement"], "target": tgt_spec}
    dr_w = HandoffDraft(
        entries=[ent_a, ent_b, ent_c],
        history=[
            {
                "subject": "INV-111111",
                "disposition": "extended",
                "reason": "Two entries",
                "covers": [{"handoff": "a"}, {"handoff": "b"}],
            },
            {
                "subject": "INV-222222",
                "disposition": "extended",
                "reason": "Unrelated sibling invariant",
                "covers": [{"handoff": "c"}],
            },
        ],
    )
    captured_docs: list[dict[str, Any]] = []

    class _CaptureBridge(_StubBridge):
        def write_handoff(self, handoff_path: Path, *, commit: bool) -> dict[str, Any]:
            assert commit is True
            captured_docs.append(json.loads(handoff_path.read_text(encoding="utf-8")))
            return {"ok": True, "state": "written"}

    be_w = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "INV-111111",
                        "disposition": "extended",
                        "history_row": {
                            "subject": "INV-111111",
                            "disposition": "extended",
                            "reason": "Keep b",
                        },
                        "withdraw_entry_ids": ["a"],
                        "diff_quote": "shared_code_line = 1",
                        "record_quote": "must remain stable",
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": "INV-111111",
                        "disposition": "extended",
                        "entries": [
                            {
                                "id": "d",
                                "invariant_id": "INV-111111",
                                "keep": ["statement"],
                                "target": tgt_spec,
                            }
                        ],
                        "history_row": {
                            "subject": "INV-111111",
                            "disposition": "extended",
                            "covers": [{"handoff": "b"}, {"handoff": "d"}],
                            "reason": "Keep b and add d",
                        },
                        "diff_quote": "shared_code_line = 1",
                        "record_quote": "must remain stable",
                    }
                ]
            },
        ]
    )
    s0_w = _make_stage0(file_diffs={"src/a.py": "+shared_code_line = 1"})
    s2_w = Stage2Result(
        stored_base_by_id={"INV-111111": {"statement": "must remain stable"}},
        linked_paths_by_inv={"INV-111111": ["src/a.py"]},
    )
    ctx_w = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=s0_w,
        stage1=Stage1Result(),
        stage2=s2_w,
        bridge=cast(Any, _CaptureBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        client=BatchModelClient(backend=be_w, system_prompt="sys"),
        draft=dr_w,
        provenance=ProvenanceLedger(),
    )
    stage3_mqc._commit_scoped_rejudgments(ctx_w, {"INV-111111": "MF-W1"}, 2)
    assert captured_docs[0] == {
        "entries": [],
        "history": [
            {
                "covers": [{"handoff": "b"}],
                "disposition": "extended",
                "reason": "Keep b",
                "subject": "INV-111111",
            }
        ],
        "records": [],
    }
    assert [e["id"] for e in ctx_w.draft.entries] == ["b", "c"]
    h_inv1 = next(h for h in ctx_w.draft.history if h["subject"] == "INV-111111")
    h_inv2 = next(h for h in ctx_w.draft.history if h["subject"] == "INV-222222")
    assert h_inv1["covers"] == [{"handoff": "b"}]
    assert h_inv2["covers"] == [{"handoff": "c"}]
    # Follow-up rejudgment adding a new entry alongside existing b emits only the new entry
    # and preserves both covers without duplicating b or unrelated c.
    stage3_mqc._commit_scoped_rejudgments(ctx_w, {"INV-111111": "MF-W2"}, 3)
    new_id = captured_docs[1]["entries"][0]["id"]
    assert [e["id"] for e in captured_docs[1]["entries"]] == [new_id]
    assert captured_docs[1]["history"][0]["covers"] == [{"handoff": "b"}, {"handoff": new_id}]
    assert [e["id"] for e in ctx_w.draft.entries] == ["b", "c", new_id]
