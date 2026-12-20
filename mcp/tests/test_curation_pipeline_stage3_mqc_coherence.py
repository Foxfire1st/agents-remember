"""Unit tests for Stage 3 MQC incremental repair, because validation, batching, coherence, and ground-truth."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agents_remember.application.curation_pipeline import ar_bridge
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    CallRecord,
    DualBoundSpec,
    pack_batches,
)
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    apply_repair_patch_guarded,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import (
    BECAUSE_FIELD_NOTE,
    REQUIREMENT_REFERENCE_FIELDS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_stage3_coherence_prompt,
    build_stage3_repair_prompt,
    compact_json,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as stage3_coherence
from agents_remember.application.curation_pipeline.stage3 import coherence_truth as stage3_ct
from agents_remember.application.curation_pipeline.stage3 import coherence_truth as stage3_truth
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3.mqc import (
    extract_structured_mqc_findings,
)
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs, run_stage3
from agents_remember.models.curation_pipeline import LLMCallResult
from agents_remember.models.knowledge_files.shapes import RequirementReference
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _ok_call(call_id: str) -> Any:
    return type(
        "_C", (), {"call_id": call_id, "ok": True, "to_document": lambda self: {"callId": call_id}}
    )()


def test_stage3_mqc_incremental_repair_and_coherence_publish_repair(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    (cfg.code_root / "src").mkdir(parents=True)
    (cfg.code_root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    cands_path = tmp_path / "cands2.json"
    cands_path.write_text(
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
    backend = _ScriptedBackend(
        replies=[
            # Writer refusal repair patch
            {
                "upsert_history": [
                    {
                        "subject": "INV-1",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "repaired",
                    }
                ]
            },
            # MQC incremental repair patch
            {
                "upsert_entries": [{"id": "e-mqc", "invariant_id": "INV-1", "keep": ["statement"]}],
                "upsert_records": [{"key": "r-mqc", "kind": "invariant", "id": "INV-1"}],
                "upsert_history": [
                    {
                        "subject": "INV-1",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "mqc fixed",
                    }
                ],
            },
            # Coherence batch with invalid evidenceRef triggers pre-publish retry
            {
                "judgments": [
                    {
                        "sourceFile": "src/a.py",
                        "onboardingFile": "onboarding/src/a.py.md",
                        "classification": "updated",
                        "disposition": "reconciled",
                        "rationale": "Initial",
                        "evidenceRef": "badns:src/nonexistent.py",
                    }
                ]
            },
            # Coherence batch retry fixes evidenceRef pre-publish
            {
                "judgments": [
                    {
                        "sourceFile": "src/a.py",
                        "onboardingFile": "onboarding/src/a.py.md",
                        "classification": "updated",
                        "disposition": "reconciled",
                        "rationale": "Batch repaired",
                        "evidenceRef": "code:src/a.py",
                    }
                ]
            },
            # Coherence publish refusal repair reply
            {
                "judgments": [
                    {
                        "sourceFile": "src/a.py",
                        "onboardingFile": "onboarding/src/a.py.md",
                        "classification": "updated",
                        "disposition": "reconciled",
                        "rationale": "Fixed",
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
            {"ok": False, "problems": [{"where": "history[1]", "message": "INV-1 needs reason"}]},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[
            {
                "ok": False,
                "blockingCount": 1,
                "repairFindings": [{"check": "knowledge", "reason": "INV-1 missing clause"}],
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
                "preparedBindingDigest": "d2",
                "candidatesPath": str(cands_path),
            },
            {"ok": False, "summary": "bad evidenceRef", "detail": "code:src/a.py"},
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
                    "disposition": "changed",
                    "effect": "clarify",
                    "reason": "init",
                }
            ]
        ),
        CallOrigin("call-0000", "stage2a_invariants", "sha"),
    )
    client.calls.append(_ok_call("call-0000"))
    res = run_stage3(
        Stage3Inputs(
            cfg,
            _make_stage0(),
            Stage1Result(),
            Stage2Result(invariant_outcomes={"INV-1": {"disposition": "changed"}}),
            cast(InProcessARBridge, bridge),
            client,
            draft,
            prov,
        )
    )
    assert res.writer_repair_rounds == 1
    assert res.mqc_repair_rounds == 1
    assert res.coherence_validate["closeoutReady"] is True


def test_mqc_repair_touched_record_guard_blocks_history_keys_and_surfaces_refusal(
    tmp_path: Path,
) -> None:
    """Reject history keys in upsert_records pre-mutation and feed refusal to next round."""
    prompt = build_stage3_repair_prompt(
        stage_label="MQC INCREMENTAL REPAIR",
        round_num=1,
        payload={"problems": [{"code": "touched_record", "subject": "DEC-FC437Q"}]},
    )
    assert "touched_record" in prompt
    assert "upsert_history" in prompt
    assert "no history keys in records" in prompt

    cfg = _make_cfg(tmp_path)
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text('{"candidates": []}', encoding="utf-8")
    stage0 = _make_stage0()
    prov = ProvenanceLedger()
    draft = HandoffDraft(
        history=[{"subject": "INV-AAAAAA", "disposition": "no_impact", "reason": "Unchanged."}]
    )
    prov.record(ProvenanceItem("history", "INV-AAAAAA", "call-0001", "stage2a", "sha"))
    blocking_mqc = {
        "ok": False,
        "blockingCount": 1,
        "repairFindings": [
            {
                "code": "touched_record",
                "subject": "DEC-FC437Q",
                "message": "Record DEC-FC437Q needs a history row.",
            }
        ],
    }
    clean_mqc = {
        "ok": True,
        "blockingCount": 0,
        "qualityChecklistStatus": "ready-for-closeout",
        "knowledgeGateSummary": {"state": "pass", "openItemCount": 0, "violationCount": 0},
    }
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "planned"},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[blocking_mqc, blocking_mqc, clean_mqc],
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
                "upsert_records": [
                    {
                        "key": "DEC-FC437Q",
                        "kind": "decision",
                        "id": "DEC-FC437Q",
                        "disposition": "changed",
                        "effect": "clarify",
                    }
                ]
            },
            {
                "upsert_history": [
                    {
                        "subject": "DEC-FC437Q",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "Decision revision advanced after reconsideration refresh.",
                    }
                ]
            },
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
    res = stage3_publish.run_stage3(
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
    assert res.mqc_repair_rounds == 2
    assert draft.records == []
    assert any(h.get("subject") == "DEC-FC437Q" for h in draft.history)
    assert len(backend.requests) == 2
    assert "previous_write_refusals" in backend.requests[1].user_prompt
    assert "has history keys" in backend.requests[1].user_prompt
    assert "DEC-FC437Q" in backend.requests[1].user_prompt


def test_transactional_mqc_commit_and_hunk_no_invariant_guard(tmp_path: Path) -> None:
    """Copy-and-promote transactional MQC commit and hunk:/file: no_invariant pre-check."""
    for bad_subj in ("hunk:sha256:b6301c30", "file:mcp/a.py@abc"):
        errs = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {"subject": bad_subj, "disposition": "no_impact", "reason": "wrong"}
                ]
            }
        )
        assert len(errs) >= 1 and "no_invariant" in errs[0]
    assert (
        stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "hunk:sha256:b6301c30",
                        "disposition": "no_invariant",
                        "reason": "ok",
                    }
                ]
            }
        )
        == []
    )
    prompt = build_stage3_repair_prompt(
        stage_label="MQC INCREMENTAL REPAIR",
        round_num=1,
        payload={"problems": [], "affected": {}, "context": {}},
    )
    assert "`hunk:`/`file:` needs `no_invariant`" in prompt

    code_root = tmp_path / "code"
    mem_root = tmp_path / "mem"
    out_dir = tmp_path / "out"
    code_root.mkdir()
    mem_root.mkdir()
    out_dir.mkdir()
    cfg = PipelineConfig(
        contract_path=tmp_path / "contract.md",
        config_path=tmp_path / "cfg.json",
        code_root=code_root,
        memory_root=mem_root,
        out_dir=out_dir,
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=tmp_path),
    )
    s0 = stage0_prep.Stage0State(
        leaf_id="261130-FEA-L5",
        task_doc_rel_str="task.json",
        base_commit="abc",
        bundle={},
        pass1_citation_fix={"ok": True},
        file_diffs={},
        changed_files=[],
        verified_test_nodeids={},
        shared_prefix="",
        shared_diff_files=frozenset(),
    )

    class _TxBridge:
        def __init__(self) -> None:
            self.writes: list[dict[str, Any]] = []

        def write_handoff(self, handoff_path: Path, *, commit: bool = True) -> dict[str, Any]:
            del commit
            doc = json.loads(handoff_path.read_text(encoding="utf-8"))
            self.writes.append(doc)
            if len(self.writes) == 1:
                return {
                    "ok": False,
                    "state": "refused",
                    "problems": [{"where": "history[1]", "message": "simulated write refusal"}],
                }
            return {"ok": True, "state": "written"}

        def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
            del dry_run
            return {"ok": True}

    class _DummyBackend:
        profile_name = "stub"
        default_max_tokens = 16_384
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 200_000

    client = BatchModelClient(backend=cast(Any, _DummyBackend()), system_prompt="sys")
    for cid, sl in (("call-r1", "r1"), ("call-r2", "r2")):
        client.calls.append(
            CallRecord(
                cid,
                "stage3_mqc_repair",
                sl,
                f"sha-{sl}",
                {},
                "{}",
                "",
                prompt_tokens=10,
                completion_tokens=10,
                cached_tokens=0,
                elapsed_seconds=0.1,
            )
        )
    bridge = _TxBridge()
    prov, draft = ProvenanceLedger(), HandoffDraft()
    ctx = stage3_publish.Stage3Inputs(
        cfg=cfg,
        stage0=s0,
        stage1=stage1_cards.Stage1Result(),
        stage2=stage2_knowledge.Stage2Result(),
        bridge=cast(Any, bridge),
        client=client,
        draft=draft,
        provenance=prov,
        result=stage3_publish.Stage3Result(),
    )
    # Round 1 writes onboarding:a with 'updated' -> simulated write refusal leaves draft untouched.
    r1_probs = stage3_mqc._stage_and_commit_mqc_patch(
        ctx,
        stage3_mqc._MqcPatchCommit(
            {
                "upsert_history": [
                    {"subject": "onboarding:a.py", "disposition": "updated", "reason": "r1"}
                ]
            },
            CallOrigin("call-r1", "stage3_mqc_repair", "sha1"),
            [],
            1,
        ),
    )
    assert len(r1_probs) == 1
    assert draft.history == []
    assert "onboarding:a.py" not in prov.baseline_dispositions

    # Round 2 submits corrected disposition 'no_impact' -> commits & promotes cleanly!
    r2_probs = stage3_mqc._stage_and_commit_mqc_patch(
        ctx,
        stage3_mqc._MqcPatchCommit(
            {
                "upsert_history": [
                    {"subject": "onboarding:a.py", "disposition": "no_impact", "reason": "r2"}
                ]
            },
            CallOrigin("call-r2", "stage3_mqc_repair", "sha2"),
            [],
            2,
        ),
    )
    assert r2_probs == []
    assert len(draft.history) == 1 and draft.history[0]["disposition"] == "no_impact"
    prov.snapshot_baseline_dispositions(draft.to_strict_dict())

    # Unauthorized flip on already-committed 'onboarding:a.py' IS refused!
    flip_probs = stage3_mqc._stage_and_commit_mqc_patch(
        ctx,
        stage3_mqc._MqcPatchCommit(
            {
                "upsert_history": [
                    {"subject": "onboarding:a.py", "disposition": "updated", "reason": "flip"}
                ]
            },
            CallOrigin("call-r2", "stage3_mqc_repair", "sha2"),
            [],
            3,
        ),
    )
    assert len(flip_probs) == 1 and "unauthorized disposition flip" in str(flip_probs[0])


def test_validate_because_across_stage2_stage3_and_prompt() -> None:
    """canonical TypeAdapter(Because) rejects prose/[] across Stage-2A/2B/3 + prompt parity."""
    prose_because = ["The touched anchor is the Panda codegen scripts; unchanged."]
    valid_dec = ["DEC-FC437Q"]
    valid_req = [
        {
            "task": {"repository": "agents-remember", "path": "261125_dep"},
            "packet": "packets/req.md",
            "id": "MIK-R21",
            "version": "v1",
        }
    ]

    # Direct validator: rejects prose & []; accepts DEC-* and RequirementReference.
    prose_probs = stage2_dtos.validate_because_problems(
        {"because": prose_because}, subject="INV-9Z6JJ0"
    )
    assert prose_probs and prose_probs[0].code == "invalid_because"
    empty_probs = stage2_dtos.validate_because_problems({"because": []}, subject="INV-9Z6JJ0")
    assert empty_probs and empty_probs[0].code == "invalid_because"
    assert stage2_dtos.validate_because_problems({"because": valid_dec}, subject="INV-9Z6JJ0") == []
    assert stage2_dtos.validate_because_problems({"because": valid_req}, subject="INV-9Z6JJ0") == []
    assert stage2_dtos.validate_because_problems({}, subject="INV-9Z6JJ0") == []

    # Stage-2A invariants validator.
    inv_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-9Z6JJ0",
            "disposition": "moved",
            "history_row": {
                "subject": "INV-9Z6JJ0",
                "disposition": "moved",
                "because": prose_because,
                "reason": "Anchor shifted.",
            },
        },
        ("corpus", {}, []),
        check_quotes=False,
    )
    assert inv_err is not None and "because" in inv_err
    assert (
        stage2_knowledge.validate_invariant_reply(
            {
                "id": "INV-9Z6JJ0",
                "disposition": "moved",
                "history_row": {
                    "subject": "INV-9Z6JJ0",
                    "disposition": "moved",
                    "because": valid_dec,
                    "reason": "Anchor shifted.",
                },
            },
            ("corpus", {}, []),
            check_quotes=False,
        )
        is None
    )

    # Stage-2B families forbids because; dependents & generic RecordRow validate via Because.
    fam_err = stage2_relations._validate_family_reply(
        {"id": "FAM-AAAAAA", "required_members": ["INV-1"]},
        {
            "disposition": "no_impact",
            "history_row": {
                "subject": "FAM-AAAAAA",
                "disposition": "no_impact",
                "examined": ["INV-1"],
                "because": valid_dec,
                "reason": "Unchanged.",
            },
        },
    )
    assert fam_err is not None and "because" in fam_err

    dep_err = stage2_relations._validate_dependent_reply(
        {"id": "DPD-AAAAAA", "document_edited": True, "existing_stands_on": []},
        {
            "action": "confirm",
            "record": {"key": "DPD-AAAAAA", "kind": "dependent", "id": "DPD-AAAAAA", "fields": {}},
            "history_row": {
                "subject": "DPD-AAAAAA",
                "disposition": "changed",
                "effect": "clarify",
                "because": prose_because,
                "reason": "Confirmed.",
            },
        },
    )
    assert dep_err is not None and "because" in dep_err

    wkn_item = {"id": "WKN-HSBTYW", "subject": "WKN-HSBTYW"}
    gen_err = stage2_relations._validate_generic_reply(
        wkn_item,
        {
            "history_rows": [
                {
                    "subject": "WKN-HSBTYW",
                    "disposition": "no_impact",
                    "because": prose_because,
                    "reason": "Still open.",
                }
            ]
        },
        allow_raise=False,
    )
    assert gen_err is not None and "because" in gen_err
    assert (
        stage2_relations._validate_generic_reply(
            wkn_item,
            {
                "history_rows": [
                    {
                        "subject": "WKN-HSBTYW",
                        "disposition": "no_impact",
                        "because": valid_req,
                        "reason": "Still open.",
                    }
                ]
            },
            allow_raise=False,
        )
        is None
    )

    # Stage-3 repair patch validator catches prose because on INV-* and forbidden because on FAM-*.
    patch_errs = stage3_mqc._validate_patch_pre(
        {
            "upsert_history": [
                {
                    "subject": "INV-9Z6JJ0",
                    "disposition": "moved",
                    "because": prose_because,
                    "reason": "x",
                },
                {
                    "subject": "FAM-AAAAAA",
                    "disposition": "no_impact",
                    "examined": ["INV-1"],
                    "because": valid_dec,
                    "reason": "x",
                },
            ]
        }
    )
    assert len(patch_errs) >= 2
    assert any("INV-9Z6JJ0" in e for e in patch_errs)
    assert any("FAM-AAAAAA" in e for e in patch_errs)

    # Prompt parity: RequirementReference fields derived directly from AR model.
    assert tuple(RequirementReference.model_fields) == REQUIREMENT_REFERENCE_FIELDS
    for fname in RequirementReference.model_fields:
        assert f'"{fname}"' in BECAUSE_FIELD_NOTE
    pctx = StagePromptContext(leaf_id="261125-DEP-L15", task_doc_ref="t.json")
    assert BECAUSE_FIELD_NOTE in build_stage2a_knowledge_prompt(
        "invariants", [{"id": "INV-1"}], pctx
    )
    assert BECAUSE_FIELD_NOTE in build_stage2a_knowledge_prompt(
        "same_file", [{"id": "a::INV-1"}], pctx
    )
    assert BECAUSE_FIELD_NOTE in build_stage2b_prompt("dependents", [{"id": "DPD-1"}], pctx)
    assert BECAUSE_FIELD_NOTE in build_stage2b_prompt("generic", [{"id": "WKN-1"}], pctx)


def test_mqc_dedup_by_gate_ids_and_dual_bound_batching_330_findings(
    tmp_path: Path,
) -> None:
    """dedup gate/worklist open items by id (330 not 660) + pack 330 findings w/ 0 overflow."""
    item_ids = [f"sha256:{i:064x}" for i in range(330)]
    repair_findings = [
        {
            "check": "knowledge-gate",
            "code": "knowledge-item-open",
            "itemId": iid,
            "path": "knowledge/history/261125-DEP-L15.json",
            "reason": f"unexplained_hunk item {i} is open: missing onboarding row.",
        }
        for i, iid in enumerate(item_ids)
    ]
    wl_items = [
        {
            "id": iid,
            "kind": "unexplained_hunk",
            "subject": f"hunk:dashboard/package-lock.json@{i}",
            "satisfiedBy": None,
            "facts": {"path": "dashboard/package-lock.json"},
        }
        for i, iid in enumerate(item_ids)
    ]
    wl_path = tmp_path / "knowledge-worklist.json"
    wl_path.write_text(json.dumps({"items": wl_items}), encoding="utf-8")
    mqc = {
        "repairFindings": repair_findings,
        "knowledgeWorklist": {"path": str(wl_path)},
        "knowledgeGate": {"state": "refused", "openItemCount": 330},
    }
    extracted = extract_structured_mqc_findings(mqc)
    assert len(extracted) == 330

    # Dual-bound MQC repair packer splits 330 findings into N batches with 0 SLICE_OVERFLOW.
    spec = DualBoundSpec(32000, 512, 16384, stage3_mqc._MQC_OUT, 64, "stage3_mqc_repair")
    batches = pack_batches(extracted, render_item=compact_json, spec=spec)
    assert len(batches) > 1
    assert sum(len(b) for b in batches) == 330


class Stage3CoherenceAndMqcHalvingTests(unittest.TestCase):
    """Subtest-packed proofs for coherence validation, ground-truth checks, halving, and typed problems."""

    def test_coherence_evidence_truth_halving_mqc_and_typed_problems(self) -> None:
        with (
            self.subTest("coherence_evidence_ref_validation_and_reask"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_coherence_evidence_ref_validation(Path(raw))

        with (
            self.subTest("coherence_ground_truth_catches_contradictions_and_deleted_pair_fallback"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_coherence_ground_truth(Path(raw))

        with (
            self.subTest("coherence_two_candidate_exhaustion_halves_in_order_without_duplicates"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_coherence_halving(Path(raw))

        with (
            self.subTest("mqc_multi_finding_exhaustion_halves_without_duplicate_writes"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_mqc_repair_halving(Path(raw))

        with (
            self.subTest("stage3_context_logged_ids_and_strip_roots"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_logged_ids_and_strip_roots(Path(raw))

        with self.subTest("extract_reply_problems_preserves_typed_validation_problems"):
            self._assert_typed_validation_problems()

        with (
            self.subTest("one_based_index_closure_and_coherence_publish_repair_and_truth"),
            tempfile.TemporaryDirectory() as raw,
        ):
            self._assert_index_and_coherence_repair_contracts(Path(raw))

    def _assert_index_and_coherence_repair_contracts(self, tmp_path: Path) -> None:
        # 1-based index selection selects [0] and leaves adjacent [1] untouched; unrelated same-file
        # entry never strips unrelated hunks without affirmative supersession problem.
        dr = HandoffDraft(
            history=[
                {"subject": "first", "disposition": "moved", "reason": "r1"},
                {"subject": "second", "disposition": "moved", "reason": "r2"},
                {
                    "subject": "hunk:sha256:" + "a" * 64,
                    "disposition": "no_invariant",
                    "reason": "x",
                },
            ]
        )
        self.assertEqual(
            stage2_closure._problem_history_subjects(
                dr, [{"where_index": 1, "where_section": "history", "target_id": "first"}]
            ),
            {"first"},
        )
        self.assertEqual(
            [
                h["subject"]
                for h in stage3_mqc._select_affected(
                    dr, [{"where_index": 1, "where_section": "history"}]
                )["history"]
            ],
            ["first"],
        )
        removed_none = stage2_closure.cleanup_superseded_same_file_hunks(
            dr,
            {"problems": [{"where": "entries[1]", "message": "unrelated"}]},
            {"ENT-1"},
            ProvenanceLedger(),
        )
        self.assertEqual(removed_none, [])

        # _publish_coherence re-asks ONLY rejected key, preserves accepted sibling, consumes corrected
        # payload on 2nd publish, and prunes stale evidence digests.
        pub_calls: list[dict[str, Any]] = []

        def _pub(req: dict[str, Any]) -> dict[str, Any]:
            pub_calls.append(req)
            if len(pub_calls) == 1:
                return {
                    "ok": False,
                    "problems": [{"target_id": "a.py", "message": "revise a.py judgment"}],
                }
            return {"ok": True, "state": "published"}

        cand_a = {"sourceFile": "a.py", "onboardingFile": "a.py.md", "classification": "updated"}
        cand_b = {"sourceFile": "b.py", "onboardingFile": "b.py.md", "classification": "updated"}
        j_a_old = {
            **cand_a,
            "disposition": "reconciled",
            "rationale": "rejected rationale",
            "evidenceRef": "code:a.py",
        }
        j_b_ok = {
            **cand_b,
            "disposition": "reconciled",
            "rationale": "accepted sibling",
            "evidenceRef": "code:b.py",
        }
        # Model tries to overwrite b.py AND returns corrected a.py -> b.py MUST stay accepted sibling!
        be_rep = _ScriptedBackend(
            replies=[
                {
                    "judgments": [
                        {
                            **cand_a,
                            "disposition": "reconciled",
                            "rationale": "corrected rationale",
                            "evidenceRef": "code:a_new.py",
                        },
                        {
                            **cand_b,
                            "disposition": "reconciled",
                            "rationale": "SHOULD NOT OVERWRITE",
                            "evidenceRef": "code:b.py",
                        },
                    ]
                }
            ]
        )
        ctx_p = Stage3Inputs(
            cfg=_make_cfg(tmp_path),
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(Any, SimpleNamespace(curator_coherence=_pub, contract=None)),
            client=BatchModelClient(backend=be_rep, system_prompt="sys"),
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
        )
        env_p = stage3_coherence._CoherenceEnv(
            changed_mem=[],
            summaries={},
            attempt_round=1,
            judged_evidence_digests={"code:a.py": "old-sha", "code:b.py": "b-sha"},
        )
        stage3_coherence._publish_coherence(ctx_p, env_p, [cand_a, cand_b], [j_a_old, j_b_ok], "b")
        self.assertEqual(len(pub_calls), 2)
        self.assertEqual(len(be_rep.requests), 1)
        self.assertNotEqual(pub_calls[0]["judgments"], pub_calls[1]["judgments"])
        by_src = {j["sourceFile"]: j for j in pub_calls[1]["judgments"]}
        self.assertEqual(by_src["a.py"]["rationale"], "corrected rationale")
        self.assertEqual(by_src["b.py"]["rationale"], "accepted sibling")
        self.assertNotIn("code:a.py", pub_calls[1]["expected_evidence_digests"])

        # Negated rationale ("not a sidecar-only update") is NOT falsely flagged as contradiction,
        # directory route is recognized as existing, and failed git diff aborts fail-closed.
        truth_prose = stage3_truth.CoherenceCandidateTruth(
            source_file="src/app.py",
            onboarding_file="onboarding/src/app.py.md",
            card_rel="onboarding/src/app.py.md",
            sidecar_rel="onboarding/src/app.py.json",
            source_exists=True,
            source_status="modified",
            card_md_exists=True,
            card_md_changed=True,
            sidecar_exists=True,
            sidecar_changed=True,
            prose_changed=True,
            card_deleted=False,
        )
        self.assertEqual(
            stage3_truth.detect_coherence_truth_contradictions(
                {"rationale": "Updated card prose; this was not a sidecar-only update."},
                truth_prose,
            ),
            [],
        )
        self.assertTrue(
            stage3_truth.detect_coherence_truth_contradictions(
                {"rationale": "Only sidecar-only update occurred."},
                truth_prose,
            )
        )
        (tmp_path / "pkg").mkdir()
        self.assertEqual(
            stage3_truth._source_exists_and_status(tmp_path, "pkg", {"pkg/a.py": "M"}),
            (True, "modified"),
        )
        self.assertEqual(
            stage3_truth._source_exists_and_status(tmp_path, ".", {"pkg/a.py": "M"}),
            (True, "modified"),
        )
        self.assertEqual(
            stage3_truth._source_exists_and_status(tmp_path, "pkg", {}),
            (True, "unchanged"),
        )
        git_fail_dir = tmp_path / "git-fail"
        git_fail_dir.mkdir()
        _git_fixture(git_fail_dir, "init", "-q")
        with self.assertRaises(HarnessAbort) as ab_git:
            stage3_truth._git_name_status(git_fail_dir, "deadbeef")
        self.assertEqual(ab_git.exception.stop_reason, StopReason.SCHEMA_OR_REGISTRY_DRIFT)
        self._assert_patch_handles_ownership_and_exact_offending()

    def _assert_patch_handles_ownership_and_exact_offending(self) -> None:
        # Multi-batch round-1 patch handles do not collide across distinct invariants; retries stay stable.
        alloc = stage2_dtos.LocalHandleAllocator(run_tag="s3")
        ctx = cast(Any, SimpleNamespace(handle_allocator=alloc))
        e_inv1 = {
            "id": "e1",
            "invariant_id": "INV-111111",
            "keep": ["statement"],
            "target": [
                {
                    "path": "a.py",
                    "locator": {"kind": "file"},
                    "rationale": "Attach.",
                    "role": "enforcement",
                }
            ],
        }
        e_inv2 = {**e_inv1, "invariant_id": "INV-222222"}
        p1 = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv1]}, 1, "b1")
        p1_retry = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv1]}, 1, "b1")
        p2 = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv2]}, 1, "b2")
        self.assertEqual(p1["upsert_entries"][0]["id"], p1_retry["upsert_entries"][0]["id"])
        self.assertNotEqual(p1["upsert_entries"][0]["id"], p2["upsert_entries"][0]["id"])
        # Restored allocator binds handles to (kind, owner): echoing s3-0001 for INV-222222
        # fails preflight, fails raw guarded apply, and disambiguates cleanly when bound.
        bound_e1 = p1["upsert_entries"][0]
        dr_rest = HandoffDraft(
            entries=[bound_e1],
            history=[{"subject": "INV-111111", "covers": [{"handoff": bound_e1["id"]}]}],
        )
        prov_rest = ProvenanceLedger()
        orig1 = CallOrigin("call-1", "stage3_mqc", "sha1")
        prov_rest.record(
            ProvenanceItem("entry", bound_e1["id"], orig1.call_id, orig1.phase, orig1.prompt_sha256)
        )
        restored = stage2_dtos.LocalHandleAllocator.from_draft(dr_rest, state=alloc.to_state())
        conflict_pp = {"upsert_entries": [{**e_inv2, "id": bound_e1["id"]}]}
        pre_conf = stage3_mqc._validate_patch_pre(conflict_pp, dr_rest)
        self.assertTrue(any("handle_owner_conflict" in e for e in pre_conf), pre_conf)
        raw_res = apply_repair_patch_guarded(
            dr_rest, conflict_pp, prov_rest, CallOrigin("call-raw", "stage3_mqc", "sharaw")
        )
        self.assertFalse(raw_res.applied)
        self.assertEqual(len(dr_rest.entries), 1)
        bound_conf = stage3_mqc._bind_patch_payload(
            cast(Any, SimpleNamespace(handle_allocator=restored)), conflict_pp, 2, "b2"
        )
        self.assertNotEqual(bound_conf["upsert_entries"][0]["id"], bound_e1["id"])
        ok_res = apply_repair_patch_guarded(
            dr_rest, bound_conf, prov_rest, CallOrigin("call-2", "stage3_mqc", "sha2")
        )
        self.assertTrue(ok_res.applied)
        by_id = {e["id"]: e for e in dr_rest.entries}
        self.assertEqual(by_id[bound_e1["id"]]["invariant_id"], "INV-111111")
        self.assertEqual(by_id[bound_conf["upsert_entries"][0]["id"]]["invariant_id"], "INV-222222")
        self.assertEqual(dr_rest.history[0]["covers"], [{"handoff": bound_e1["id"]}])
        e1_prov = next(
            it
            for it in prov_rest.items
            if it.item_kind == "entry" and it.item_key == bound_e1["id"]
        )
        self.assertEqual(e1_prov.source_call_id, "call-1")
        # Cross-kind and cross-owner record handle conflicts are rejected pre-mutation.
        rec_conf = stage3_mqc._validate_patch_pre(
            {"upsert_records": [{"key": bound_e1["id"], "kind": "family", "fields": {}}]},
            dr_rest,
        )
        self.assertTrue(any("handle_owner_conflict" in e for e in rec_conf), rec_conf)
        # Preflight enforces both stored RLZ-* ownership and per-subject handoff ownership.
        dr_own = HandoffDraft(
            entries=[
                {
                    "id": "new-author",
                    "title": "Unrelated proposal",
                    "statement": "Unrelated statement.",
                    "target": e_inv1["target"],
                },
                {
                    "id": "stat-only",
                    "invariant_id": "INV-111111",
                    "statement": "Statement only without sidecar target.",
                },
                e_inv1,
            ],
            history=[
                {
                    "subject": "INV-111111",
                    "disposition": "no_impact",
                    "covers": [{"id": "RLZ-111111"}],
                }
            ],
        )
        bad_own = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-111111",
                        "disposition": "no_impact",
                        "covers": [{"id": "RLZ-222222"}],
                        "reason": "foreign cover",
                    }
                ]
            },
            dr_own,
        )
        self.assertTrue(any("foreign_cover_id" in e for e in bad_own), bad_own)
        bad_new = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-111111",
                        "disposition": "extended",
                        "covers": [{"handoff": "new-author"}],
                        "reason": "unrelated authoring handle",
                    }
                ]
            },
            dr_own,
        )
        self.assertTrue(any("unknown_handoff_cover" in e for e in bad_new), bad_new)
        bad_noside = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-111111",
                        "disposition": "extended",
                        "covers": [{"handoff": "stat-only"}],
                        "reason": "entry writes no sidecar",
                    }
                ]
            },
            dr_own,
        )
        self.assertTrue(any("unknown_handoff_cover" in e for e in bad_noside), bad_noside)
        ok_owned_ho = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-111111",
                        "disposition": "extended",
                        "covers": [{"handoff": "e1"}],
                        "reason": "owned handoff entry with target",
                    }
                ]
            },
            dr_own,
        )
        self.assertEqual(ok_owned_ho, [])
        # ar_bridge forbidden raise refusal selects ONLY the failing second row, never the first.
        dr_rz = HandoffDraft(
            history=[{"subject": "first"}, {"subject": "second", "disposition": "raise"}]
        )
        ref_rz = ar_bridge._check_forbidden_raise_rows(dr_rz.to_strict_dict())
        sel_rz = stage3_mqc._select_affected(
            dr_rz, stage3_rejudge._extract_reply_problems(ref_rz or {})
        )
        self.assertEqual([h["subject"] for h in sel_rz["history"]], ["second"])
        # Coherence offending-candidate selection uses exact target_id & judgments[index], never substring.
        cands_f14 = [
            {"sourceFile": "a.py", "onboardingFile": "a.py.md", "classification": "c"},
            {"sourceFile": "src/a.py", "onboardingFile": "src/a.py.md", "classification": "c"},
        ]
        self.assertEqual(
            [
                c["sourceFile"]
                for c in stage3_coherence._offending_candidates(
                    cands_f14, [{"target_id": "src/a.py"}]
                )
            ],
            ["src/a.py"],
        )
        self.assertEqual(
            [
                c["sourceFile"]
                for c in stage3_coherence._offending_candidates(
                    cands_f14, [{"where": "judgments[1].evidenceRef"}]
                )
            ],
            ["src/a.py"],
        )

    def _assert_coherence_evidence_ref_validation(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        ob_file = cfg.memory_root / "onboarding" / "dashboard" / "scripts" / "overview.md"
        ob_file.parent.mkdir(parents=True, exist_ok=True)
        ob_file.write_text("# Scripts overview\n", encoding="utf-8")
        contract = SimpleNamespace(
            code_worktree=cfg.code_root,
            memory_worktree=cfg.memory_root,
            task_root=tmp_path / "task",
        )
        err_hint = stage3_coherence._validate_coherence_evidence_ref(
            contract, "memory:dashboard/scripts/overview.md"
        )
        assert err_hint is not None
        self.assertIn("existing scoped file", err_hint)
        self.assertIn("did you mean memory:onboarding/dashboard/scripts/overview.md?", err_hint)
        self.assertIsNone(
            stage3_coherence._validate_coherence_evidence_ref(
                contract, "memory:onboarding/dashboard/scripts/overview.md"
            )
        )
        err_no_hint = stage3_coherence._validate_coherence_evidence_ref(
            contract, "memory:does/not/exist.md"
        )
        assert err_no_hint is not None
        self.assertNotIn("did you mean", err_no_hint)
        self._assert_coherence_evidence_ref_reask(cfg, contract)

    def _assert_coherence_evidence_ref_reask(self, cfg: PipelineConfig, contract: Any) -> None:
        cand = {
            "sourceFile": "dashboard/scripts/build.ts",
            "onboardingFile": "dashboard/scripts/overview.md",
            "classification": "source_changed",
        }
        replies: list[LLMCallResult | dict[str, Any]] = [
            {
                "judgments": [
                    {
                        **cand,
                        "disposition": "reconciled",
                        "rationale": "Overview stays current.",
                        "evidenceRef": ref,
                    }
                ]
            }
            for ref in (
                "memory:dashboard/scripts/overview.md",
                "memory:onboarding/dashboard/scripts/overview.md",
            )
        ]
        backend = _ScriptedBackend(replies=replies)
        coh_client = BatchModelClient(backend=backend, system_prompt="sys")
        ctx = stage3_publish.Stage3Inputs(
            cfg=cfg,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(Any, SimpleNamespace(contract=contract)),
            client=coh_client,
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
            result=stage3_publish.Stage3Result(),
        )
        valid: dict[tuple[str, str, str], dict[str, Any]] = {}
        stage3_coherence._judge_one_coherence_batch(
            ctx,
            stage3_coherence._CoherenceEnv(changed_mem=[], summaries={}),
            "batch1_of_1",
            [cand],
            valid,
        )
        self.assertEqual(len(coh_client.calls), 2)
        self.assertEqual(coh_client.calls[1].phase, "stage3_coherence_repair")
        reask_prompt = backend.requests[1].user_prompt
        self.assertIn("memory:onboarding/dashboard/scripts/overview.md", reask_prompt)
        self.assertIn("did you mean memory:onboarding/dashboard/scripts/overview.md?", reask_prompt)
        self.assertEqual(
            valid[stage3_coherence._tuple_key(cand)]["evidenceRef"],
            "memory:onboarding/dashboard/scripts/overview.md",
        )
        self.assertFalse(ctx.provenance.deterministic_alignments)
        prompt_text = build_stage3_coherence_prompt([cand], changed_memory_files=[], summaries={})
        self.assertIn("memory:onboarding/", prompt_text)

    def _assert_coherence_ground_truth(self, tmp_path: Path) -> None:
        code, mem = tmp_path / "code", tmp_path / "mem"
        (code / "src").mkdir(parents=True)
        (mem / "onboarding" / "src").mkdir(parents=True)
        (code / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (code / "src" / "gone.py").write_text("y = 1\n", encoding="utf-8")
        (mem / "onboarding" / "overview.md").write_text("# Root Overview\n", encoding="utf-8")
        (mem / "onboarding" / "src" / "a.py.md").write_text("# a.py\n\nv1\n", encoding="utf-8")
        (mem / "onboarding" / "src" / "gone.py.md").write_text("# gone.py\n", encoding="utf-8")
        for repo in (code, mem):
            _git_fixture(repo, "init", "-q")
            _git_fixture(repo, "config", "user.email", "t@e.com")
            _git_fixture(repo, "config", "user.name", "T")
            _git_fixture(repo, "add", "-A")
            _git_fixture(repo, "commit", "-q", "-m", "base")
        cbase = _git_fixture(code, "rev-parse", "HEAD")
        mbase = _git_fixture(mem, "rev-parse", "HEAD")

        # Edit prose on a.py.md, delete BOTH src/gone.py and onboarding/src/gone.py.md.
        (mem / "onboarding" / "src" / "a.py.md").write_text(
            "# a.py\n\nv2 prose\n", encoding="utf-8"
        )
        (code / "src" / "gone.py").unlink()
        (mem / "onboarding" / "src" / "gone.py.md").unlink()

        cands = [
            {
                "sourceFile": "src/a.py",
                "onboardingFile": "onboarding/src/a.py.md",
                "classification": "updated",
            },
            {
                "sourceFile": "src/gone.py",
                "onboardingFile": "onboarding/src/gone.py.md",
                "classification": "deleted",
            },
        ]
        truth = stage3_ct.collect_coherence_truth(
            code, mem, cands, stage3_ct.CoherenceTruthContext(code_base=cbase, memory_base=mbase)
        )
        t_a = truth[("src/a.py", "onboarding/src/a.py.md")]
        t_g = truth[("src/gone.py", "onboarding/src/gone.py.md")]
        self.assertTrue(t_a.prose_changed and t_a.card_md_exists)
        self.assertTrue(t_g.card_deleted and not t_g.source_exists)
        self.assertEqual(t_g.fallback_evidence_ref, "memory:onboarding/overview.md")

        # Claiming "sidecar-only" when prose changed is caught deterministically!
        p_sidecar = stage3_ct.detect_coherence_truth_contradictions(
            {
                "rationale": "Sidecar-only anchor refresh; prose unchanged.",
                "evidenceRef": "code:src/a.py",
            },
            t_a,
        )
        self.assertEqual([p.code for p in p_sidecar], ["coherence_sidecar_only_contradiction"])

        # Claiming card deleted when card exists on disk is caught!
        p_del = stage3_ct.detect_coherence_truth_contradictions(
            {"rationale": "Card was deleted.", "evidenceRef": "code:src/a.py"},
            t_a,
        )
        self.assertEqual([p.code for p in p_del], ["coherence_deleted_card_contradiction"])

        # Citing deleted file on deleted source+card pair is caught with fallback hint!
        p_ev = stage3_ct.detect_coherence_truth_contradictions(
            {"rationale": "Deleted pair.", "evidenceRef": "code:src/gone.py"},
            t_g,
        )
        self.assertEqual([p.code for p in p_ev], ["coherence_deleted_evidence_ref"])
        self.assertIn("memory:onboarding/overview.md", p_ev[0].message)
        # Fallback ref passes cleanly!
        self.assertEqual(
            stage3_ct.detect_coherence_truth_contradictions(
                {"rationale": "Deleted pair.", "evidenceRef": "memory:onboarding/overview.md"},
                t_g,
            ),
            [],
        )

    def _assert_coherence_halving(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        (cfg.code_root / "src").mkdir(parents=True, exist_ok=True)
        (cfg.code_root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (cfg.code_root / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
        cand_a = {
            "sourceFile": "src/a.py",
            "onboardingFile": "src/a.py.md",
            "classification": "source_changed",
        }
        cand_b = {
            "sourceFile": "src/b.py",
            "onboardingFile": "src/b.py.md",
            "classification": "source_changed",
        }
        exhausted = LLMCallResult(
            ok=False, error="reasoning_exhausted_tokens", finish_reason="length"
        )
        backend = _ScriptedBackend(
            replies=[
                exhausted,
                {
                    "judgments": [
                        {
                            **cand_a,
                            "disposition": "reconciled",
                            "rationale": "A reconciled.",
                            "evidenceRef": "code:src/a.py",
                        }
                    ]
                },
                {
                    "judgments": [
                        {
                            **cand_b,
                            "disposition": "reconciled",
                            "rationale": "B reconciled.",
                            "evidenceRef": "code:src/b.py",
                        }
                    ]
                },
            ]
        )
        client = BatchModelClient(backend=backend, system_prompt="sys")
        bridge = _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)
        ctx = stage3_publish.Stage3Inputs(
            cfg=cfg,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(InProcessARBridge, bridge),
            client=client,
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
            result=stage3_publish.Stage3Result(),
        )
        judgments = stage3_coherence._judge_coherence_batches(
            ctx, [cand_a, cand_b], stage3_coherence._CoherenceEnv(changed_mem=[], summaries={})
        )
        self.assertEqual(client.telemetry.batch_halvings, 1)
        self.assertEqual([j["sourceFile"] for j in judgments], ["src/a.py", "src/b.py"])
        self.assertEqual(
            [r.slice_key for r in backend.requests],
            [
                "stage3_coherence:batch1_of_1",
                "stage3_coherence:batch1_of_1_a",
                "stage3_coherence:batch1_of_1_b",
            ],
        )
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(
            ctx.logged_ids,
            {c.call_id for c in client.calls if getattr(c, "ok", True)},
        )
        self.assertEqual(len(ctx.logged_ids), 2)

    def _assert_mqc_repair_halving(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        exhausted = LLMCallResult(
            ok=False, error="reasoning_exhausted_tokens", finish_reason="length"
        )
        backend = _ScriptedBackend(
            replies=[
                exhausted,
                {
                    "upsert_history": [
                        {"subject": "INV-AAA111", "disposition": "no_impact", "reason": "r1"}
                    ]
                },
                {
                    "upsert_history": [
                        {"subject": "INV-BBB222", "disposition": "no_impact", "reason": "r2"}
                    ]
                },
            ]
        )
        client = BatchModelClient(backend=backend, system_prompt="sys")
        mqc_bad = {
            "ok": False,
            "blockingCount": 2,
            "repairFindings": [
                {
                    "check": "knowledge",
                    "code": "knowledge-item-open",
                    "itemId": "item-1",
                    "reason": "INV-AAA111 needs history row.",
                },
                {
                    "check": "knowledge",
                    "code": "knowledge-item-open",
                    "itemId": "item-2",
                    "reason": "INV-BBB222 needs history row.",
                },
            ],
        }
        mqc_ok = {"ok": True, "blockingCount": 0, "qualityChecklistStatus": "ready-for-closeout"}
        bridge = _StubBridge(
            memory_root=cfg.memory_root,
            code_root=cfg.code_root,
            write_replies=[{"ok": True, "state": "written"}, {"ok": True, "state": "written"}],
            mqc_replies=[mqc_bad, mqc_ok],
        )
        draft, prov = HandoffDraft(), ProvenanceLedger()
        ctx = stage3_publish.Stage3Inputs(
            cfg=cfg,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(InProcessARBridge, bridge),
            client=client,
            draft=draft,
            provenance=prov,
            result=stage3_publish.Stage3Result(),
        )
        stage3_mqc._run_mqc_gate(ctx)
        self.assertEqual(client.telemetry.batch_halvings, 1)
        write_calls = [c for c in bridge.calls if c[0] == "write_handoff"]
        self.assertEqual(len(write_calls), 2)
        self.assertEqual([h["subject"] for h in draft.history], ["INV-AAA111", "INV-BBB222"])
        self.assertEqual(
            [r.slice_key for r in backend.requests],
            [
                "stage3_mqc_repair:r1_b1_of_1",
                "stage3_mqc_repair:r1_b1_of_1_a",
                "stage3_mqc_repair:r1_b1_of_1_b",
            ],
        )

    def _assert_logged_ids_and_strip_roots(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        client = BatchModelClient(
            backend=_ScriptedBackend([]),
            system_prompt="sys",
            strip_roots=("/extra/root", str(cfg.code_root)),
        )
        client.calls.extend(
            [
                CallRecord("call-0001", "p", "s1", "sha1", {}, ok=False, error="overflow"),
                CallRecord("call-0002", "p", "s2", "sha2", {}, ok=True),
            ]
        )
        ctx = stage3_publish.Stage3Inputs(
            cfg=cfg,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(Any, object()),
            client=client,
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
            result=stage3_publish.Stage3Result(),
            prior_logged_call_ids=frozenset({"call-0000"}),
        )
        self.assertEqual(ctx.logged_ids, {"call-0000", "call-0002"})
        self.assertEqual(
            ctx.strip_roots,
            ("/extra/root", str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir)),
        )

    def _assert_typed_validation_problems(self) -> None:
        typed_only = {
            "validationProblems": [
                {
                    "code": "developer_raise_forbidden",
                    "where_section": "history",
                    "where_index": 2,
                    "where_field": "disposition",
                    "target_id": "INV-999999",
                    "observed_kind": "str",
                    "message": "opaque wording without subject token",
                    "where": "history[2]",
                }
            ]
        }
        extracted_only = stage3_rejudge._extract_reply_problems(typed_only)
        self.assertEqual(extracted_only, typed_only["validationProblems"])

        combined = {
            "validationProblems": [
                {
                    "code": "handoff-validation-problem",
                    "where_section": "entries",
                    "where_index": 1,
                    "where_field": "target",
                    "target_id": "ENT-1",
                    "observed_kind": "dict",
                    "message": "opaque wording",
                },
                {
                    "code": "handoff-validation-problem",
                    "where_section": "entries",
                    "where_index": 2,
                    "where_field": "target",
                    "target_id": "ENT-2",
                    "observed_kind": "str",
                    "message": "opaque wording",
                },
                {
                    "code": "R10",
                    "where_section": "history",
                    "where_field": "disposition",
                    "target_id": "knowledge/history/L1.json",
                    "message": "viol msg",
                },
            ],
            "problems": [
                {"where": "entries[1] (ENT-1)", "message": "opaque wording"},
                {"where": "entries[2] (ENT-2)", "message": "opaque wording"},
                {"where": "history[3]", "message": "extra legacy problem"},
            ],
            "violations": [
                {
                    "rule": "R10",
                    "path": "knowledge/history/L1.json",
                    "field": "disposition",
                    "message": "viol msg",
                }
            ],
        }
        extracted = stage3_rejudge._extract_reply_problems(combined)
        self.assertEqual(len(extracted), 4)
        self.assertEqual(extracted[0]["target_id"], "ENT-1")
        self.assertEqual(extracted[0]["observed_kind"], "dict")
        self.assertEqual(extracted[1]["target_id"], "ENT-2")
        self.assertEqual(extracted[2]["code"], "R10")
        self.assertEqual(extracted[3], {"where": "history[3]", "message": "extra legacy problem"})
