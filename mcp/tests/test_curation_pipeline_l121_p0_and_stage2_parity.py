"""L121 regressions: P0 repair aborts, L117 hardening, fresh imports, and Council C-02..C-05."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    HandoffDraft,
    PatchScope,
    ProvenanceItem,
    ProvenanceLedger,
    apply_repair_patch,
    apply_scoped_repair_patch,
    write_strict_handoff,
)
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import (
    family_history as stage2_family_history,
)
from agents_remember.application.curation_pipeline.stage2.handles import LocalHandleAllocator
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3.rejudge import Stage3Inputs
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _new_rule_entry(eid: str, title: str, path: str = "src/a.py") -> dict[str, Any]:
    return {
        "id": eid,
        "title": title,
        "statement": "Enforce strict draft scope.",
        "scope": {"applicability": "all", "conditions": ["c"], "exclusions": ["e"]},
        "admission": {"criteria": ["spans_locations"], "justification": "Spans modules."},
        "target": [{"path": path, "locator": {"kind": "file"}, "rationale": "Owns rule."}],
        "proofs": [],
    }


def _make_stage3_ctx(cfg: Any, draft: HandoffDraft) -> Stage3Inputs:
    return Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(Any, _StubBridge(cfg.memory_root, cfg.code_root)),
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=draft,
        provenance=ProvenanceLedger(),
    )


def test_fresh_interpreter_standalone_and_dual_order_imports() -> None:
    """New extracted modules import cleanly in fresh interpreters in either order (L121-R1-F2)."""
    probes = (
        (
            "import agents_remember.application.curation_pipeline.draft_patches as dp;"
            "import agents_remember.application.curation_pipeline.draft as d;"
            "assert dp.apply_scoped_repair_patch is d.apply_scoped_repair_patch;"
            "assert dp._check_patch_scope({'upsert_entries': [{'id': 'e1'}]}, d.PatchScope(frozenset(), frozenset()))"
        ),
        (
            "import agents_remember.application.curation_pipeline.draft as d;"
            "import agents_remember.application.curation_pipeline.draft_patches as dp;"
            "assert dp.apply_scoped_repair_patch is d.apply_scoped_repair_patch"
        ),
        "import agents_remember.application.curation_pipeline.stage2.unexplained",
        "import agents_remember.application.curation_pipeline.stage3.mqc_findings",
    )
    for code in probes:
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"{code}\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def _seed_two_families(mem_root: Path) -> None:
    fam_dir = mem_root / "knowledge" / "families"
    _write_json(
        fam_dir / "FAM-P01001-grp.json",
        {
            "id": "FAM-P01001",
            "title": "Group",
            "guarantee": "Guarantees route coverage.",
            "members": ["INV-111111", "INV-222222"],
            "routes": ["src/old"],
            "revision": 1,
        },
    )
    _write_json(
        fam_dir / "FAM-P01002-chg.json",
        {
            "id": "FAM-P01002",
            "title": "Changed Group",
            "guarantee": "Updated guarantee.",
            "members": ["INV-111111"],
            "routes": ["src/old"],
            "revision": 2,
        },
    )


def test_p0_1_closure_examined_provenance_and_c05_trigger_lineage(tmp_path: Path) -> None:
    """P0-1 incremental/fresh examined+provenance and C-05 exact triggering member lineage."""
    cfg = _make_cfg(tmp_path / "p01")
    _seed_two_families(cfg.memory_root)
    member_entry = {
        "id": "s2a-0001",
        "invariant_id": "INV-111111",
        "keep": ["statement"],
        "target": [{"path": "src/newpkg/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
    }
    full_draft = HandoffDraft(
        entries=[member_entry],
        history=[
            {
                "subject": "FAM-P01001",
                "disposition": "no_impact",
                "examined": ["INV-111111"],
                "reason": "Prior Stage 2B row.",
            },
            {
                "subject": "FAM-P01002",
                "disposition": "changed",
                "effect": "strengthen",
                "examined": ["INV-111111"],
                "reason": "Prior changed row.",
            },
        ],
    )
    prov = ProvenanceLedger()
    prov.record(ProvenanceItem("entry", "s2a-0001", "call-member", "stage3_mqc_repair", "sha1"))
    prov.record(ProvenanceItem("entry", "s2a-9999", "call-unrelated-last", "stage2_unexp", "sha9"))
    inc = HandoffDraft(entries=[dict(member_entry)])
    stage2_closure.sync_family_member_routes(
        inc, memory_root=cfg.memory_root, provenance=prov, known_history=full_draft.history
    )
    by_subj = {h["subject"]: h for h in inc.history}
    assert by_subj["FAM-P01001"]["disposition"] == "rerouted"
    assert by_subj["FAM-P01001"]["examined"] == ["INV-111111", "INV-222222"]
    assert by_subj["FAM-P01002"]["disposition"] == "changed"
    assert by_subj["FAM-P01002"]["effect"] == "strengthen"
    fam_rec_p = [i for i in prov.items if i.item_kind == "record" and i.item_key == "FAM-P01001"]
    fam_hist_p = [i for i in prov.items if i.item_kind == "history" and i.item_key == "FAM-P01001"]
    assert fam_rec_p[-1].source_call_id == "call-member"
    assert fam_hist_p[-1].source_call_id == "call-member"
    doc = write_strict_handoff(cfg.out_dir / "inc.json", inc, prov, {"call-member"})
    assert {h["subject"] for h in doc["history"]} == {"FAM-P01001", "FAM-P01002"}
    stage3_mqc._sync_inc_back(full_draft, inc)
    assert {h["subject"]: h for h in full_draft.history}["FAM-P01001"]["examined"] == [
        "INV-111111",
        "INV-222222",
    ]


def test_c05_multi_entry_parents_and_existing_family_provenance(tmp_path: Path) -> None:
    """Multi-entry triggers record parent_call_ids and existing family provenance is preserved."""
    cfg = _make_cfg(tmp_path / "c05")
    _seed_two_families(cfg.memory_root)
    e1 = {
        "id": "e-1",
        "invariant_id": "INV-111111",
        "target": [{"path": "src/p1/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
    }
    e2 = {
        "id": "e-2",
        "invariant_id": "INV-222222",
        "target": [{"path": "src/p2/b.py", "locator": {"kind": "file"}, "rationale": "r"}],
    }
    prov = ProvenanceLedger()
    prov.record(ProvenanceItem("entry", "e-1", "call-m1", "stage2_inv", "sha1"))
    prov.record(ProvenanceItem("entry", "e-2", "call-m2", "stage2_inv", "sha2"))
    prov.record(ProvenanceItem("history", "FAM-P01002", "call-fam2", "stage2_fam", "shaf"))
    prov.record(ProvenanceItem("history", "INV-OTHER", "call-tail", "stage2_inv", "shat"))
    draft = HandoffDraft(entries=[e1, e2])
    stage2_closure.sync_family_member_routes(draft, memory_root=cfg.memory_root, provenance=prov)
    f1_rec = next(i for i in prov.items if i.item_kind == "record" and i.item_key == "FAM-P01001")
    f2_rec = next(i for i in prov.items if i.item_kind == "record" and i.item_key == "FAM-P01002")
    assert f1_rec.source_call_id == "call-m2" and "call-m1" in f1_rec.parent_call_ids
    assert f2_rec.source_call_id == "call-fam2"


def test_p0_3_and_c02_stage2a_distinct_handles_vs_stage3_title_repair(tmp_path: Path) -> None:
    """C-02: Stage 2A distinct titles mint fresh handles; Stage 3 repairs title in place."""
    alloc = LocalHandleAllocator(run_tag="s2a")
    be1, _, _, _ = alloc.bind_item_handles(
        "s2a:hunk1", [_new_rule_entry("e1", "First rule")], [], []
    )
    first_id = be1[0]["id"]
    be2, _, _, _ = alloc.bind_item_handles(
        "s2a:hunk2", [_new_rule_entry(first_id, "Second unrelated title")], [], []
    )
    assert be2[0]["id"] != first_id

    cfg = _make_cfg(tmp_path / "p03")
    long_title = "Very long newly authored invariant title exceeding eighty characters " + "x" * 25
    short_title = "Concise newly authored invariant title"
    new_e = _new_rule_entry("s2a-0007", long_title)
    inv_e = {
        "id": "s2a-0008",
        "invariant_id": "INV-111111",
        "keep": ["statement"],
        "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "Enforces."}],
    }
    draft = HandoffDraft(
        entries=[new_e, inv_e],
        records=[{"key": "rec-0001", "kind": "family", "fields": {"title": "F"}}],
    )
    ctx = _make_stage3_ctx(cfg, draft)
    bounds = (frozenset({"handoff:s2a-0007"}), frozenset({"handoff:s2a-0007"}), frozenset())
    scope = stage3_mqc.build_repair_patch_scope(ctx, bounds)
    assert scope.allowed_entry_ids == frozenset({"s2a-0007"})
    patch = {"upsert_entries": [{**new_e, "title": short_title}]}
    assert stage3_mqc._validate_patch_pre(patch, draft) == []
    bound = stage3_mqc._bind_patch_payload(ctx, patch, 1, "b1")
    assert bound["upsert_entries"][0]["id"] == "s2a-0007"
    res = apply_scoped_repair_patch(
        draft, bound, ctx.provenance, CallOrigin("c-fix", "stage3_mqc", "sha"), scope
    )
    assert res.applied and len(draft.entries) == 2 and draft.entries[0]["title"] == short_title
    for bad in (
        {**new_e, "title": short_title, "invariant_id": "INV-111111"},
        {**new_e, "id": "s2a-0008", "title": short_title},
        {**inv_e, "invariant_id": "INV-222222"},
        {**new_e, "id": "rec-0001", "title": short_title},
    ):
        assert any(
            "handle_owner_conflict" in e
            for e in stage3_mqc._validate_patch_pre({"upsert_entries": [bad]}, draft)
        )
        assert not apply_repair_patch(
            draft, {"upsert_entries": [bad]}, ctx.provenance, CallOrigin("cb", "s3", "sb")
        ).applied


def test_p0_2_and_c03_scoped_patch_escalation_and_prebind_ghost_rejection(tmp_path: Path) -> None:
    """C-03: explicit allowed_entry_ids blocks fallthrough, record-only blocked, pre-bind checked."""
    cfg = _make_cfg(tmp_path / "c03")
    new_e = _new_rule_entry("s2a-0007", "Existing authored entry")
    draft = HandoffDraft(entries=[new_e])
    ctx = _make_stage3_ctx(cfg, draft)
    orig = CallOrigin("c1", "stage3_mqc", "sha1")

    empty_e_scope = PatchScope(
        frozenset({"handoff:s2a-0007"}), frozenset({"handoff:s2a-0007"}), frozenset(), frozenset()
    )
    res_empty = apply_scoped_repair_patch(
        draft, {"upsert_entries": [new_e]}, ctx.provenance, orig, empty_e_scope
    )
    assert not res_empty.applied and any("unauthorized" in e for e in res_empty.schema_errors)

    rec_only_scope = PatchScope(frozenset({"handoff:s2a-0007"}), frozenset(), frozenset(), None)
    assert not apply_scoped_repair_patch(
        draft, {"upsert_entries": [new_e]}, ctx.provenance, orig, rec_only_scope
    ).applied
    hist_only_scope = PatchScope(frozenset(), frozenset({"handoff:s2a-0007"}), frozenset(), None)
    assert apply_scoped_repair_patch(
        draft,
        {"upsert_entries": [{**new_e, "title": "Updated"}]},
        ctx.provenance,
        orig,
        hist_only_scope,
    ).applied

    s3_scope = PatchScope(
        frozenset({"handoff:s3-0001"}),
        frozenset({"handoff:s3-0001"}),
        frozenset(),
        frozenset({"s3-0001"}),
    )
    bogus_req = stage3_mqc._MqcPatchCommit(
        {"upsert_entries": [_new_rule_entry("bogus", "Ghost entry")]}, orig, [], 1, s3_scope, "b1"
    )
    bogus_errs = stage3_mqc._stage_and_commit_mqc_patch(ctx, bogus_req)
    assert bogus_errs and any("unauthorized upsert_entries: 'bogus'" in str(e) for e in bogus_errs)

    ghost_scope = PatchScope(frozenset(), frozenset({"handoff:s2a-ghost"}), frozenset(), None)
    ghost_req = stage3_mqc._MqcPatchCommit(
        {"upsert_entries": [_new_rule_entry("s2a-ghost", "Ghost")]}, orig, [], 1, ghost_scope, "b2"
    )
    ghost_errs = stage3_mqc._stage_and_commit_mqc_patch(ctx, ghost_req)
    assert ghost_errs and any("rebound" in str(e) for e in ghost_errs)


def test_l117_1_changed_family_record_requires_empty_records() -> None:
    """L117-1: unchanged-prior history-only restatement requires records == []."""
    fam_item = {
        "id": "FAM-P01001",
        "family": {"id": "FAM-P01001", "revision": 1, "members": ["INV-111111", "INV-222222"]},
        "required_members": ["INV-111111", "INV-222222"],
        "prior_leaf_changed_row": {
            "disposition": "changed",
            "effect": "strengthen",
            "revision": 1,
            "examined": ["INV-111111", "INV-222222"],
        },
    }
    hrow = {
        "subject": "FAM-P01001",
        "disposition": "changed",
        "effect": "strengthen",
        "examined": ["INV-111111", "INV-222222"],
        "reason": "Restated.",
    }
    for bad_recs in (
        [{"key": "FAM-P01001", "kind": "family", "fields": {"guarantee": "Sneaky"}}],
        [{"id": "FAM-OTHER1", "kind": "family", "fields": {"guarantee": "Wrong"}}],
    ):
        bag = stage2_dtos.ProblemBag("FAM-P01001", "history")
        stage2_family_history.check_changed_family_record(
            bag, fam_item, "FAM-P01001", hrow, bad_recs
        )
        assert any(p.code == "changed_family_requires_record" for p in bag.items)
    bag_ok = stage2_dtos.ProblemBag("FAM-P01001", "history")
    stage2_family_history.check_changed_family_record(bag_ok, fam_item, "FAM-P01001", hrow, [])
    assert bag_ok.items == []


def test_l117_2_and_c04_carry_forward_guards_through_prewrite_alignment(tmp_path: Path) -> None:
    """L117-2 + C-04: meaning keys incl supersedes/status block carry-forward; alignment never refills."""
    cfg = _make_cfg(tmp_path / "c04")
    _seed_two_families(cfg.memory_root)
    inv_dir = cfg.memory_root / "knowledge" / "invariants"
    for iid in ("INV-111111", "INV-222222"):
        _write_json(inv_dir / f"{iid}-r.json", {"id": iid, "revision": 1, "statement": "S."})
    stored_fams = {"FAM-P01001": {"required_members": ["INV-111111", "INV-222222"]}}
    prior_fams = {
        "FAM-P01001": {
            "disposition": "changed",
            "effect": "strengthen",
            "revision": 1,
            "examined": ["INV-111111", "INV-222222"],
            "_examined_revisions": {"INV-111111": 1, "INV-222222": 1},
        }
    }
    row_tpl = {
        "subject": "FAM-P01001",
        "disposition": "changed",
        "effect": "strengthen",
        "examined": [],
        "reason": "Restate.",
    }
    ctx_cf = _make_stage3_ctx(cfg, HandoffDraft())
    bound_sc = {
        "upsert_entries": [
            {
                "id": "e-sc",
                "invariant_id": "INV-111111",
                "keep": ["statement"],
                "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
            }
        ],
        "upsert_history": [dict(row_tpl)],
    }
    stage3_publish._carry_forward_restated_family_examined(
        ctx_cf, bound_sc, stored_fams, prior_fams
    )
    assert bound_sc["upsert_history"][0]["examined"] == ["INV-111111", "INV-222222"]
    for key, val in (
        ("statement", "Edited."),
        ("scope", {"applicability": "narrowed"}),
        ("applicability", "narrowed"),
        ("conditions", ["c"]),
        ("exclusions", ["e"]),
        ("supersedes", "INV-000000"),
        ("status", "retired"),
    ):
        bm = {
            "upsert_entries": [{"id": "e-ed", "invariant_id": "INV-111111", key: val}],
            "upsert_history": [dict(row_tpl)],
        }
        stage3_publish._carry_forward_restated_family_examined(ctx_cf, bm, stored_fams, prior_fams)
        assert bm["upsert_history"][0]["examined"] == [], key
    br = {
        "request_fresh_rejudgment_subjects": [{"subject": "INV-222222", "trigger": "recheck"}],
        "upsert_history": [dict(row_tpl)],
    }
    stage3_publish._carry_forward_restated_family_examined(ctx_cf, br, stored_fams, prior_fams)
    assert br["upsert_history"][0]["examined"] == []
    draft_blk = HandoffDraft(
        entries=[
            {
                "id": "e-ed",
                "invariant_id": "INV-111111",
                "statement": "Edited.",
                "target": [{"path": "src/new/x.py", "locator": {"kind": "file"}, "rationale": "r"}],
            }
        ],
        history=[dict(row_tpl)],
    )
    stage3_mqc._run_prewrite_alignments(_make_stage3_ctx(cfg, draft_blk), draft_blk)
    assert draft_blk.history[0]["disposition"] == "changed"
    assert draft_blk.history[0]["examined"] == []


def test_c04_rerouted_unions_draft_members_and_empty_family_list(tmp_path: Path) -> None:
    """Eligible rerouted rows union known + stored + draft fields.members; empty gets []."""
    cfg = _make_cfg(tmp_path / "c04_reroute")
    _seed_two_families(cfg.memory_root)
    draft = HandoffDraft(
        entries=[
            {
                "id": "e-3",
                "invariant_id": "INV-333333",
                "target": [
                    {"path": "src/new3/c.py", "locator": {"kind": "file"}, "rationale": "r"}
                ],
            }
        ],
        records=[
            {
                "id": "FAM-P01001",
                "key": "FAM-P01001",
                "kind": "family",
                "fields": {"members": ["INV-111111", "INV-222222", "INV-333333"]},
            }
        ],
        history=[{"subject": "FAM-P01001", "disposition": "no_impact", "examined": ["INV-111111"]}],
    )
    stage2_closure.sync_family_member_routes(draft, memory_root=cfg.memory_root)
    assert draft.history[0]["disposition"] == "rerouted"
    assert draft.history[0]["examined"] == ["INV-111111", "INV-222222", "INV-333333"]

    empty_draft = HandoffDraft(
        history=[{"subject": "FAM-EMPTY1", "disposition": "no_impact", "examined": None}]
    )
    stage2_family_history._flip_family_history(empty_draft, "FAM-EMPTY1", ["src/z.py"])
    assert empty_draft.history[0]["disposition"] == "rerouted"
    assert empty_draft.history[0]["examined"] == []
