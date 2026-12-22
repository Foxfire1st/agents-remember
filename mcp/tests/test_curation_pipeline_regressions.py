"""Unit tests for cross-stage pipeline invariants, quote checks, and handoff normalization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import draft as draft_mod
from agents_remember.application.curation_pipeline import orchestrator
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import (
    BatchExecutionConfig,
    BatchModelClient,
    CallRecord,
    execute_batched_items,
    validate_quote_grounding,
)
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import (
    HANDOFF_RECORD_KEYS,
    HANDOFF_ROW_KEYS,
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    detect_unauthorized_disposition_flips,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import (
    STANDS_ON_LINK_SHAPES_NOTE,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.closure import (
    normalize_history_row_for_handoff,
    normalize_record_for_handoff,
    sanitize_dependent_record,
    strip_writer_owned_fields,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
    normalize_invariant_effect,
)
from agents_remember.application.curation_pipeline.stage3 import coherence as stage3_coherence
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs, run_stage3
from agents_remember.application.curation_pipeline.stage3.rejudge import Stage3Result
from agents_remember.application.knowledge_writer import handoff as ar_handoff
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


def test_core_pipeline_invariants_and_strict_contracts(tmp_path: Path) -> None:
    # strip_writer_owned_fields strips canonical WRITER_OWNED_FIELDS from fields;
    # normalize_record_for_handoff restricts top-level keys to HANDOFF_RECORD_KEYS.
    raw = {
        "kind": "invariant",
        "id": "INV-1",
        "schema": "x",
        "origin": {},
        "revision": 3,
        "writer": "w",
        "fields": {"id": "bad", "revision": 9, "writer": "bad", "statement": "kept"},
    }
    stripped = normalize_record_for_handoff(strip_writer_owned_fields(raw))
    assert stripped["id"] == "INV-1" and "revision" not in stripped and "origin" not in stripped
    assert stripped["fields"] == {"statement": "kept"}

    # Missing baseCommit or bad git ref fails closed with HarnessAbort.
    with pytest.raises(HarnessAbort) as empty_exc:
        stage0_prep.capture_file_diffs(tmp_path, "")
    assert empty_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    with pytest.raises(HarnessAbort) as bad_git_exc:
        stage0_prep.capture_file_diffs(tmp_path, "deadbeef")
    assert bad_git_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT

    # HandoffDraft.upsert_history blocks silent disposition flips.
    draft = HandoffDraft(history=[{"subject": "INV-1", "disposition": "moved"}])
    with pytest.raises(ValueError, match="unauthorized flip"):
        draft.upsert_history({"subject": "INV-1", "disposition": "changed"})

    # Quote grounding rejects diff headers and non-contiguous fragmented lines.
    diff_with_headers = (
        "diff --git a/src/a.py b/src/a.py\n"
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -1,2 +1,2 @@\n"
        "+def alpha_fn():\n"
        "+    return 1\n"
        "@@ -40,2 +40,2 @@\n"
        "+def omega_fn():\n"
        "+    return 2\n"
    )
    assert not validate_quote_grounding("+++ b/src/a.py", diff_with_headers)
    assert not validate_quote_grounding("@@ -1,2 +1,2 @@", diff_with_headers)
    assert not validate_quote_grounding("def alpha_fn():\ndef omega_fn():", diff_with_headers)
    assert validate_quote_grounding("def alpha_fn():\n    return 1", diff_with_headers)

    # Canonical InvariantRow effect rules (deleted keeps/defaults retire; extended strips).
    del_row: dict[str, Any] = {"subject": "INV-1", "disposition": "deleted"}
    normalize_invariant_effect(del_row, "deleted")
    assert del_row["effect"] == "retire"
    ext_row: dict[str, Any] = {"subject": "INV-1", "disposition": "extended", "effect": "clarify"}
    normalize_invariant_effect(ext_row, "extended")
    assert "effect" not in ext_row

    # stands_on_patch removes fields.stands_on (mutual exclusion).
    dep = sanitize_dependent_record(
        {
            "fields": {
                "stands_on": [{"kind": "file", "path": "a.py"}],
                "stands_on_patch": {"keep_unchanged": True, "add": []},
            }
        },
        "DPD-9",
        "docs/x.md",
        leaf_id="261210-GCP-L3",
    )
    assert "stands_on" not in dep["fields"] and "stands_on_patch" in dep["fields"]

    # Per-batch shared_prefix=None fallback when batch overflows with shared_prefix.
    backend = _ScriptedBackend(replies=[{"items": [{"id": "A", "ok": True}]}], budget=3_000)
    client = BatchModelClient(
        backend=backend, system_prompt="sys", shared_prefix="big shared prefix " * 700
    )
    res = execute_batched_items(
        client,
        [{"id": "A", "body": "compact item"}],
        BatchExecutionConfig(
            phase="fallback_test",
            build_prompt=lambda b: json.dumps(list(b)),
            build_prompt_without_shared=lambda b: json.dumps(list(b)),
            est_output_per_item=400,
            use_shared_prefix=True,
        ),
    )
    assert res[0][1]["id"] == "A" and backend.requests[0].shared_prefix == ""


def test_batching_stage2_and_stage3_validation_invariants(tmp_path: Path) -> None:
    """Verify quote checking, rejudgment commit, subject locking, and effect re-ask invariants."""
    per_file = {
        "a.py": "diff --git a/a.py b/a.py\nindex 1234567..89abcdef 100644\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,3 +1,3 @@\n+import os\n+--- section header\n+index = compute_val()\n",
        "b.py": "@@ -1,1 +1,1 @@\n+beta_line = 2\n",
    }
    assert not validate_quote_grounding("import", per_file, is_diff=True)
    assert not validate_quote_grounding(
        "index = compute_val()\nbeta_line = 2", per_file, is_diff=True
    )
    assert not validate_quote_grounding("index 1234567..89abcdef 100644", per_file, is_diff=True)
    assert validate_quote_grounding("--- section header", per_file, is_diff=True)
    assert validate_quote_grounding("index = compute_val()", per_file, is_diff=True)

    # Rejudged records included in MQC incremental commit set alongside rejudged history row.
    cfg = _make_cfg(tmp_path)
    cands_file = tmp_path / "cands.json"
    cands_file.write_text(json.dumps({"candidates": []}), encoding="utf-8")
    mqc_backend = _ScriptedBackend(
        replies=[
            {"request_fresh_rejudgment_subjects": [{"subject": "INV-2", "trigger": "mqc"}]},
            {
                "items": [
                    {
                        "id": "INV-2",
                        "disposition": "changed",
                        "diff_quote": "return val >= 2",
                        "record_quote": 'Must hold "strict"\nbound',
                        "reasoning": "Tightened bound",
                        "records": [
                            {
                                "key": "inv-2",
                                "kind": "invariant",
                                "id": "INV-2",
                                "fields": {"statement": "Must hold strict bound >= 2."},
                            }
                        ],
                        "history_row": {
                            "subject": "INV-2",
                            "disposition": "changed",
                            "effect": "strengthen",
                            "reason": "Tightened bound",
                        },
                    }
                ]
            },
        ]
    )
    written_payloads: list[dict[str, Any]] = []

    class _CapBridge(_StubBridge):
        def write_handoff(self, path: Path, *, commit: bool = False) -> dict[str, Any]:
            if commit:
                written_payloads.append(json.loads(path.read_text(encoding="utf-8")))
            return super().write_handoff(path, commit=commit)

    bridge = _CapBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        write_replies=[
            {"ok": True, "state": "planned"},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
        mqc_replies=[
            {"blockingCount": 1, "repairFindings": [{"code": "R1", "reason": "needs change"}]},
            {"blockingCount": 0, "ok": True, "qualityChecklistStatus": "ready-for-closeout"},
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
    client = BatchModelClient(backend=mqc_backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            history_rows=[{"subject": "INV-2", "disposition": "moved", "covers": [{"id": "RLZ-2"}]}]
        ),
        CallOrigin("call-0000", "stage2a_invariants", "sha"),
    )
    client.calls.append(_ok_call("call-0000"))
    run_stage3(
        Stage3Inputs(
            cfg,
            _make_stage0(file_diffs={"pkg/g.py": "+    return val >= 2\n"}),
            Stage1Result(),
            Stage2Result(
                invariant_outcomes={"INV-2": {"disposition": "moved"}},
                stored_base_by_id={
                    "INV-2": {"id": "INV-2", "statement": 'Must hold "strict"\nbound'}
                },
            ),
            cast(InProcessARBridge, bridge),
            client,
            draft,
            prov,
        )
    )
    inc_commit = written_payloads[-1]
    assert any(r.get("id") == "INV-2" for r in inc_commit["records"])
    assert any(
        h.get("subject") == "INV-2"
        and h.get("disposition") == "changed"
        and h.get("covers") == [{"id": "RLZ-2"}]
        for h in inc_commit["history"]
    )

    # Within-pass same-subject strongest-verdict merge + union covers/quotes; cross-round raises.
    m_draft = HandoffDraft()
    m_draft.upsert_history(
        {
            "subject": "INV-3",
            "disposition": "extended",
            "covers": [{"id": "RLZ-A"}],
            "quotes": ["q1"],
            "reason": "file a",
        },
        merge_same_pass=True,
    )
    m_draft.upsert_history(
        {
            "subject": "INV-3",
            "disposition": "changed",
            "effect": "strengthen",
            "covers": [{"id": "RLZ-B"}],
            "quotes": ["q2"],
            "reason": "file b",
        },
        merge_same_pass=True,
    )
    assert m_draft.history[0]["disposition"] == "changed"
    assert m_draft.history[0]["covers"] == [{"id": "RLZ-A"}, {"id": "RLZ-B"}]
    assert m_draft.history[0]["quotes"] == ["q1", "q2"]
    with pytest.raises(ValueError, match="unauthorized flip"):
        m_draft.upsert_history({"subject": "INV-3", "disposition": "moved"})

    # Family validator refuses blank subject, mismatched row disposition, and foreign subject.
    assert stage2_relations._validate_family_reply({"id": ""}, {"disposition": "no_impact"})
    assert "no_impact_forbids_records" in (
        stage2_relations._validate_family_reply(
            {"id": "FAM-1", "required_members": ["INV-1"]},
            {
                "disposition": "no_impact",
                "records": [{"id": "FAM-1", "kind": "family", "fields": None}],
                "history_row": {
                    "subject": "FAM-1",
                    "disposition": "no_impact",
                    "examined": ["INV-1"],
                    "reason": "ok",
                },
            },
        )
        or ""
    )
    assert stage2_relations._validate_family_reply(
        {"id": "FAM-1"},
        {"disposition": "no_impact", "history_row": {"disposition": "changed"}},
    )
    assert stage2_relations._validate_family_reply(
        {"id": "FAM-1"},
        {
            "disposition": "no_impact",
            "history_row": {"subject": "FAM-OTHER", "disposition": "no_impact"},
        },
    )

    # MQC: passed gate or empty repairFindings yields [] open items.
    passed_mqc = {
        "knowledgeGate": {"state": "pass", "openItemCount": 0},
        "knowledgeWorklist": {
            "items": [{"id": "w1", "kind": "touched_invariant", "subject": "INV-1"}]
        },
    }
    assert stage3_mqc.extract_open_worklist_items(passed_mqc) == []
    empty_repair_mqc = {
        "repairFindings": [],
        "knowledgeWorklist": {
            "items": [{"id": "w1", "kind": "touched_invariant", "subject": "INV-1"}]
        },
    }
    assert stage3_mqc.extract_open_worklist_items(empty_repair_mqc) == []

    # Unified deferred/skip predicate and re-ask on missing changed effect.
    assert stage2_relations._validate_dependent_reply(
        {"id": "DPD-ED", "deferred": True, "document_edited": True},
        {"action": "skip_deferred_unedited"},
    )
    assert stage2_relations._validate_dependent_reply(
        {"id": "DPD-BLK", "deferred": True, "document_edited": False},
        {"action": "confirm"},
    )
    assert stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-1",
            "disposition": "changed",
            "diff_quote": "return x >= 1",
            "record_quote": "positive input",
            "history_row": {"subject": "INV-1", "disposition": "changed", "reason": "x"},
        },
        ("Requires positive input", {"a.py": "+return x >= 1\n"}, []),
        check_quotes=True,
    )
    row_no_eff: dict[str, Any] = {"subject": "INV-1", "disposition": "changed"}
    normalize_invariant_effect(row_no_eff, "changed")
    assert "effect" not in row_no_eff


def test_handoff_record_row_key_and_target_list_guards() -> None:
    """Verify 1-based _select_affected, key equality, strict key filtering, and prompt shapes."""
    draft = HandoffDraft(
        entries=[{"id": "e1"}, {"id": "e2", "invariant_id": "INV-X"}],
        records=[{"key": "r1", "id": "R-1"}, {"key": "r2", "id": "R-2"}],
        history=[
            {"subject": "INV-1", "disposition": "moved"},
            {"subject": "FAM-1", "disposition": "no_impact"},
        ],
    )
    affected = stage3_mqc._select_affected(
        draft,
        [
            {"where": "entries[2] (INV-X)", "message": "bad scope"},
            {"where": "records[2].keep", "message": "unsupported keep"},
            {"where": "history[1]", "message": "extra key"},
            {"where": "other", "message": "mentions FAM-1 only in prose"},
        ],
    )
    assert [e["id"] for e in affected["entries"]] == ["e2"]
    assert [r["key"] for r in affected["records"]] == ["r2"]
    assert [h["subject"] for h in affected["history"]] == ["INV-1"]
    affected_typed = stage3_mqc._select_affected(
        draft,
        [{"where": "other", "target_id": "FAM-1", "message": "typed target"}],
    )
    assert [h["subject"] for h in affected_typed["history"]] == ["FAM-1"]

    assert HANDOFF_RECORD_KEYS == ar_handoff._RECORD_KEYS
    assert HANDOFF_ROW_KEYS == ar_handoff._ROW_KEYS
    dec = normalize_record_for_handoff(
        {
            "kind": "decision",
            "id": "DEC-1",
            "keep": ["title"],
            "disposition": "changed",
            "notes": "n",
        }
    )
    assert dec["key"] == "DEC-1"
    assert set(dec) <= HANDOFF_RECORD_KEYS
    assert "keep" not in dec and "notes" not in dec and "disposition" not in dec

    hrow = normalize_history_row_for_handoff(
        {
            "subject": "INV-1",
            "disposition": "changed",
            "reason": "tightened check",
            "id": "bad-id",
            "kind": "invariant",
            "keep": ["title"],
            "invariant_id": "INV-1",
        }
    )
    assert hrow["reason"] == "tightened check"
    assert set(hrow) <= HANDOFF_ROW_KEYS
    assert all(k not in hrow for k in ("id", "kind", "keep", "invariant_id"))

    assert normalize_record_for_handoff({"kind": "decision", "slug": "gate"})["key"] == "gate"
    assert (
        normalize_record_for_handoff({"kind": "dependent", "fields": {"document": "docs/a.md"}})[
            "key"
        ]
        == "dependent-docs-a-md"
    )
    assert normalize_record_for_handoff({"kind": "term"}, index_hint=3)["key"] == "term-3"

    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    unexp_prompt = build_stage2a_knowledge_prompt("unexplained_hunks", [{"id": "hunk:a"}], pctx)
    assert '"target":[{' in unexp_prompt and '"proofs":[{"test":' in unexp_prompt
    dep_prompt = build_stage2b_prompt("dependents", [{"id": "DPD-1"}], pctx)
    assert STANDS_ON_LINK_SHAPES_NOTE in dep_prompt


def test_flip_ban_baseline_precedence_and_post_alignment(tmp_path: Path) -> None:
    # 1. baseline_dispositions takes precedence over mutated before on subsequent rounds.
    flips = detect_unauthorized_disposition_flips(
        before={"history": [{"subject": "INV-1", "disposition": "extended"}]},
        candidate={"history": [{"subject": "INV-1", "disposition": "extended"}]},
        baseline_dispositions={"INV-1": "no_impact"},
    )
    assert flips == [("INV-1", "no_impact", "extended")]

    # 2. Post-patch _run_prewrite_alignments(enforce_flip_ban=True) never silently flips dispositions.
    cfg = _make_cfg(tmp_path)
    fam_dir = cfg.memory_root / "knowledge" / "families"
    fam_dir.mkdir(parents=True, exist_ok=True)
    (fam_dir / "FAM-1-grp.json").write_text(
        json.dumps(
            {
                "id": "FAM-1",
                "title": "Group",
                "guarantee": "Holds",
                "members": ["INV-1"],
                "routes": ["pkg_a"],
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    draft = HandoffDraft(
        entries=[
            {
                "id": "e1",
                "invariant_id": "INV-1",
                "target": [{"path": "pkg_b/mod.py"}],
                "statement": "Attached",
            }
        ],
        history=[
            {"subject": "INV-1", "disposition": "no_impact", "reason": "Unchanged."},
            {"subject": "FAM-1", "disposition": "no_impact", "examined": ["INV-1"], "reason": "Ok"},
        ],
    )
    prov = ProvenanceLedger(
        items=[
            ProvenanceItem("entry", "e1", "call-0001", "stage2a_invariants", "sha0"),
            ProvenanceItem("history", "INV-1", "call-0001", "stage2a_invariants", "sha0"),
            ProvenanceItem("history", "FAM-1", "call-0001", "stage2b_families", "sha0"),
        ]
    )
    prov.snapshot_baseline_dispositions(draft.to_strict_dict())
    client = BatchModelClient(_ScriptedBackend(replies=[]), system_prompt="sys")
    client.calls.append(CallRecord("call-0001", "stage2a_invariants", "init", "sha0", {}))
    bridge = _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)
    ctx = Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(invariant_outcomes={"INV-1": {"disposition": "no_impact"}}),
        bridge=cast(InProcessARBridge, bridge),
        client=client,
        draft=draft,
        provenance=prov,
        result=Stage3Result(),
    )
    assert stage3_mqc._run_prewrite_alignments(ctx, draft, enforce_flip_ban=True) == []
    by_subj = {h["subject"]: h for h in draft.history}
    assert by_subj["INV-1"]["disposition"] == "no_impact"
    assert by_subj["FAM-1"]["disposition"] == "no_impact"


def test_stage2b_unassigned_invariant_partition_no_family_and_assigned(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "id": "unassigned_invariant:membership:INV-UNAS01",
                    "kind": "unassigned_invariant",
                    "subject": "membership:INV-UNAS01",
                    "facts": {"revision": 1},
                },
                {
                    "id": "unassigned_invariant:membership:INV-UNAS02",
                    "kind": "unassigned_invariant",
                    "subject": "membership:INV-UNAS02",
                    "facts": {"revision": 2},
                },
                {
                    "id": "reached_family:FAM-1",
                    "kind": "reached_family",
                    "subject": "FAM-1",
                    "facts": {"members": ["INV-EXIST1"]},
                },
            ]
        },
        "familyCatalog": {
            "FAM-1": {
                "id": "FAM-1",
                "title": "Existing Family",
                "guarantee": "Shared guarantee",
                "members": ["INV-EXIST1"],
            }
        },
    }
    backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "FAM-1",
                        "disposition": "no_impact",
                        "history_row": {
                            "subject": "FAM-1",
                            "disposition": "no_impact",
                            "examined": ["INV-EXIST1"],
                            "reason": "Family unchanged.",
                        },
                    },
                    {
                        "id": "membership:INV-UNAS01",
                        "disposition": "no_family",
                        "history_row": {
                            "subject": "membership:INV-UNAS01",
                            "disposition": "no_family",
                            "considered": ["FAM-1"],
                            "reason": "Distinct mechanism from FAM-1.",
                        },
                    },
                    {
                        "id": "membership:INV-UNAS02",
                        "disposition": "assigned",
                        "history_row": None,
                        "records": [
                            {
                                "key": "FAM-1",
                                "kind": "family",
                                "id": "FAM-1",
                                "fields": {"members": ["INV-EXIST1", "INV-UNAS02"]},
                            }
                        ],
                    },
                ]
            }
        ]
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/03.json")
    stage2_relations.run_stage2b(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=bundle),
            bundle,
            BatchModelClient(backend, system_prompt="sys"),
            draft,
            prov,
        ),
        Stage2Result(),
        pctx,
        exec_stage2_batch,
    )
    by_subj = {h["subject"]: h for h in draft.history}
    assert "membership:INV-UNAS01" in by_subj
    assert by_subj["membership:INV-UNAS01"]["disposition"] == "no_family"
    assert "membership:INV-UNAS02" not in by_subj
    assert any(
        r.get("id") == "FAM-1" and "INV-UNAS02" in (r.get("fields", {}).get("members") or ())
        for r in draft.records
    )


def test_stage2_unexplained_no_invariant_file_subject_same_file_keep_nested_patch_and_reask_sanitize(
    tmp_path: Path,
) -> None:
    # 1. no_invariant rejects stray entries/records.
    err_e = stage2_knowledge._validate_unexplained(
        {"id": "hunk:abc"},
        {"decision": "no_invariant", "entries": [{"id": "e1"}]},
        frozenset(),
    )
    assert err_e is not None and "stray_payload_on_no_invariant" in err_e
    err_r = stage2_knowledge._validate_unexplained(
        {"id": "hunk:abc"},
        {"decision": "no_invariant", "records": [{"key": "r1"}]},
        frozenset(),
    )
    assert err_r is not None and "stray_payload_on_no_invariant" in err_r
    # 2. file: subjects are validated identically to hunk: subjects.
    err_file = stage2_knowledge._validate_unexplained(
        {"id": "file:src/app.py"},
        {
            "decision": "author",
            "entries": [],
            "history_rows": [{"subject": "file:src/app.py", "disposition": "extended"}],
        },
        frozenset(),
    )
    assert err_file is not None and "invalid_author_shape" in err_file

    cfg = _make_cfg(tmp_path)
    stage0 = _make_stage0(
        file_diffs={"src/app.py": "@@ -1,1 +1,2 @@\n+def guard_check(): return True\n"}
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    s2res = Stage2Result(
        stored_base_by_id={
            "INV-1": {"id": "INV-1", "title": "Guard", "statement": "Guard check must hold."}
        }
    )
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/03.json")
    alloc = stage2_dtos.LocalHandleAllocator(run_tag="s2a")
    u_bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "unexplained_file",
                    "subject": "file:src/app.py",
                    "facts": {"path": "src/app.py"},
                }
            ]
        }
    }
    u_be = _ScriptedBackend(
        replies=[
            {"items": [{"id": "file:src/app.py", "decision": "no_invariant", "reason": "Routine."}]}
        ]
    )
    stage2_knowledge._run_unexplained(
        Stage2Inputs(
            cfg, stage0, u_bundle, BatchModelClient(u_be, system_prompt="sys"), draft, prov
        ),
        s2res,
        pctx,
        alloc,
    )
    assert draft.entries == [] and draft.records == []
    assert any(
        h["subject"] == "file:src/app.py" and h["disposition"] == "no_invariant"
        for h in draft.history
    )

    # 3. Same-file extended entries receive _norm_keep.
    sf_be = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "src/app.py::INV-1",
                        "verdict": "extended",
                        "diff_quote": "def guard_check(): return True",
                        "record_quote": "Guard check must hold.",
                        "entries": [
                            {
                                "id": "sf-e1",
                                "invariant_id": "INV-1",
                                "keep": ["statement"],
                                "target": [
                                    {
                                        "path": "src/app.py",
                                        "locator": {"kind": "file"},
                                        "rationale": "Guards entry",
                                    }
                                ],
                            }
                        ],
                        "history_row": {
                            "subject": "INV-1",
                            "disposition": "extended",
                            "reason": "Guards entry",
                        },
                    }
                ]
            }
        ]
    )
    stage2_knowledge._run_same_file(
        Stage2Inputs(cfg, stage0, {}, BatchModelClient(sf_be, system_prompt="sys"), draft, prov),
        s2res,
        pctx,
        alloc,
        {"src/app.py": [{"id": "INV-1", "title": "Guard", "statement": "Guard check must hold."}]},
    )
    assert any(e.get("keep") == ["statement"] for e in draft.entries)

    # 4. Nested writer-owned fields inside update[].old/new and anchor.anchor are stripped.
    dep_rec = sanitize_dependent_record(
        {
            "key": "DPD-1",
            "kind": "dependent",
            "id": "DPD-1",
            "fields": {
                "stands_on_patch": {
                    "keep_unchanged": True,
                    "add": [
                        {
                            "kind": "anchor",
                            "anchor": {
                                "path": "a.py",
                                "locator": {"kind": "file"},
                                "blob": "B1",
                                "content": "C1",
                            },
                        }
                    ],
                    "update": [
                        {
                            "old": {
                                "kind": "anchor",
                                "anchor": {
                                    "path": "a.py",
                                    "locator": {"kind": "file"},
                                    "blob": "OLD",
                                },
                                "content": "TOP",
                            },
                            "new": {
                                "kind": "anchor",
                                "anchor": {
                                    "path": "b.py",
                                    "locator": {"kind": "file"},
                                    "content": "NEW",
                                },
                                "blob": "TOP2",
                            },
                        }
                    ],
                }
            },
        },
        dependent_id="DPD-1",
        document="docs/a.md",
        leaf_id="L3",
    )
    patch = dep_rec["fields"]["stands_on_patch"]
    assert "blob" not in patch["add"][0]["anchor"] and "content" not in patch["add"][0]["anchor"]
    upd = patch["update"][0]
    assert "content" not in upd["old"] and "blob" not in upd["old"]["anchor"]
    assert "blob" not in upd["new"] and "content" not in upd["new"]["anchor"]

    # 5. Re-ask sanitizes prior_error across temp roots so promptSha256 is deterministic.
    reask_prompts: list[str] = []
    for root in (tmp_path / "root_a", tmp_path / "root_b"):
        b = _ScriptedBackend(
            replies=[
                {"items": [{"id": "X", "ok": False}]},
                {"items": [{"id": "X", "ok": True}]},
            ]
        )
        c = BatchModelClient(b, system_prompt="sys", strip_roots=(str(root),))
        execute_batched_items(
            c,
            [{"id": "X"}],
            BatchExecutionConfig(
                phase="stage2a_test",
                build_prompt=json.dumps,
                est_output_per_item=100,
                validate_item=lambda it, ans, r=root: (
                    None if ans.get("ok") else f"bad path {r}/foo.py"
                ),
            ),
        )
        reask_prompts.append(b.requests[1].user_prompt)
    assert reask_prompts[0] == reask_prompts[1]
    assert "<root>/foo.py" in reask_prompts[0]


def test_provenance_host_seat_telemetry_finally_isolation_and_resource_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _TelemetryBackend(_ScriptedBackend):
        def __init__(self, *, fail_fp: bool = False) -> None:
            super().__init__(replies=[])
            self._fail_fp = fail_fp

        def __enter__(self) -> _TelemetryBackend:
            return self

        def profile_fingerprint(self) -> dict[str, Any]:
            if self._fail_fp:
                raise RuntimeError("fingerprint boom")
            return super().profile_fingerprint()

        def session_telemetry(self) -> dict[str, int]:
            return {
                "retainedTokens": 12_345,
                "peakRetainedTokens": 99_000,
                "billedTokens": 250_000,
                "seatRotations": 2,
            }

    monkeypatch.setattr(stage0_prep, "capture_file_diffs", lambda _r, _b: ([], {}))
    monkeypatch.setattr(stage0_prep, "leaf_document_ref", lambda _c: "leaf.json")
    for fail_fp in (False, True):
        sub = tmp_path / ("fail_fp" if fail_fp else "ok_fp")
        cfg = _make_cfg(sub)
        cands = sub / "cands.json"
        cands.write_text(json.dumps({"candidates": []}), encoding="utf-8")
        stub = _StubBridge(
            memory_root=cfg.memory_root,
            code_root=cfg.code_root,
            bundle={
                "gitMeta": {"baseCommit": "abc123"},
                "obligations": {"worklistItems": []},
                "cardReferences": [],
            },
            coherence_replies=[
                {
                    "ok": True,
                    "state": "prepared",
                    "preparedBindingDigest": "bind-ok",
                    "candidatesPath": str(cands),
                },
                {"ok": True, "state": "published"},
                {"ok": True, "state": "valid", "closeoutReady": True},
            ],
        )
        monkeypatch.setattr(orchestrator, "InProcessARBridge", lambda _cfg, s=stub: s)
        be = _TelemetryBackend(fail_fp=fail_fp)
        res = orchestrator.run_curation_pipeline(cfg, backend=be)
        assert res.ok is True and be.closed is True
        prov_doc = json.loads(Path(res.provenance_path).read_text(encoding="utf-8"))
        tel = prov_doc["telemetry"]
        assert tel["retainedTokens"] == 12_345
        assert tel["peakRetainedTokens"] == 99_000
        assert tel["billedTokens"] == 250_000
        assert tel["seatRotations"] == 2
        assert tel["hostSeat"]["billedTokens"] == 250_000
        if fail_fp:
            assert "fingerprint boom" in prov_doc["profileFingerprint"]["error"]

    # 2. _changed_memory_files parses porcelain -z renames cleanly and fails on non-zero exit.
    mem_git = tmp_path / "mem_git"
    mem_git.mkdir()
    (mem_git / ".git").mkdir()

    class _Proc:
        def __init__(self, rc: int, out: bytes, err: bytes = b"") -> None:
            self.returncode, self.stdout, self.stderr = rc, out, err

    monkeypatch.setattr(
        draft_mod,
        "git_run",
        lambda *a, **k: _Proc(
            0, b"R  onboarding/new.md\x00onboarding/old.md\x00 M knowledge/a.json\x00"
        ),
    )
    assert stage3_coherence._changed_memory_files(mem_git) == [
        "knowledge/a.json",
        "onboarding/new.md",
    ]
    monkeypatch.setattr(
        draft_mod,
        "git_run",
        lambda *a, **k: _Proc(128, b"", b"fatal: corrupt index"),
    )
    with pytest.raises(HarnessAbort) as exc:
        stage3_coherence._changed_memory_files(mem_git)
    assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
