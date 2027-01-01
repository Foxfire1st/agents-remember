"""Unit tests for Stage 3 MQC incremental repair, because validation, batching, coherence, and ground-truth."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    CallRecord,
    DualBoundSpec,
    pack_batches,
)
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import (
    BECAUSE_FIELD_NOTE,
    REQUIREMENT_REFERENCE_FIELDS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_stage3_repair_prompt,
    compact_json,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as stage3_coherence
from agents_remember.application.curation_pipeline.stage3 import coherence_truth as stage3_ct
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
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
    assert "row_id_to_subject" in prompt
    assert "NO `patch`" in prompt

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
        mqc_replies=[blocking_mqc, clean_mqc],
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
    assert res.mqc_repair_rounds == 1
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
    for cid, sl in (("call-r1", "r1"), ("call-r2", "r2"), ("call-r3", "r3")):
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

    # Unauthorized remove_history_subjects IS refused while disposition updates proceed cleanly!
    rm_probs = stage3_mqc._stage_and_commit_mqc_patch(
        ctx,
        stage3_mqc._MqcPatchCommit(
            {"remove_history_subjects": ["onboarding:a.py"]},
            CallOrigin("call-r2", "stage3_mqc_repair", "sha2"),
            [],
            3,
        ),
    )
    assert len(rm_probs) == 1 and "unauthorized remove_history_subjects" in str(rm_probs[0])
    upd_probs = stage3_mqc._stage_and_commit_mqc_patch(
        ctx,
        stage3_mqc._MqcPatchCommit(
            {
                "upsert_history": [
                    {"subject": "onboarding:a.py", "disposition": "updated", "reason": "revised"}
                ]
            },
            CallOrigin("call-r3", "stage3_mqc_repair", "sha3"),
            [],
            3,
        ),
    )
    assert upd_probs == []
    assert draft.history[0]["disposition"] == "updated"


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
    """Subtest-packed proofs for coherence ground-truth checks, halving, and Stage 3 logging."""

    def test_coherence_evidence_truth_halving_mqc_and_typed_problems(self) -> None:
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
        self.assertFalse(hasattr(stage3_ct, "detect_coherence_truth_contradictions"))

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
