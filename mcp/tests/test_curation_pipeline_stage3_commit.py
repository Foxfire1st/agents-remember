"""Unit tests for Stage 3 handoff commit, route-index refresh, rejudgment, and repair accounting."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline.alignments import (
    sync_attached_invariant_covers,
)
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
)
from agents_remember.application.curation_pipeline.assembler import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    CallRecord,
)
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    StopReason,
)
from agents_remember.application.curation_pipeline.stage1.cards import (
    Stage1Result,
)
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Result,
)
from agents_remember.application.curation_pipeline.stage2.relations import (
    Stage2BInputs,
    run_stage2b,
)
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3.publish import (
    Stage3Inputs,
    run_stage3,
)
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.models.knowledge_files.history import (
    MOVED_REANCHOR_REQUIREMENT,
)
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def test_stage3_dry_run_commit_mqc_guards_and_coherence_publish(tmp_path: Path) -> None:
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
            }
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "dry_run"},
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
                        "reason": "INV-1 missing added ENT-ADDED-9",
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
    # Seed client.calls so provenance covers call-0001.
    client.calls.append(
        type(
            "_C", (), {"call_id": "call-0001", "to_document": lambda self: {"callId": "call-0001"}}
        )()
    )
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
    assert draft.history[0]["disposition"] == "extended"
    assert {"id": "ENT-ADDED-9"} in draft.history[0]["covers"]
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
                        "effect": "strengthen",
                        "diff_quote": "return x >= 1",
                        "record_quote": 'Requires "positive"\ninput value',
                        "reasoning": "Threshold tightened",
                        "records": [{"key": "inv-1", "kind": "invariant", "id": "INV-1"}],
                    }
                ]
            },
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "dry_run"},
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
    client.calls.append(
        type(
            "_C", (), {"call_id": "call-0000", "to_document": lambda self: {"callId": "call-0000"}}
        )()
    )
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
    with pytest.raises(HarnessAbort) as dep_exc:
        run_stage2b(
            Stage2BInputs(
                cfg=cfg,
                stage0=_make_stage0(bundle=bundle),
                bundle=bundle,
                client=BatchModelClient(backend=bad_backend, system_prompt="sys"),
                draft=HandoffDraft(),
                provenance=ProvenanceLedger(),
                invariant_outcomes={},
                same_file_flagged=set(),
                family_outcomes={},
                dependent_outcomes={},
                generic_outcomes={},
            )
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

        def route_index_refresh(self) -> dict[str, Any]:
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
    ctx = stage3_publish._Stage3Context(
        cfg=cfg,
        stage0=stage0,
        stage1=Stage1Result(),
        stage2=stage2,
        bridge=cast(Any, _CommitBridge()),
        client=cast(Any, fake_client),
        draft=draft,
        provenance=prov,
        result=stage3_publish.Stage3Result(handoff_path=tmp_path / "handoff.json"),
    )
    patch = {
        "request_fresh_rejudgment_subjects": [
            {"subject": "INV-KE2ZHT", "trigger": "rejudge moved row"}
        ]
    }
    probs = stage3_publish._stage_and_commit_mqc_patch(
        ctx, patch, CallOrigin("call-0001", "stage3_mqc_repair", "sha1"), [], 1
    )
    assert probs == []
    assert fake_client.telemetry.item_reasks == 1
    assert len(written_docs) == 1
    inc_doc = written_docs[0]
    assert len(inc_doc["entries"]) == 1
    ns_entry = inc_doc["entries"][0]
    assert ns_entry["id"] == "call-0003-ENT-KE2ZHT-L15-1"
    assert ns_entry["keep"] == ["statement"]
    _, shape_problems = ar_handoff.read_handoff_shapes({"entries": [ns_entry]})
    assert shape_problems == []
    inc_row = next(h for h in inc_doc["history"] if h["subject"] == "INV-KE2ZHT")
    assert inc_row["disposition"] == "extended"
    assert {"handoff": "call-0003-ENT-KE2ZHT-L15-1"} in inc_row["covers"]
    assert any(e["id"] == "call-0003-ENT-KE2ZHT-L15-1" for e in draft.entries)


def test_strip_dangling_handoff_covers_on_moved() -> None:
    """moved rows drop hallucinated {'handoff': ...} covers in Stage 2 and pre-write sync."""
    prov = ProvenanceLedger()
    row = stage2_knowledge._build_history_row(
        "INV-1K90VW",
        "moved",
        {
            "history_row": {
                "subject": "INV-1K90VW",
                "disposition": "moved",
                "covers": [
                    {"id": "RLZ-1G7NAF"},
                    {"handoff": "E-1k90vw-stages-line-anchor"},
                ],
                "reason": "anchor shifted",
            }
        },
        ["RLZ-1G7NAF"],
        provenance=prov,
    )
    assert row["covers"] == [{"id": "RLZ-1G7NAF"}]
    assert any(
        a["kind"] == "strip_dangling_handoff_cover"
        and a["handoff"] == "E-1k90vw-stages-line-anchor"
        for a in prov.deterministic_alignments
    )

    # Pre-write sync strips dangling handoff covers without masking a truly missing extended entry.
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
    events = sync_attached_invariant_covers(draft, prov2)
    assert len([e for e in events if e["kind"] == "strip_dangling_handoff_cover"]) == 2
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

    # Case A: pure deterministic resolution leaves writer_repair_rounds == 0 and 0 LLM repair calls.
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
    ctx_a = stage3_publish._Stage3Context(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(invariant_outcomes={"INV-17MDGK": {"disposition": "moved"}}),
        bridge=cast(Any, bridge_a),
        client=cast(Any, client_a),
        draft=draft_a,
        provenance=prov_a,
        result=stage3_publish.Stage3Result(handoff_path=tmp_path / "handoff_a.json"),
    )
    stage3_publish._commit_with_bounded_repair(ctx_a)
    assert ctx_a.result.writer_repair_rounds == 0
    assert len(client_a.calls) == 1
    assert bridge_a.calls == 2
    assert draft_a.history[0]["disposition"] == "no_impact"

    # Case B: 2 deterministic alignments + 1 LLM repair round -> writer_repair_rounds == 1.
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
            # Round 0 attempt 1: det alignment #1 resolves INV-17MDGK
            {
                "ok": False,
                "problems": [
                    {
                        "where": "history[1]",
                        "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}",
                    }
                ],
            },
            # Round 0 det re-submit: DPD problem needs LLM repair round 1
            {
                "ok": False,
                "problems": [{"where": "history[3]", "message": "DPD-AAAAAA needs repair"}],
            },
            # Round 1 attempt 1: det alignment #2 resolves INV-222222
            {
                "ok": False,
                "problems": [
                    {
                        "where": "history[2]",
                        "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}",
                    }
                ],
            },
            # Round 1 det re-submit: succeeds!
            {"ok": True, "state": "written"},
        ]
    )
    ctx_b = stage3_publish._Stage3Context(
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
        result=stage3_publish.Stage3Result(handoff_path=tmp_path / "handoff_b.json"),
    )
    stage3_publish._commit_with_bounded_repair(ctx_b)
    assert ctx_b.result.writer_repair_rounds == 1
    assert len(client_b.calls) == 2
    assert bridge_b.calls == 4
    assert draft_b.history[0]["disposition"] == "no_impact"
    assert draft_b.history[1]["disposition"] == "no_impact"
