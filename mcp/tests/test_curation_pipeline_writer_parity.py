"""Unit tests for real leaf_write_report dry-run parity and moved-row alignment invariants."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.draft import (
    HANDOFF_RECORD_KEYS,
    HANDOFF_ROW_KEYS,
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import (
    LEAF_FAMILY_DISPOSITIONS,
    LEAF_INVARIANT_DISPOSITIONS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_system_contract,
)
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.closure import (
    align_unreanchored_moved_rows,
    normalize_history_row_for_handoff,
    normalize_record_for_handoff,
    sync_attached_invariant_covers,
    sync_family_member_routes,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_worklist.leaf import (
    leaf_worklist,
    persist_worklist,
    worklist_path,
)
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.history import (
    FAMILY_DISPOSITIONS,
    INVARIANT_DISPOSITIONS,
    MEMBERSHIP_DISPOSITIONS,
    MOVED_REANCHOR_REQUIREMENT,
    PLANNED_DISPOSITIONS,
    RECONSIDER_DISPOSITIONS,
    CoveredEntry,
    InvariantRow,
    PlannedRef,
)
from agents_remember.models.knowledge_files.history_consolidation import (
    CONSOLIDATION_DISPOSITIONS,
)
from agents_remember.models.knowledge_files.shapes import InvariantAdmission
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
)


def test_real_leaf_write_report_dry_run_all_five_kinds(tmp_path: Path) -> None:
    """Mandatory Stage-3 real-writer dry-run test across all 5 kinds -> 0 problems & 0 violations."""
    code, mem, code_base, mem_base = _real_bundle_fixture(tmp_path)
    origin = {"task": "261210-GCP-L1"}
    (code / "docs").mkdir(exist_ok=True)
    (code / "docs" / "guide.md").write_text(
        "# Guide\n\nGate requires positive input.\n", encoding="utf-8"
    )
    _git_fixture(code, "add", "docs/guide.md")
    _git_fixture(code, "commit", "-q", "-m", "add guide")
    code_base = _git_fixture(code, "rev-parse", "HEAD")
    gate_blob = _git_fixture(code, "rev-parse", f"{code_base}:pkg/gate.py")
    base_tree = _git_fixture(code, "rev-parse", f"{code_base}^{{tree}}")
    gate_trees = CodeTrees.open(code, base_tree, base_tree)
    gate_loc = {"kind": "symbol", "name": "check_gate"}
    gate_res = gate_trees.resolve("pkg/gate.py", gate_loc, gate_blob, gate_blob)
    assert gate_res is not None
    reconsider_link = {
        "relation": "reconsider_on",
        "alternative": 1,
        "target": {
            "path": "pkg/gate.py",
            "locator": gate_loc,
            "blob": gate_blob,
            "content": gate_res.content,
        },
    }

    extra_mem = {
        "knowledge/dependents/DPD-AAAAAA-guide.json": canonical_text(
            {
                "schema": "ar-dependent/v1",
                "id": "DPD-AAAAAA",
                "revision": 1,
                "document": "docs/guide.md",
                "stands_on": [{"kind": "file", "path": "pkg/gate.py", "blob": gate_blob}],
                "confirmed": {
                    "task": "261210-GCP-L1",
                    "role": "curator",
                    "commit": code_base,
                    "statement": "Matches gate.",
                },
                "origin": origin,
            }
        ),
        "knowledge/decisions/DEC-AAAAAA-gate.json": canonical_text(
            {
                "schema": "ar-decision/v1",
                "id": "DEC-AAAAAA",
                "revision": 1,
                "status": "active",
                "context": "How should gate validate x?",
                "links": [reconsider_link],
                "alternatives": [
                    {"option": "positive", "status": "chosen", "reason": "Reject zero/negative."},
                    {
                        "option": "non-negative",
                        "status": "rejected",
                        "reason": "Too loose.",
                        "reconsider_when": "If zero becomes a valid gate input.",
                    },
                ],
                "consequences": ["Callers must pass x > 0."],
                "decider": "architect",
                "supersedes": [],
                "admission": "legacy-unassessed",
                "origin": origin,
            }
        ),
    }
    for rel, content in extra_mem.items():
        dst = mem / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"add dpd and dec\n\nCode-Commit: {code_base}")
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")

    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x >= 1\n\n\ndef extra_note():\n    return 'ok'\n",
        encoding="utf-8",
    )
    coord = tmp_path / "coord"
    task_root = coord / "tasks" / "agents-remember" / "261210_guided-curation-pipeline"
    encl = task_root / "enclosures" / "261210-gcp-l3"
    encl.mkdir(parents=True)
    (task_root / "task.md").write_text("# Task\n", encoding="utf-8")
    contract_path = encl / "series-contract.md"
    contract_path.write_text(
        "---\n"
        "schema: ar-series-contract/v1\n"
        "schemaVersion: 1.0\n"
        "kind: leaf\n"
        "task_id: 261210_GUIDED-CURATION-PIPELINE\n"
        "task_name: 261210_guided-curation-pipeline\n"
        "repo_name: agents-remember\n"
        "workflow_kind: light-task\n"
        "memory_mode: external\n"
        "coordination:\n"
        f"  root: {coord}\n"
        f"  task_root: {task_root}\n"
        f"  series_contract_path: {contract_path}\n"
        f"  task_artifact: {task_root / 'task.md'}\n"
        f"  worktree_group: {tmp_path}\n"
        "  leaf_id: 261210-GCP-L3\n"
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
    contract = load_contract(contract_path)
    wl_path, wl_doc = worklist_path(contract), leaf_worklist(contract)
    assert wl_path is not None and wl_doc is not None
    persist_worklist(wl_path, wl_doc)
    bundle = dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)
    assert bundle.get("state") == "complete", f"incomplete bundle: {bundle}"
    hunk_subj = next(
        (
            str(u.get("rowSubject") or "")
            for u in (bundle.get("unexplainedHunks") or ())
            if isinstance(u, dict) and u.get("rowSubject")
        ),
        "hunk:pkg/gate.py:5",
    )

    raw_records = [
        {
            "kind": "invariant",
            "id": "INV-AAAAAA",
            "keep": ["applicability", "conditions", "exclusions", "supersedes", "admission"],
            "fields": {"statement": "Gate checks require integer x >= 1."},
        },
        {
            "kind": "dependent",
            "id": "DPD-AAAAAA",
            "fields": {
                "document": "docs/guide.md",
                "stands_on_patch": {"keep_unchanged": True},
                "confirmed": {
                    "task": "261210-GCP-L3",
                    "role": "curator",
                    "statement": "Guide still matches positive gate.",
                },
            },
        },
        {
            "kind": "decision",
            "id": "DEC-AAAAAA",
            "keep": ["status"],
            "fields": {
                "status": "active",
                "context": "How should gate validate x?",
                "links": [reconsider_link],
                "alternatives": [
                    {"option": "positive", "status": "chosen", "reason": "Reject x < 1."},
                    {
                        "option": "non-negative",
                        "status": "rejected",
                        "reason": "Too loose.",
                        "reconsider_when": "If zero becomes a valid gate input.",
                    },
                ],
                "consequences": ["Callers must pass x >= 1."],
                "decider": "architect",
                "supersedes": [],
                "admission": "legacy-unassessed",
            },
        },
    ]
    raw_history = [
        {
            "subject": "INV-AAAAAA",
            "disposition": "changed",
            "effect": "strengthen",
            "covers": [{"id": "RLZ-A00001"}],
            "reason": "Tightened check from > 0 to >= 1.",
            "id": "noise-id",
            "kind": "invariant",
        },
        {
            "subject": "FAM-AAAAAA",
            "disposition": "no_impact",
            "examined": ["INV-AAAAAA"],
            "reason": "Family guarantee holds.",
        },
        {
            "subject": "DPD-AAAAAA",
            "disposition": "changed",
            "effect": "clarify",
            "reason": "Confirmed after pkg/gate.py edit.",
        },
        {
            "subject": "DEC-AAAAAA",
            "disposition": "changed",
            "effect": "clarify",
            "reason": "Clarified positive threshold.",
        },
        {
            "subject": "reconsider:DEC-AAAAAA#1",
            "disposition": "still_rejected",
            "reason": "Gate still requires strictly positive input.",
        },
        {
            "subject": hunk_subj,
            "disposition": "no_invariant",
            "reason": "Helper hunk already captured without extra invariant row.",
        },
    ]

    draft, prov = HandoffDraft(), ProvenanceLedger()
    origin_call = CallOrigin("call-0001", "stage2a_invariants", "sha1")
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            entries=[
                {
                    "id": "ent-new",
                    "title": "Extra note helper",
                    "statement": "extra_note always returns the literal string 'ok'.",
                    "scope": {
                        "applicability": "Whenever extra_note() is called.",
                        "conditions": [],
                        "exclusions": [],
                    },
                    "admission": {
                        "criteria": ["prevents_costly_mistake"],
                        "justification": "Callers rely on extra_note returning the literal ok marker.",
                    },
                    "target": [
                        {
                            "path": "pkg/gate.py",
                            "locator": {"kind": "symbol", "name": "extra_note"},
                            "role": "primary-authority",
                            "rationale": "Defines extra_note returning ok.",
                        }
                    ],
                    "proofs": [],
                }
            ],
            records=[
                normalize_record_for_handoff(r, index_hint=i) for i, r in enumerate(raw_records)
            ],
            history_rows=[normalize_history_row_for_handoff(h) for h in raw_history],
        ),
        origin_call,
    )
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            history_rows=[
                {
                    "subject": f"handoff:{draft.entries[0]['id']}",
                    "disposition": "no_family",
                    "considered": ["FAM-AAAAAA"],
                    "reason": "Standalone helper invariant joins no existing family.",
                }
            ]
        ),
        CallOrigin("call-0002", "stage2b_families", "sha2"),
    )
    report = leaf_write_report(
        contract,
        WriteSubmission(
            document=draft.to_strict_dict(),
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=False,
        ),
    )
    assert not isinstance(report, str), f"leaf_write_report refused string: {report}"
    _assert_dry_run_and_writer_parity(contract, draft, report.to_document())


def _assert_dry_run_and_writer_parity(
    contract: Any, draft: HandoffDraft, doc: dict[str, Any]
) -> None:
    """Verify dry-run report, foreign authoring handle rejection, and stored-family closure."""
    assert doc.get("problems") == [], f"writer problems: {doc.get('problems')}"
    blocking_violations = [v for v in (doc.get("violations") or []) if not v.get("reportOnly")]
    assert blocking_violations == [], f"blocking violations: {blocking_violations}"
    assert doc.get("state") == "planned"
    foreign_doc = copy.deepcopy(draft.to_strict_dict())
    foreign_doc["history"][0]["covers"].append({"handoff": "ent-new"})
    pre_errs = stage3_mqc._validate_patch_pre(
        {"upsert_history": [foreign_doc["history"][0]]}, draft
    )
    assert any("unknown_handoff_cover" in e for e in pre_errs), pre_errs
    foreign_rep = leaf_write_report(
        contract,
        WriteSubmission(
            document=foreign_doc,
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=False,
        ),
    )
    assert not isinstance(foreign_rep, str)
    foreign_probs = foreign_rep.to_document().get("problems") or []
    assert any(
        "no entry of INV-AAAAAA was written from 'ent-new'" in str(p.get("message", ""))
        for p in foreign_probs
    ), foreign_probs

    fam_dr = HandoffDraft(
        history=[
            {
                "subject": "FAM-AAAAAA",
                "disposition": "no_impact",
                "reason": "Guarantee holds",
                "examined": ["INV-AAAAAA"],
            }
        ],
        entries=[
            {
                "id": "e-guide",
                "invariant_id": "INV-AAAAAA",
                "keep": ["statement"],
                "target": [
                    {
                        "path": "docs/guide.md",
                        "locator": {"kind": "file"},
                        "role": "enforcement",
                        "rationale": "Documents the positive input contract.",
                    }
                ],
            }
        ],
    )
    fam_changes = sync_family_member_routes(fam_dr, memory_root=contract.memory_worktree)
    assert fam_changes and fam_dr.records and fam_dr.history[0]["disposition"] == "rerouted"
    fam_doc = copy.deepcopy(draft.to_strict_dict())
    fam_doc["entries"].extend(fam_dr.entries)
    fam_doc["history"][0]["covers"].append({"handoff": "e-guide"})
    fam_doc["records"] = [*fam_doc["records"], *fam_dr.records]
    fam_doc["history"] = [
        *(r for r in fam_doc["history"] if r["subject"] != "FAM-AAAAAA"),
        *fam_dr.history,
    ]
    fam_rep = leaf_write_report(
        contract,
        WriteSubmission(
            document=fam_doc,
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=False,
        ),
    )
    assert not isinstance(fam_rep, str)
    fam_out = fam_rep.to_document()
    assert fam_out.get("state") == "planned", fam_out
    assert fam_out.get("problems") == [], fam_out.get("problems")
    assert [v for v in (fam_out.get("violations") or []) if not v.get("reportOnly")] == []


def test_prompt_vs_writer_parity_and_author_attach_reconsider_guards() -> None:
    """Anti-drift prompt-vs-writer parity and author, attach, and reconsider validator guards."""
    assert frozenset(ar_handoff._RECORD_KEYS) == HANDOFF_RECORD_KEYS
    assert frozenset(ar_handoff._ROW_KEYS) == HANDOFF_ROW_KEYS
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")

    dep_prompt = build_stage2b_prompt("dependents", [{"id": "DPD-1"}], pctx)
    assert "`effect`" in dep_prompt
    for label in ADMITTED_EFFECT_LABELS:
        assert label in dep_prompt

    unexp_prompt = build_stage2a_knowledge_prompt("unexplained_hunks", [{"id": "hunk:1"}], pctx)
    assert "`author`" in unexp_prompt
    for adm_field in InvariantAdmission.model_fields:
        assert adm_field in unexp_prompt

    gen_prompt = build_stage2b_prompt("generic", [{"id": "reconsider:DEC-1#1"}], pctx)
    assert "reconsider:*" in gen_prompt
    for ref_key in PlannedRef.model_fields:
        assert ref_key in gen_prompt

    # RecordRow effect & reason validation in _validate_dependent_reply.
    item = {"id": "DPD-1", "document_edited": True}
    rec = {"key": "DPD-1", "kind": "dependent", "id": "DPD-1", "fields": {}}
    assert stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "confirm",
            "record": rec,
            "history_row": {"disposition": "changed", "effect": "clarify"},
        },
    )
    assert stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "confirm",
            "record": rec,
            "history_row": {"disposition": "changed", "reason": "ok"},
        },
    )
    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "confirm",
                "record": rec,
                "history_row": {"disposition": "changed", "effect": "clarify", "reason": "ok"},
            },
        )
        is None
    )
    # Edited documents forbid action='retire' even with canonical record=None + retired row.
    err_retire_edited = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "retire",
            "record": None,
            "history_row": {"disposition": "retired", "effect": "retire", "reason": "retired"},
        },
    )
    assert err_retire_edited is not None and "retire_requires_deleted_document" in err_retire_edited

    # Verified deleted documents accept ONLY action='retire' with record=None + effect='retire'.
    deleted_item = {"id": "DPD-1", "document_state": "deleted", "document_deleted": True}
    assert stage2_relations._validate_dependent_reply(
        deleted_item,
        {
            "action": "retire",
            "record": rec,
            "history_row": {"disposition": "retired", "effect": "retire", "reason": "bad"},
        },
    )
    assert stage2_relations._validate_dependent_reply(
        deleted_item,
        {
            "action": "retire",
            "record": None,
            "history_row": {"disposition": "retired", "effect": "weaken", "reason": "bad"},
        },
    )
    assert (
        stage2_relations._validate_dependent_reply(
            deleted_item,
            {
                "action": "retire",
                "record": None,
                "history_row": {"disposition": "retired", "effect": "retire", "reason": "retired"},
            },
        )
        is None
    )
    unedited = {**item, "document_edited": False}
    err_redefer_edited = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "redefer",
            "record": rec,
            "history_row": {"disposition": "re_deferred", "reason": "Deferred."},
        },
    )
    assert (
        err_redefer_edited is not None
        and "redefer_forbidden_on_edited_document" in err_redefer_edited
    )
    assert stage2_relations._validate_dependent_reply(
        unedited,
        {
            "action": "redefer",
            "record": rec,
            "history_row": {"disposition": "re_deferred", "effect": "clarify"},
        },
    )
    assert (
        stage2_relations._validate_dependent_reply(
            unedited,
            {
                "action": "redefer",
                "record": rec,
                "history_row": {"disposition": "re_deferred", "reason": "Deferred."},
            },
        )
        is None
    )

    # author emits entries[] ONLY (no records[], no invariant_id, dict admission); attach requires stored id.
    hitem = {"id": "hunk:1"}
    good_author_entry = {
        "id": "ent-1",
        "title": "Rule",
        "statement": "Must hold.",
        "scope": {"applicability": "Always", "conditions": [], "exclusions": []},
        "admission": {"criteria": ["prevents_costly_mistake"], "justification": "Guards bug."},
        "target": [
            {"path": "a.py", "locator": {"kind": "symbol", "name": "f"}, "rationale": "Enforces."}
        ],
    }
    assert (
        stage2_knowledge._validate_unexplained(
            hitem, {"decision": "author", "entries": [good_author_entry]}, frozenset()
        )
        is None
    )
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {"decision": "author", "entries": [good_author_entry], "records": [{"id": "INV-FAKE"}]},
        frozenset(),
    )
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {"decision": "author", "entries": [{**good_author_entry, "invariant_id": "INV-FAKE"}]},
        frozenset(),
    )
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {
            "decision": "author",
            "entries": [{**good_author_entry, "admission": ["guarded_by_test"]}],
        },
        frozenset(),
    )
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {"decision": "attach", "entries": [{"id": "e1", "invariant_id": "INV-NOPE"}]},
        frozenset({"INV-AAAAAA"}),
    )
    assert (
        stage2_knowledge._validate_unexplained(
            hitem,
            {
                "decision": "attach",
                "entries": [
                    {
                        "id": "e1",
                        "invariant_id": "INV-AAAAAA",
                        "keep": ["statement"],
                        "target": [
                            {"path": "a.py", "locator": {"kind": "file"}, "rationale": "Attach."}
                        ],
                    }
                ],
            },
            frozenset({"INV-AAAAAA"}),
        )
        is None
    )

    # reconsider:* forbids ref/covers; bare-string ref rejected with dict shape.
    ritem = {"id": "reconsider:DEC-1#1", "subject": "reconsider:DEC-1#1"}
    assert stage2_relations._validate_generic_reply(
        ritem,
        {
            "history_rows": [
                {
                    "subject": "reconsider:DEC-1#1",
                    "disposition": "still_rejected",
                    "ref": "DEC-1",
                }
            ]
        },
    )
    assert stage2_relations._validate_generic_reply(
        ritem,
        {
            "history_rows": [
                {
                    "subject": "reconsider:DEC-1#1",
                    "disposition": "still_rejected",
                    "covers": [{"id": "DEC-1"}],
                }
            ]
        },
    )
    assert (
        stage2_relations._validate_generic_reply(
            ritem,
            {
                "history_rows": [
                    {
                        "subject": "reconsider:DEC-1#1",
                        "disposition": "still_rejected",
                        "reason": "Unmet.",
                    }
                ]
            },
        )
        is None
    )
    assert (
        stage2_relations._validate_generic_reply(
            ritem,
            {
                "history_rows": [
                    {
                        "subject": "reconsider:DEC-1#1",
                        "disposition": "raise",
                        "reason": "Condition met; escalate to developer.",
                    }
                ]
            },
        )
        is None
    )
    pitem = {"id": "planned:1", "subject": "planned:1"}
    ref_err = stage2_relations._validate_generic_reply(
        pitem,
        {"history_rows": [{"subject": "planned:1", "ref": "INV-1"}]},
    )
    assert ref_err is not None
    assert (
        stage2_relations._validate_generic_reply(
            pitem,
            {
                "history_rows": [
                    {
                        "subject": "planned:1",
                        "disposition": PLANNED_DISPOSITIONS[0],
                        "ref": {"invariant": "INV-1"},
                        "reason": "Planned.",
                    }
                ]
            },
        )
        is None
    )


def test_target_membership_and_reconsider_shape_and_disposition_guards() -> None:
    """Verify target nesting shapes, per-kind dispositions, system contract, MembershipRow, and reconsider:*."""
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    unexp_prompt = build_stage2a_knowledge_prompt("unexplained_hunks", [{"id": "hunk:1"}], pctx)
    gen_prompt = build_stage2b_prompt("generic", [{"id": "reconsider:DEC-1#1"}], pctx)
    hitem = {"id": "hunk:1"}
    good_author_entry = {
        "id": "ent-1",
        "title": "Rule",
        "statement": "Must hold.",
        "scope": {"applicability": "Always", "conditions": [], "exclusions": []},
        "admission": {"criteria": ["prevents_costly_mistake"], "justification": "Guards bug."},
        "target": [
            {"path": "a.py", "locator": {"kind": "symbol", "name": "f"}, "rationale": "Enforces."}
        ],
    }
    ritem = {"id": "reconsider:DEC-1#1", "subject": "reconsider:DEC-1#1"}
    sys_contract = build_system_contract()
    assert "`FAM-*` `examined` lists stored `INV-*`" in sys_contract
    assert '"path":"<rel>","locator":<loc>,"rationale":"..."' in unexp_prompt
    assert '"criteria":' in unexp_prompt and '"justification":' in unexp_prompt

    fam_prompt = build_stage2b_prompt("families", [{"id": "FAM-1"}, {"id": "handoff:e1"}], pctx)
    assert set(LEAF_FAMILY_DISPOSITIONS) == set(FAMILY_DISPOSITIONS) - set(
        CONSOLIDATION_DISPOSITIONS
    )
    assert set(LEAF_INVARIANT_DISPOSITIONS) == set(INVARIANT_DISPOSITIONS) - set(
        CONSOLIDATION_DISPOSITIONS
    )
    for d in LEAF_FAMILY_DISPOSITIONS:
        assert d in fam_prompt
    for d in CONSOLIDATION_DISPOSITIONS:
        assert f"|{d}" not in fam_prompt and f"{d}|" not in fam_prompt
    for d in MEMBERSHIP_DISPOSITIONS:
        assert d in fam_prompt
    for d in RECONSIDER_DISPOSITIONS:
        assert d in gen_prompt

    # nested locator.path rejected on author & attach.
    nested_target = [{"locator": {"kind": "symbol", "name": "f", "path": "a.py"}, "rationale": "x"}]
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {"decision": "author", "entries": [{**good_author_entry, "target": nested_target}]},
        frozenset(),
    )
    assert stage2_knowledge._validate_unexplained(
        hitem,
        {
            "decision": "attach",
            "entries": [{"id": "e1", "invariant_id": "INV-AAAAAA", "target": nested_target}],
        },
        frozenset({"INV-AAAAAA"}),
    )

    # MembershipRow rules & FAM-* examined stored INV-* only.
    m_item = {"id": "handoff:e1"}
    fam_rec = {"kind": "family", "id": "FAM-1", "fields": {"members": ["INV-1", "handoff:e1"]}}
    assert stage2_relations._validate_family_reply(
        m_item,
        {
            "disposition": "assigned",
            "records": [fam_rec],
            "history_row": {"subject": "handoff:e1", "disposition": "assigned"},
        },
    )
    assert stage2_relations._validate_family_reply(
        m_item, {"disposition": "assigned", "records": [], "history_row": None}
    )
    assert (
        stage2_relations._validate_family_reply(
            m_item, {"disposition": "assigned", "records": [fam_rec], "history_row": None}
        )
        is None
    )
    assert stage2_relations._validate_family_reply(
        m_item,
        {
            "disposition": "no_family",
            "history_row": {
                "subject": "handoff:e1",
                "disposition": "no_family",
                "covers": [{"handoff": "e1"}],
                "reason": "None.",
            },
        },
    )
    assert (
        stage2_relations._validate_family_reply(
            m_item,
            {
                "disposition": "no_family",
                "history_row": {
                    "subject": "handoff:e1",
                    "disposition": "no_family",
                    "considered": ["FAM-1"],
                    "reason": "None.",
                },
            },
        )
        is None
    )
    f_item = {"id": "FAM-1"}
    assert stage2_relations._validate_family_reply(
        f_item,
        {
            "disposition": "no_impact",
            "history_row": {
                "subject": "FAM-1",
                "disposition": "no_impact",
                "examined": ["INV-1", "handoff:e1"],
                "reason": "Ok.",
            },
        },
    )
    assert (
        stage2_relations._validate_family_reply(
            f_item,
            {
                "disposition": "no_impact",
                "history_row": {
                    "subject": "FAM-1",
                    "disposition": "no_impact",
                    "examined": ["INV-1"],
                    "reason": "Ok.",
                },
            },
        )
        is None
    )

    # reconsider:* requires non-empty history_rows & RECONSIDER_DISPOSITIONS.
    assert stage2_relations._validate_generic_reply(ritem, {"history_rows": []})
    assert stage2_relations._validate_generic_reply(
        ritem,
        {
            "history_rows": [
                {"subject": "reconsider:DEC-1#1", "disposition": "no_impact", "reason": "Bad."}
            ]
        },
    )


def test_align_unreanchored_moved_canonical_and_outcome_sync(tmp_path: Path) -> None:
    """match AR canonical history.py requirement, sync baseline/outcomes, pre-writer promote."""
    assert MOVED_REANCHOR_REQUIREMENT == "a moved invariant row covers a re-anchored entry"

    draft = HandoffDraft(
        history=[
            {
                "subject": "INV-17MDGK",
                "disposition": "moved",
                "covers": [{"id": "RLZ-EXTYRA"}],
                "reason": "shifted",
            },
            {
                "subject": "INV-WITH-ENTRY",
                "disposition": "moved",
                "covers": [{"id": "RLZ-OLD"}],
                "reason": "added entry",
            },
        ],
        entries=[
            {
                "id": "s2a-0001",
                "invariant_id": "INV-WITH-ENTRY",
                "target": [
                    {"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "attach"}
                ],
            }
        ],
    )
    prov = ProvenanceLedger(baseline_dispositions={"INV-17MDGK": "moved"})

    # Pre-writer alignment promotes a moved row that already has an attached entry to extended.
    sync_events = sync_attached_invariant_covers(draft, prov)
    assert any(
        ev["kind"] == "sync_attached_covers_promote" and ev["subject"] == "INV-WITH-ENTRY"
        for ev in sync_events
    )
    assert (
        next(h for h in draft.history if h["subject"] == "INV-WITH-ENTRY")["disposition"]
        == "extended"
    )

    # Canonical AR hyphenated requirement matches without hand-typed fragments.
    problems = [{"where": "history[1]", "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}"}]
    aligned = align_unreanchored_moved_rows(draft, problems, prov)
    assert aligned == ["INV-17MDGK"]
    row = next(h for h in draft.history if h["subject"] == "INV-17MDGK")
    assert row["disposition"] == "no_impact"
    assert row["covers"] == [{"id": "RLZ-EXTYRA"}]
    assert "effect" not in row
    assert prov.baseline_dispositions["INV-17MDGK"] == "no_impact"
    assert any(
        a["kind"] == "align_unreanchored_moved" and a["subject"] == "INV-17MDGK"
        for a in prov.deterministic_alignments
    )

    # _sync_aligned_moved_outcomes keeps stage2.invariant_outcomes synchronized.
    cfg = _make_cfg(tmp_path)
    stage2 = Stage2Result(
        invariant_outcomes={"INV-17MDGK": {"disposition": "moved", "reason": "old"}}
    )
    ctx = stage3_rejudge.Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=stage2,
        bridge=cast(Any, object()),
        client=cast(Any, object()),
        draft=draft,
        provenance=prov,
        result=stage3_rejudge.Stage3Result(),
    )
    stage3_rejudge._sync_aligned_moved_outcomes(ctx, aligned)
    assert stage2.invariant_outcomes["INV-17MDGK"]["disposition"] == "no_impact"


def test_align_unreanchored_moved_preserves_id_covers_and_passes_ar_invariant_row() -> None:
    """no_impact keeps {'id': ...} covers, strips handoff & effect."""
    draft = HandoffDraft(
        history=[
            {
                "subject": "INV-0H5MHX",
                "disposition": "moved",
                "effect": "clarify",
                "covers": [
                    {"id": "RLZ-Q94ZSY"},
                    {"id": "RLZ-TV09XR"},
                    {"handoff": "ENT-STRAY"},
                ],
                "reason": "Unchanged.",
            }
        ]
    )
    prov = ProvenanceLedger(baseline_dispositions={"INV-0H5MHX": "moved"})
    aligned = align_unreanchored_moved_rows(
        draft,
        [{"where": "history[1]", "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}"}],
        prov,
    )
    assert aligned == ["INV-0H5MHX"]
    row = draft.history[0]
    assert row["disposition"] == "no_impact"
    assert row["covers"] == [{"id": "RLZ-Q94ZSY"}, {"id": "RLZ-TV09XR"}]
    assert "effect" not in row

    # Validate against real AR InvariantRow model with unchanged (before == after) CoveredEntry.
    anchor = {
        "path": "src/a.py",
        "blob": "a" * 40,
        "content": "sha256:" + "b" * 64,
        "locator": {"kind": "line_range", "start": 1, "end": 5},
    }
    validated = InvariantRow.model_validate(
        {
            "id": "ROW-VBHDF9",
            "subject": "INV-0H5MHX",
            "disposition": row["disposition"],
            "revision": 1,
            "items": [],
            "covers": [
                CoveredEntry.model_validate(
                    {"id": c["id"], "before": anchor, "after": anchor}
                ).model_dump(mode="json")
                for c in row["covers"]
            ],
            "reason": row["reason"],
        }
    )
    assert validated.disposition == "no_impact"
    assert [c.id for c in validated.covers] == ["RLZ-Q94ZSY", "RLZ-TV09XR"]
