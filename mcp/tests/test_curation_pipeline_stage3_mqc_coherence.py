"""Unit tests for Stage 3 MQC incremental repair, because validation, batching, and coherence."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agents_remember.application.curation_pipeline import (
    stage0_prep,
    stage1_cards,
    stage2_knowledge,
    stage2_relations,
    stage3_publish,
)
from agents_remember.application.curation_pipeline.alignments import (
    validate_history_because,
)
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
    extract_structured_mqc_findings,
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
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.prompts import (
    BECAUSE_FIELD_NOTE,
    REQUIREMENT_REFERENCE_FIELDS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_stage3_coherence_prompt,
    build_stage3_repair_prompt,
)
from agents_remember.application.curation_pipeline.stage1_cards import (
    Stage1Result,
)
from agents_remember.application.curation_pipeline.stage2_knowledge import (
    Stage2Result,
)
from agents_remember.application.curation_pipeline.stage3_publish import (
    Stage3Inputs,
    run_stage3,
)
from agents_remember.models.knowledge_files.shapes import (
    RequirementReference,
)
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def test_stage3_mqc_incremental_repair_r80_7_and_coherence_publish_repair(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    ov = cfg.memory_root / "onboarding" / "overview.md"
    ov.parent.mkdir(parents=True, exist_ok=True)
    ov.write_text("# Overview\n\n## A\n\n- Note [1]\n\n## B\n\nBody.\n", encoding="utf-8")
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
                    {"subject": "INV-1", "disposition": "changed", "reason": "repaired"}
                ]
            },
            # MQC incremental repair patch
            {
                "upsert_entries": [{"id": "e-mqc", "kind": "clause", "invariant_id": "INV-1"}],
                "upsert_records": [{"key": "r-mqc", "kind": "invariant", "id": "INV-1"}],
                "upsert_history": [
                    {"subject": "INV-1", "disposition": "changed", "reason": "mqc fixed"}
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
            {"ok": True, "state": "dry_run"},
            {"ok": False, "problems": [{"where": "history[1]", "message": "INV-1 needs reason"}]},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[
            {
                "ok": False,
                "blockingCount": 1,
                "repairFindings": [
                    {"check": "overview", "document": "onboarding/overview.md", "reason": "R80.7"}
                ],
            },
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
            history_rows=[{"subject": "INV-1", "disposition": "changed", "reason": "init"}]
        ),
        CallOrigin("call-0000", "stage2a_invariants", "sha"),
    )
    client.calls.append(
        type(
            "_C", (), {"call_id": "call-0000", "to_document": lambda self: {"callId": "call-0000"}}
        )()
    )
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
    assert "NEVER emit `upsert_records` for `touched_record`" in prompt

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
            # Round 1: malformed patch places history key 'disposition' inside upsert_records.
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
            # Round 2: fixes cleanly via upsert_history after seeing previous_write_refusals.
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
    # Round 1 bad upsert_records must NEVER have mutated draft.records!
    assert draft.records == []
    assert any(h.get("subject") == "DEC-FC437Q" for h in draft.history)
    # Round 2 prompt MUST include previous_write_refusals pointing at upsert_records[1].
    assert len(backend.requests) == 2
    assert "previous_write_refusals" in backend.requests[1].user_prompt
    assert "history-only key(s)" in backend.requests[1].user_prompt
    assert "DEC-FC437Q" in backend.requests[1].user_prompt


def test_transactional_mqc_commit_and_hunk_no_invariant_guard(tmp_path: Path) -> None:
    """Copy-and-promote transactional MQC commit and hunk:/file: no_invariant pre-check."""
    # pre-mutation check rejects hunk:* and file:* with disposition != 'no_invariant'.
    for bad_subj in ("hunk:sha256:b6301c30", "file:mcp/a.py@abc"):
        errs = stage3_publish._check_patch_record_keys(
            {
                "upsert_history": [
                    {"subject": bad_subj, "disposition": "no_impact", "reason": "wrong"}
                ]
            }
        )
        assert len(errs) == 1 and "no_invariant" in errs[0]["message"]
    assert (
        stage3_publish._check_patch_record_keys(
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
    assert 'disposition: "no_invariant"' in prompt and "file:*" in prompt

    # refused Round 1 commit leaves ctx.draft & baseline_dispositions untouched,
    # allowing Round 2 to submit the corrected disposition and commit cleanly!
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

        def route_index_refresh(self) -> dict[str, Any]:
            return {"ok": True}

    class _DummyBackend:
        profile_name = "stub"
        default_max_tokens = 16_384
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 200_000

    client = BatchModelClient(backend=cast(Any, _DummyBackend()), system_prompt="sys")
    client.calls.append(
        CallRecord(
            call_id="call-r1",
            phase="stage3_mqc_repair",
            slice_label="r1",
            prompt_sha256="sha1",
            parsed_json={},
            raw_text="{}",
            reasoning_text="",
            prompt_tokens=10,
            completion_tokens=10,
            cached_tokens=0,
            elapsed_seconds=0.1,
            shared_prefix_used=False,
            retries_used=0,
        )
    )
    client.calls.append(
        CallRecord(
            call_id="call-r2",
            phase="stage3_mqc_repair",
            slice_label="r2",
            prompt_sha256="sha2",
            parsed_json={},
            raw_text="{}",
            reasoning_text="",
            prompt_tokens=10,
            completion_tokens=10,
            cached_tokens=0,
            elapsed_seconds=0.1,
            shared_prefix_used=False,
            retries_used=0,
        )
    )
    bridge = _TxBridge()
    prov = ProvenanceLedger()
    draft = HandoffDraft()
    ctx = stage3_publish._Stage3Context(
        cfg=cfg,
        stage0=s0,
        stage1=stage1_cards.Stage1Result(),
        stage2=stage2_knowledge.Stage2Result(),
        bridge=cast(Any, bridge),
        client=client,
        draft=draft,
        provenance=prov,
        result=stage3_publish.Stage3Result(handoff_path=out_dir / "handoff.json"),
    )
    # Round 1 writes onboarding:a with 'updated' -> simulated write refusal.
    r1_probs = stage3_publish._stage_and_commit_mqc_patch(
        ctx,
        {
            "upsert_history": [
                {"subject": "onboarding:a.py", "disposition": "updated", "reason": "r1"}
            ]
        },
        CallOrigin("call-r1", "stage3_mqc_repair", "sha1"),
        [],
        1,
    )
    assert len(r1_probs) == 1
    assert draft.history == []
    assert "onboarding:a.py" not in prov.baseline_dispositions
    assert any(a["kind"] == "mqc_incremental_write_refused" for a in prov.deterministic_alignments)

    # Round 2 submits corrected disposition 'no_impact' -> NOT blocked as flip, commits & promotes!
    r2_probs = stage3_publish._stage_and_commit_mqc_patch(
        ctx,
        {
            "upsert_history": [
                {"subject": "onboarding:a.py", "disposition": "no_impact", "reason": "r2"}
            ]
        },
        CallOrigin("call-r2", "stage3_mqc_repair", "sha2"),
        [],
        2,
    )
    assert r2_probs == []
    assert len(draft.history) == 1 and draft.history[0]["disposition"] == "no_impact"
    assert prov.baseline_dispositions["onboarding:a.py"] == "no_impact"

    # Now an unauthorized flip on already-committed 'onboarding:a.py' IS refused & surfaced!
    flip_probs = stage3_publish._stage_and_commit_mqc_patch(
        ctx,
        {
            "upsert_history": [
                {"subject": "onboarding:a.py", "disposition": "updated", "reason": "flip"}
            ]
        },
        CallOrigin("call-r2", "stage3_mqc_repair", "sha2"),
        [],
        3,
    )
    assert len(flip_probs) == 1 and "unauthorized disposition flip" in flip_probs[0]["message"]


def test_validate_because_across_stage2_stage3_and_prompt(tmp_path: Path) -> None:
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

    # Direct validator: rejects prose & [] echoing Pydantic error; accepts DEC-* and RequirementReference.
    prose_err = validate_history_because({"because": prose_because}, "INV-9Z6JJ0")
    assert prose_err is not None and "DEC" in prose_err and "RequirementReference" in prose_err
    empty_err = validate_history_because({"because": []}, "INV-9Z6JJ0")
    assert empty_err is not None and "at least 1" in empty_err
    assert validate_history_because({"because": valid_dec}, "INV-9Z6JJ0") is None
    assert validate_history_because({"because": valid_req}, "INV-9Z6JJ0") is None
    assert validate_history_because({}, "INV-9Z6JJ0") is None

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

    # Stage-2A same_file validator.
    cfg = _make_cfg(tmp_path)
    s2_ctx = stage2_knowledge._Stage2AContext(
        cfg=cfg,
        stage0=_make_stage0(),
        bundle={},
        client=cast(Any, object()),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
        result=Stage2Result(),
    )
    sf_err = stage2_knowledge._validate_same_file_reply(
        s2_ctx,
        {"id": "src/a.py::INV-1", "path": "src/a.py", "invariant": {"id": "INV-1"}},
        {
            "verdict": "not_affected",
            "history_row": {
                "subject": "INV-1",
                "disposition": "no_impact",
                "because": prose_because,
            },
        },
        check_quotes=False,
    )
    assert sf_err is not None and "because" in sf_err

    # Stage-2B families forbids because; dependents & generic RecordRow validate via Because.
    fam_err = stage2_relations._validate_family_history_row(
        "FAM-AAAAAA",
        "no_impact",
        {
            "subject": "FAM-AAAAAA",
            "disposition": "no_impact",
            "examined": ["INV-1"],
            "because": valid_dec,
        },
        required_members=["INV-1"],
    )
    assert fam_err is not None and "because" in fam_err

    dep_err = stage2_relations._validate_dependent_reply(
        {"DPD-AAAAAA": {"recordId": "DPD-AAAAAA", "deferred": False}},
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

    gen_err = stage2_relations._validate_generic_record_row(
        {
            "subject": "WKN-HSBTYW",
            "disposition": "no_impact",
            "because": prose_because,
            "reason": "Still open.",
        },
        "WKN-HSBTYW",
    )
    assert gen_err is not None and "because" in gen_err
    assert (
        stage2_relations._validate_generic_record_row(
            {
                "subject": "WKN-HSBTYW",
                "disposition": "no_impact",
                "because": valid_req,
                "reason": "Still open.",
            },
            "WKN-HSBTYW",
        )
        is None
    )

    # Stage-3 repair patch validator catches prose because on INV-* and forbidden because on FAM-*.
    patch_errs = stage3_publish._check_patch_history_rows(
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
    assert any(e.get("subject") == "INV-9Z6JJ0" for e in patch_errs)
    assert any(e.get("subject") == "FAM-AAAAAA" for e in patch_errs)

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
            "path": "knowledge/history/261125-DEP-L15.json",
            "reason": f"unexplained_hunk item {i} (item {iid}) is open: missing onboarding row.",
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
    cfg = _make_cfg(tmp_path)
    client = SimpleNamespace(
        prompt_budget=32000,
        default_max_tokens=16384,
    )
    ctx = stage3_publish._Stage3Context(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(Any, object()),
        client=cast(Any, client),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
        result=stage3_publish.Stage3Result(handoff_path=tmp_path / "handoff.json"),
    )
    batches = stage3_publish._pack_mqc_finding_batches(
        ctx, extracted, 1, {"leaf_id": "261125-DEP-L15"}
    )
    assert len(batches) > 1
    assert sum(len(b) for b in batches) == 330


def test_coherence_validates_evidence_ref_with_ar_resolver(tmp_path: Path) -> None:
    """Strictly re-ask-only coherence validation via AR resolve_curator_evidence_ref (hint only, no substitution)."""
    cfg = _make_cfg(tmp_path)
    ob_file = cfg.memory_root / "onboarding" / "dashboard" / "scripts" / "overview.md"
    ob_file.parent.mkdir(parents=True, exist_ok=True)
    ob_file.write_text("# Scripts overview\n", encoding="utf-8")
    contract = SimpleNamespace(
        code_worktree=cfg.code_root,
        memory_worktree=cfg.memory_root,
        task_root=tmp_path / "task",
    )

    # 1. Missing onboarding/ prefix fails AR resolver with suggestion hint (NO substitution).
    err_hint = stage3_publish._validate_coherence_evidence_ref(
        contract, "memory:dashboard/scripts/overview.md"
    )
    assert err_hint is not None
    assert "existing scoped file" in err_hint
    assert "did you mean memory:onboarding/dashboard/scripts/overview.md?" in err_hint

    # 2. Valid explicit memory:onboarding/<rel> passes AR resolver.
    assert (
        stage3_publish._validate_coherence_evidence_ref(
            contract, "memory:onboarding/dashboard/scripts/overview.md"
        )
        is None
    )

    # 3. Truly nonexistent ref fails with NO suggestion hint.
    err_no_hint = stage3_publish._validate_coherence_evidence_ref(
        contract, "memory:does/not/exist.md"
    )
    assert err_no_hint is not None
    assert "did you mean" not in err_no_hint

    # 4. _judge_one_coherence_batch rejects bad ref, re-asks with verbatim error + hint, accepts fix.
    cand = {
        "sourceFile": "dashboard/scripts/build.ts",
        "onboardingFile": "dashboard/scripts/overview.md",
        "classification": "source_changed",
    }
    prompts_seen: list[str] = []

    class _CoherenceClient:
        def __init__(self) -> None:
            self._replies = [
                {
                    "judgments": [
                        {
                            **cand,
                            "disposition": "reconciled",
                            "rationale": "Overview stays current.",
                            "evidenceRef": "memory:dashboard/scripts/overview.md",
                        }
                    ]
                },
                {
                    "judgments": [
                        {
                            **cand,
                            "disposition": "reconciled",
                            "rationale": "Overview stays current.",
                            "evidenceRef": "memory:onboarding/dashboard/scripts/overview.md",
                        }
                    ]
                },
            ]
            self.calls: list[CallRecord] = []

        def call_json(
            self,
            *,
            phase: str,
            slice_label: str,
            user_prompt: str,
            use_shared_prefix: bool = False,
        ) -> CallRecord:
            del use_shared_prefix
            prompts_seen.append(user_prompt)
            rec = CallRecord(
                f"call-{len(self.calls) + 1:04d}",
                phase,
                slice_label,
                f"sha-{len(self.calls) + 1}",
                self._replies.pop(0),
            )
            self.calls.append(rec)
            return rec

    coh_client = _CoherenceClient()
    ctx = stage3_publish._Stage3Context(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(Any, SimpleNamespace(contract=contract)),
        client=cast(Any, coh_client),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
        result=stage3_publish.Stage3Result(handoff_path=tmp_path / "handoff.json"),
    )
    valid: dict[tuple[str, str, str], dict[str, Any]] = {}
    stage3_publish._judge_one_coherence_batch(
        ctx,
        stage3_publish._CoherenceEnv(changed_mem=[], summaries={}),
        "batch1_of_1",
        [cand],
        valid,
    )
    assert len(coh_client.calls) == 2
    assert coh_client.calls[1].phase == "stage3_coherence_repair"
    assert "memory:onboarding/dashboard/scripts/overview.md" in prompts_seen[1]
    assert "did you mean memory:onboarding/dashboard/scripts/overview.md?" in prompts_seen[1]
    assert valid[stage3_publish._tuple_key(cand)]["evidenceRef"] == (
        "memory:onboarding/dashboard/scripts/overview.md"
    )
    assert not ctx.provenance.deterministic_alignments

    # 5. Prompt clarifies explicit memory:onboarding/<onboardingFile> namespace.
    prompt_text = build_stage3_coherence_prompt([cand], changed_memory_files=[], summaries={})
    assert "memory:onboarding/<onboardingFile>" in prompt_text
