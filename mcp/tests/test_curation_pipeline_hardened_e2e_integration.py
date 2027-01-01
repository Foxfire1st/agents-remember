"""Isolated end-to-end integration tests for the hardened curation pipeline (L116-L123).

Every test runs the real orchestrator / scoped review-repair pipeline inside a
completely isolated temporary Git code repo + external memory repo + coordination
root with real InProcessARBridge, bundle builder, knowledge_write, MQC, KIC,
curator_coherence, CAS MemoryTransaction promotion, and post-MQC checkpoints.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

import curation_pipeline_hardened_e2e_support as sup
import curation_pipeline_repair_fixtures as fx
import curation_pipeline_test_support as cts
import curator_reviewer_replay_support as rrs
import pytest
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline import orchestrator
from agents_remember.application.curation_pipeline import worktree_tx as wt_mod
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
    OpenAICompatProfileConfig,
)
from agents_remember.application.curation_pipeline.backends.token_gate import check_request_budget
from agents_remember.application.curation_pipeline.config import StopReason
from agents_remember.application.curation_pipeline.draft import (
    STAGE1_DELETED_UNCARDED_PHASE,
    STAGE1_DELETED_UNCARDED_RULE,
    CallOrigin,
    HandoffDraft,
    PatchScope,
    ProvenanceLedger,
    apply_scoped_repair_patch,
    write_strict_handoff,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_REFS_FILENAME,
    capture_live_tree,
    load_post_mqc_checkpoint,
    restore_stage_objects,
)
from agents_remember.application.curation_pipeline.repair import scoped_repair
from agents_remember.cli.pipeline.curate_outcome import _build_completed_outcome
from agents_remember.memory_quality.curator_checklist import report_path_for
from agents_remember.models.curation_pipeline import LLMCallRequest, RepairDirective

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Scenario 1 (L116): Deleted uncarded Stage 1 leaves (0 LLM calls + provenance)
# ---------------------------------------------------------------------------


def test_hardened_e2e_s1_deleted_uncarded_stage1_zero_llm_calls(tmp_path: Path) -> None:
    deleted = (
        "docs/scratch/run-001.final.md",
        "fixtures/dup_a.txt",
        "fixtures/dup_b.txt",
        "assets/old.bin",
    )
    world = sup.seed_world(
        tmp_path / "s1",
        {
            deleted[0]: "# Scratch run log\n",
            deleted[1]: "identical deleted payload\n",
            deleted[2]: "identical deleted payload\n",
            deleted[3]: b"\x00\x01\x02\xff\xfe\x00binary",
        },
        lambda _c, _b: {},
    )
    for rel in deleted:
        (world.code_wt / rel).unlink()

    cfg, be = sup.make_cfg(world), rrs._RoutingReplayBackend(sup.forbid_llm)
    res = orchestrator.run_curation_pipeline(cfg, backend=be, fail_fast=False)

    assert res.ok and res.stop_reason == "completed", res
    assert len(be.calls) == 0 and res.counts["llmCalls"] == 0
    assert not (world.mem_wt / "onboarding").exists()

    hist = json.loads((world.mem_wt / f"knowledge/history/{sup.LEAF_ID}.json").read_text("utf-8"))
    exp = {
        "onboarding:assets/old.bin",
        "onboarding:docs/scratch/run-001.final.md",
        "onboarding:fixtures/dup_a.txt",
    }
    assert {r["subject"] for r in hist["rows"]} == exp
    assert all(r["disposition"] == "no_impact" for r in hist["rows"])

    prov = json.loads((cfg.out_dir / "run_provenance.json").read_text("utf-8"))
    det_items = [it for it in prov["items"] if it.get("itemKind") == "history"]
    assert prov["callCount"] == 0 and len(det_items) == 3
    for it in det_items:
        det = it["deterministicOrigin"]
        assert it["sourceCallId"] == "" and det["rule"] == STAGE1_DELETED_UNCARDED_RULE
        assert det["phase"] == STAGE1_DELETED_UNCARDED_PHASE
        assert str(det["evidenceDigest"]).startswith("sha256:")
    assert any(
        a.get("sources") == ["fixtures/dup_a.txt", "fixtures/dup_b.txt"]
        for a in prov["deterministicAlignments"]
    )

    assert res.checkpoint_path
    _s0, _s1, _s2, rd, rp, rl = restore_stage_objects(
        load_post_mqc_checkpoint(Path(res.checkpoint_path))
    )
    assert rl == set() and sum(1 for i in rp.items if i.deterministic is not None) == 3
    strict = write_strict_handoff(cfg.out_dir / "rt.json", rd, rp, rl)
    assert {h["subject"] for h in strict["history"]} == exp


# ---------------------------------------------------------------------------
# Scenario 2 (L117): Dirty-memory Stage 2B FAM-* + Stage 3 writer repair + INV-* rejudge
# ---------------------------------------------------------------------------


def _s2_inv_item(it: Mapping[str, Any]) -> dict[str, Any]:
    iid = str(it["id"])
    if iid == "INV-AAAAAA":
        return {
            "id": iid,
            "disposition": "no_impact",
            "entries": [],
            "history_row": sup.hrow(iid, "no_impact", "Unchanged.", covers=[{"id": "RLZ-A00001"}]),
        }
    tgt = [
        {
            "path": "src/grammar/CatalogFeatureControl.tsx",
            "locator": {"kind": "file"},
            "rationale": "New control.",
        }
    ]
    return {
        "id": iid,
        "disposition": "extended",
        "diff_quote": "return syncCatalog();",
        "record_quote": "Catalog controls stay synchronized.",
        "entries": [{"id": "cat-1", "invariant_id": iid, "keep": ["statement"], "target": tgt}],
        "history_row": sup.hrow(
            iid,
            "extended",
            "Extended control.",
            covers=[{"id": "RLZ-000KJN"}, {"handoff": "cat-1"}],
        ),
    }


def _s2_fam_reply(prompt: str, state: dict[str, Any]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for it in sup.pinputs(prompt):
        tid = str(it["id"])
        if tid.startswith("membership:"):
            out.append(
                {
                    "id": tid,
                    "disposition": "no_family",
                    "records": [],
                    "history_row": sup.hrow(tid, "no_family", "Departed."),
                }
            )
        else:
            state["fam_calls"] += 1
            if state["fam_calls"] == 1:
                row = sup.hrow(
                    tid, "no_impact", "Downgrade.", examined=["INV-AAAAAA", "INV-BBBBBB"]
                )
                out.append(
                    {"id": tid, "disposition": "no_impact", "records": [], "history_row": row}
                )
            else:
                row = sup.hrow(
                    tid,
                    "changed",
                    "Restated.",
                    effect="strengthen",
                    examined=["INV-AAAAAA", "INV-BBBBBB"],
                )
                out.append({"id": tid, "disposition": "changed", "records": [], "history_row": row})
    return {"items": out}


def _s2_rejudge_reply(prompt: str, attempt: int) -> dict[str, Any]:
    ho = str(sup.pinputs(prompt)[0]["existing_handoff_handles"][0])
    cov = [{"id": "RLZ-F8RE1G"}] if attempt == 1 else [{"id": "RLZ-000KJN"}, {"handoff": ho}]
    return {
        "items": [
            {
                "id": "INV-002A1G",
                "disposition": "extended",
                "diff_quote": "return syncCatalog();",
                "record_quote": "Catalog controls stay synchronized.",
                "entries": [],
                "records": [],
                "history_row": sup.hrow("INV-002A1G", "extended", "Rejudged.", covers=cov),
            }
        ]
    }


def _make_s2_handler(state: dict[str, Any]) -> Callable[[LLMCallRequest, int], dict[str, Any]]:
    def _writer(p: str) -> dict[str, Any]:
        state["writer_prompts"].append(p)
        return {
            "upsert_history": [
                sup.hrow("FAM-AAAAAA", "changed", "Restated.", effect="strengthen", examined=[])
            ],
            "request_fresh_rejudgment_subjects": [{"subject": "INV-002A1G", "trigger": "recheck"}],
        }

    routes: list[tuple[str, Callable[[str], dict[str, Any]]]] = [
        ("stage1_", sup.s1_reply),
        ("stage2a_invariants", lambda p: {"items": [_s2_inv_item(it) for it in sup.pinputs(p)]}),
        ("stage2a_unexplained", sup.no_inv),
        ("stage2b_families", lambda p: _s2_fam_reply(p, state)),
        ("stage3_writer_repair", _writer),
        ("stage3_rejudgment", lambda p: _s2_rejudge_reply(p, len(state["rejudge_prompts"]))),
        ("stage3_coherence", rrs._coherence_reply_for_prompt),
    ]

    def _handle(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        for prefix, fn in routes:
            if req.phase.startswith(prefix):
                if prefix == "stage3_rejudgment":
                    state["rejudge_prompts"].append(req.user_prompt)
                return fn(req.user_prompt)
        raise AssertionError(f"Unexpected phase {req.phase}")

    return _handle


def test_hardened_e2e_s2_dirty_fam_stage3_context_and_rejudge_ownership(tmp_path: Path) -> None:
    world = sup.seed_s2_world(tmp_path)
    state: dict[str, Any] = {"fam_calls": 0, "writer_prompts": [], "rejudge_prompts": []}
    cfg, orig_wh, injected = sup.make_cfg(world), InProcessARBridge.write_handoff, [False]

    def _wh_first(self: InProcessARBridge, hp: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit and not injected[0]:
            injected[0] = True
            prob = {
                "code": "R15.1",
                "where_section": "history",
                "target_id": "FAM-AAAAAA",
                "message": "Reconfirm.",
            }
            return {"ok": False, "state": "refused", "problems": [prob]}
        return orig_wh(self, hp, commit=commit)

    with patch.object(InProcessARBridge, "write_handoff", _wh_first):
        res = orchestrator.run_curation_pipeline(
            cfg, backend=rrs._RoutingReplayBackend(_make_s2_handler(state)), fail_fast=False
        )

    assert res.ok and res.stop_reason == "completed", res
    assert state["fam_calls"] == 2 and res.counts["writerRepairRounds"] == 1
    fam_doc = json.loads(
        (world.mem_wt / "knowledge/families/FAM-AAAAAA-group.json").read_text("utf-8")
    )
    assert fam_doc["revision"] == 2 and fam_doc["members"] == ["INV-AAAAAA"]

    wr_p = state["writer_prompts"][0]
    assert "stored_families" in wr_p and "prior_leaf_changed_rows" in wr_p
    assert '"required_members":["INV-AAAAAA","INV-BBBBBB"]' in wr_p
    assert "_examined_revisions" not in wr_p

    prov = json.loads((cfg.out_dir / "run_provenance.json").read_text("utf-8"))
    assert any(
        a.get("kind") == "carry_forward_family_examined"
        and a.get("subject") == "FAM-AAAAAA"
        and a.get("members") == ["INV-AAAAAA", "INV-BBBBBB"]
        for a in prov["deterministicAlignments"]
    )

    assert len(state["rejudge_prompts"]) == 2
    rj = sup.pinputs(state["rejudge_prompts"][0])[0]
    assert rj["owned_entry_ids"] == ["RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"]
    assert rj["required_cover_ids"] == ["RLZ-000KJN"]
    assert len(rj["existing_handoff_handles"]) == 1
    assert "CatalogFeatureControl" in state["rejudge_prompts"][0]
    assert "foreign_cover_id" in state["rejudge_prompts"][1]

    assert res.checkpoint_path
    _s0, _s1, r_s2, _rd, _rp, _rl = restore_stage_objects(
        load_post_mqc_checkpoint(Path(res.checkpoint_path))
    )
    ckpt_owned = r_s2.owned_entry_ids_by_inv["INV-002A1G"]
    assert {"RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"} <= set(ckpt_owned) and len(ckpt_owned) == 4
    assert r_s2.required_cover_ids_by_inv["INV-002A1G"] == ["RLZ-000KJN"]


# ---------------------------------------------------------------------------
# Scenario 3 (L118): Deleted-doc DPD-* discovery (incl. fresh-link) + retire
# ---------------------------------------------------------------------------


def _s3_dep_items(prompt: str, seen: set[str]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for it in sup.pinputs(prompt):
        did = str(it["id"])
        seen.add(did)
        if it.get("document_deleted"):
            row = sup.hrow(did, "retired", f"Retired {did}.", effect="retire")
            out.append({"id": did, "action": "retire", "record": None, "history_row": row})
        else:
            rec = {
                "key": did,
                "id": did,
                "kind": "dependent",
                "fields": {"document": it["document"], "confirmed": {"statement": f"Ok {did}."}},
            }
            row = sup.hrow(did, "changed", f"Confirmed {did}.", effect="clarify")
            out.append({"id": did, "action": "confirm", "record": rec, "history_row": row})
    return {"items": out}


def _seed_s3_world(tmp_path: Path) -> sup.HardenedWorld:
    dfr = [
        {
            "id": "DFR-AA11BB",
            "passage": "Overview",
            "reason": "Sweep.",
            "condition": {"task": "261210-DM-L2"},
            "owner": "curator",
            "createdAt": "2026-12-31T00:00:00Z",
            "createdByLeaf": "261210-DM-L0",
        }
    ]

    def _mem(cr: Path, cb: str) -> dict[str, str]:
        st = [
            {
                "kind": "file",
                "path": "src/stable.py",
                "blob": cts.git_blob_oid(cr, cb, "src/stable.py"),
            }
        ]
        ch = [
            {
                "kind": "file",
                "path": "src/changing.py",
                "blob": cts.git_blob_oid(cr, cb, "src/changing.py"),
            }
        ]
        return {
            "onboarding/overview.md": "# Root\n\n## Purpose\n\nRepo overview.\n",
            "onboarding/src/changing.py.md": "# changing.py\n\n## Purpose\n\nChanging helper.\n",
            "knowledge/dependents/DPD-AA1111-fresh.json": sup.dep_doc(
                "DPD-AA1111", "docs/fresh.md", st, cb
            ),
            "knowledge/dependents/DPD-BB2222-stale.json": sup.dep_doc(
                "DPD-BB2222", "docs/stale.md", ch, cb
            ),
            "knowledge/dependents/DPD-CC3333-deferred.json": sup.dep_doc(
                "DPD-CC3333", "docs/deferred.md", st, cb, dfr
            ),
            "knowledge/dependents/DPD-DD4444-renamed.json": sup.dep_doc(
                "DPD-DD4444", "docs/old_renamed.md", ch, cb
            ),
            "knowledge/dependents/DPD-EE5555-live.json": sup.dep_doc(
                "DPD-EE5555", "docs/live_edited.md", st, cb
            ),
        }

    world = sup.seed_world(
        tmp_path / "s3",
        {
            "src/stable.py": "def stable() -> int:\n    return 1\n",
            "src/changing.py": "def changing() -> int:\n    return 1\n",
            "docs/fresh.md": "# Fresh\n",
            "docs/stale.md": "# Stale\n",
            "docs/deferred.md": "# Deferred\n",
            "docs/old_renamed.md": "# Unique long line for rename detection\n" * 4,
            "docs/live_edited.md": "# Live v1\n",
        },
        _mem,
    )
    fx.git_cmd(world.code_wt, "rm", "-q", "docs/fresh.md", "docs/stale.md", "docs/deferred.md")
    fx.git_cmd(world.code_wt, "mv", "docs/old_renamed.md", "docs/new_renamed.md")
    fx.write_text(world.code_wt / "src/changing.py", "def changing() -> int:\n    return 2\n")
    fx.write_text(world.code_wt / "docs/live_edited.md", "# Live v2\n")
    return world


def test_hardened_e2e_s3_deleted_dpd_fresh_link_and_retire(tmp_path: Path) -> None:
    world, seen = _seed_s3_world(tmp_path), set[str]()

    def _handle(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        if req.phase.startswith("stage1_"):
            return sup.s1_reply(req.user_prompt)
        if req.phase.startswith("stage2a_unexplained"):
            return sup.no_inv(req.user_prompt)
        if req.phase.startswith("stage2b_dependents"):
            return _s3_dep_items(req.user_prompt, seen)
        if req.phase.startswith("stage3_mqc_repair"):
            return {"upsert_history": [sup.hrow("onboarding:overview", "updated", "Re-bind.")]}
        if req.phase.startswith("stage3_coherence"):
            return rrs._coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected phase {req.phase}")

    cfg = sup.make_cfg(world)
    res = orchestrator.run_curation_pipeline(
        cfg, backend=rrs._RoutingReplayBackend(_handle), fail_fast=False
    )
    assert res.ok and res.stop_reason == "completed", res
    assert seen == {"DPD-AA1111", "DPD-BB2222", "DPD-CC3333", "DPD-DD4444", "DPD-EE5555"}
    dep_dir = world.mem_wt / "knowledge/dependents"
    for gone in ("DPD-AA1111-fresh.json", "DPD-BB2222-stale.json", "DPD-CC3333-deferred.json"):
        assert not (dep_dir / gone).exists()
    renamed = json.loads((dep_dir / "DPD-DD4444-renamed.json").read_text("utf-8"))
    assert renamed["document"] == "docs/new_renamed.md"
    assert (dep_dir / "DPD-EE5555-live.json").is_file()
    handoff = json.loads((cfg.out_dir / "handoff.json").read_text("utf-8"))
    rem = {r["id"]: r for r in handoff["records"] if r.get("remove") is True}
    ret = {h["subject"]: h for h in handoff["history"] if h.get("disposition") == "retired"}
    assert set(rem) == {"DPD-AA1111", "DPD-BB2222", "DPD-CC3333"}
    assert all(r["fields"] == {} and r["kind"] == "dependent" for r in rem.values())
    assert set(ret) == set(rem) and all(h["effect"] == "retire" for h in ret.values())
    bridge = InProcessARBridge(cfg)
    mqc, kic = bridge.memory_quality_check(), bridge.knowledge_integrity_check()
    assert mqc["blockingCount"] == 0 and mqc["qualityChecklistStatus"] == "ready-for-closeout"
    assert kic["ok"] is True and int(kic.get("refusalCount") or 0) == 0


# ---------------------------------------------------------------------------
# Scenario 4 (L120): Incomplete / degraded curation bundle fails closed
# ---------------------------------------------------------------------------


def test_hardened_e2e_s4_incomplete_and_degraded_bundle_fail_closed(tmp_path: Path) -> None:
    world = sup.seed_world(
        tmp_path / "s4",
        {"src/app.py": "def run() -> int:\n    return 1\n"},
        lambda _c, _b: {
            "onboarding/overview.md": "# Root\n\n## Purpose\n\nRoot.\n",
            "knowledge/invariants/INV-BAD-INVALID-FILENAME.json": "{not valid json",
        },
    )
    fx.write_text(world.code_wt / "src/app.py", "def run() -> int:\n    return 2\n")
    pre_tree = capture_live_tree(world.mem_wt)

    be, cfg = rrs._RoutingReplayBackend(sup.forbid_llm), sup.make_cfg(world, "out-incomplete")
    res = orchestrator.run_curation_pipeline(cfg, backend=be, fail_fast=False)
    assert not res.ok and res.state == "stopped"
    assert res.phases["stop"]["reason"] == StopReason.SCHEMA_OR_REGISTRY_DRIFT.value
    assert "state='incomplete'" in res.detail and "K_B" in res.detail
    assert len(be.calls) == 0 and not (cfg.out_dir / "knowledge-curation-bundle.json").exists()
    assert capture_live_tree(world.mem_wt) == pre_tree
    assert json.loads((cfg.out_dir / "run_provenance.json").read_text("utf-8"))["ok"] is False

    cfg_deg = sup.make_cfg(world, "out-degraded")
    degraded = {
        "state": "complete",
        "obligations": {"incomplete": True, "incompleteReason": "timed out", "worklistItems": []},
    }
    with patch.object(InProcessARBridge, "build_bundle", return_value=degraded):
        res_deg = orchestrator.run_curation_pipeline(cfg_deg, backend=be, fail_fast=False)
    assert not res_deg.ok
    assert res_deg.phases["stop"]["reason"] == StopReason.SCHEMA_OR_REGISTRY_DRIFT.value
    assert "incomplete=True" in res_deg.detail and len(be.calls) == 0
    assert not (cfg_deg.out_dir / "knowledge-curation-bundle.json").exists()


# ---------------------------------------------------------------------------
# Scenario 5 (L121): Incremental FAM-* reroute + new-entry & invalid_title repair
# ---------------------------------------------------------------------------


def _s5_unexp_item(it: Mapping[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    iid, raw = str(it["id"]), json.dumps(it)
    if "src/newpkg/ext.py" in raw:
        tgt = [{"path": "src/newpkg/ext.py", "locator": {"kind": "file"}, "rationale": "Extends."}]
        return {
            "id": iid,
            "decision": "attach",
            "diff_quote": "def ext_rule() -> int:",
            "record_quote": "Rule one holds.",
            "reason": "Extends INV-111111.",
            "entries": [
                {"id": "ext-1", "invariant_id": "INV-111111", "keep": ["statement"], "target": tgt}
            ],
            "records": [],
            "history_rows": [
                sup.hrow(
                    "INV-111111", "extended", "Attached ext.py.", covers=[{"handoff": "ext-1"}]
                )
            ],
        }
    if "src/newpkg/brand_new.py" in raw:
        state["brand_attempts"] += 1
        long_t = "Too long new invariant title exceeding eighty chars " + "x" * 35
        title = long_t if state["brand_attempts"] == 1 else "Initial valid new title"
        tgt = [
            {
                "path": "src/newpkg/brand_new.py",
                "locator": {"kind": "symbol", "name": "nonexistent_fn"},
                "rationale": "Triggers repair.",
            }
        ]
        ent = {
            "id": "bn-1",
            "title": title,
            "statement": "Brand new helper always returns 9.",
            "scope": {"applicability": "newpkg", "conditions": [], "exclusions": []},
            "admission": {"criteria": ["prevents_costly_mistake"], "justification": "Guard."},
            "target": tgt,
        }
        return {
            "id": iid,
            "decision": "author",
            "diff_quote": "def brand_new() -> int:",
            "record_quote": "",
            "reason": "New rule.",
            "entries": [ent],
            "records": [],
            "history_rows": [],
        }
    return {
        "id": iid,
        "decision": "no_invariant",
        "reason": "No rule.",
        "entries": [],
        "records": [],
        "history_rows": [],
    }


def _make_s5_handler(state: dict[str, Any]) -> Callable[[LLMCallRequest, int], dict[str, Any]]:
    def _handle(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        ph = req.phase
        if ph.startswith("stage1_"):
            return sup.s1_reply(req.user_prompt)
        if ph.startswith("stage2a_same_file"):
            return {
                "items": [
                    {"id": it["id"], "verdict": "not_affected"}
                    for it in sup.pinputs(req.user_prompt)
                ]
            }
        if ph.startswith("stage2a_unexplained"):
            return {"items": [_s5_unexp_item(it, state) for it in sup.pinputs(req.user_prompt)]}
        if ph.startswith("stage2b_families"):
            items = []
            for it in sup.pinputs(req.user_prompt):
                fid = str(it["id"])
                if fid == "FAM-P01001":
                    row = sup.hrow(
                        fid, "no_impact", "Synced.", examined=["INV-111111", "INV-222222"]
                    )
                    items.append(
                        {"id": fid, "disposition": "no_impact", "records": [], "history_row": row}
                    )
                else:
                    row = sup.hrow(fid, "no_family", "Standalone.")
                    items.append(
                        {"id": fid, "disposition": "no_family", "records": [], "history_row": row}
                    )
            return {"items": items}
        if ph.startswith("stage3_writer_repair"):
            pay = sup.pjson(req.user_prompt, "--- PROBLEMS & AFFECTED ---\n")
            ent = next(e for e in pay["affected"]["entries"] if not e.get("invariant_id"))
            state["repaired_handle"] = ent["id"]
            tgt = [
                {
                    "path": "src/newpkg/brand_new.py",
                    "locator": {"kind": "file"},
                    "rationale": "Rule.",
                }
            ]
            return {
                "upsert_entries": [
                    {**ent, "title": "Concise repaired new invariant title", "target": tgt}
                ]
            }
        if ph.startswith("stage3_coherence"):
            return rrs._coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected phase {ph}")

    return _handle


def test_hardened_e2e_s5_fam_reroute_and_scoped_new_entry_title_repair(tmp_path: Path) -> None:
    world = sup.seed_s5_world(tmp_path)
    state: dict[str, Any] = {"brand_attempts": 0, "repaired_handle": ""}
    cfg = sup.make_cfg(world)
    res = orchestrator.run_curation_pipeline(
        cfg, backend=rrs._RoutingReplayBackend(_make_s5_handler(state)), fail_fast=False
    )
    assert res.ok and res.stop_reason == "completed", res
    assert state["brand_attempts"] == 2 and res.counts["writerRepairRounds"] == 1
    assert state["repaired_handle"]

    fam_doc = json.loads(
        (world.mem_wt / "knowledge/families/FAM-P01001-grp.json").read_text("utf-8")
    )
    assert "src/newpkg" in fam_doc["routes"]

    handoff = json.loads((cfg.out_dir / "handoff.json").read_text("utf-8"))
    fam_row = next(h for h in handoff["history"] if h["subject"] == "FAM-P01001")
    assert fam_row["disposition"] == "rerouted"
    assert fam_row["examined"] == ["INV-111111", "INV-222222"]

    prov = json.loads((cfg.out_dir / "run_provenance.json").read_text("utf-8"))
    ext_ent = next(
        e
        for e in handoff["entries"]
        if e.get("invariant_id") == "INV-111111"
        and any(t.get("path") == "src/newpkg/ext.py" for t in e.get("target") or ())
    )
    ext_p = next(
        p for p in prov["items"] if p["itemKind"] == "entry" and p["itemKey"] == ext_ent["id"]
    )
    fam_p = [
        p for p in prov["items"] if p["itemKind"] == "record" and p["itemKey"] == "FAM-P01001"
    ][-1]
    assert fam_p["sourceCallId"] == ext_p["sourceCallId"]

    new_invs = [
        doc
        for p in sorted((world.mem_wt / "knowledge/invariants").glob("INV-*.json"))
        if (doc := json.loads(p.read_text("utf-8")))["id"]
        not in ("INV-111111", "INV-222222", "INV-333333")
    ]
    assert len(new_invs) == 1 and new_invs[0]["title"] == "Concise repaired new invariant title"

    live_ent = next(e for e in handoff["entries"] if e["id"] == state["repaired_handle"])
    draft = HandoffDraft(entries=[dict(live_ent)])
    scope = PatchScope(frozenset(), frozenset(), frozenset(), frozenset({state["repaired_handle"]}))
    ok_res = apply_scoped_repair_patch(
        draft,
        {"upsert_entries": [{**live_ent, "title": "Scoped in-place title"}]},
        ProvenanceLedger(),
        CallOrigin("c-sc", "stage3_mqc", "sha"),
        scope,
    )
    bad_res = apply_scoped_repair_patch(
        draft,
        {"upsert_entries": [{**live_ent, "id": "ghost-999", "title": "No"}]},
        ProvenanceLedger(),
        CallOrigin("c-bad", "stage3_mqc", "sha"),
        scope,
    )
    assert ok_res.applied and len(draft.entries) == 1
    assert draft.entries[0]["title"] == "Scoped in-place title" and not bad_res.applied


# ---------------------------------------------------------------------------
# Scenario 6 (L122): Safe CAS rollback + Round-1 checkpoint + clean outcome
# ---------------------------------------------------------------------------


def _s6_be(on_coh: Callable[[], Any] | None = None) -> rrs._RoutingReplayBackend:
    def _handle(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        if req.phase.startswith("stage1_"):
            return sup.s1_reply(req.user_prompt)
        if req.phase.startswith("stage2a_unexplained"):
            return sup.no_inv(req.user_prompt)
        if req.phase.startswith("stage3_coherence"):
            if on_coh is not None:
                on_coh()
            return rrs._coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected phase {req.phase}")

    return rrs._RoutingReplayBackend(_handle)


def test_hardened_e2e_s6_cas_rollback_checkpoint_and_clean_outcome(tmp_path: Path) -> None:
    w_d = sup.seed_s6_world(tmp_path, "s6_drift")
    peer_rep = report_path_for(w_d.contract.worktree_group.resolve())
    fx.write_text(peer_rep, "# Peer Quality Report\n")
    pre_app = (w_d.mem_wt / "onboarding/src/app.py.md").read_bytes()
    cfg_d = sup.make_cfg(w_d, "out-drift")
    res_d = orchestrator.run_curation_pipeline(
        cfg_d,
        backend=_s6_be(lambda: fx.write_text(w_d.mem_wt / "external_peer.md", "peer\n")),
        fail_fast=False,
    )
    assert not res_d.ok and res_d.stop_reason == StopReason.CHECKPOINT_DRIFT.value
    assert (w_d.mem_wt / "onboarding/src/app.py.md").read_bytes() == pre_app
    assert (w_d.mem_wt / "external_peer.md").read_text("utf-8") == "peer\n"
    assert peer_rep.read_text("utf-8") == "# Peer Quality Report\n"
    assert not (cfg_d.out_dir / "post_mqc_checkpoint.json").exists()

    out_d, ok_d = _build_completed_outcome(
        sup.rec_json(tmp_path / "rd.json", cfg_d),
        res_d,
        capture_live_tree(w_d.code_wt),
        capture_live_tree(w_d.mem_wt),
    )
    assert not ok_d and out_d["status"] == "failed" and out_d.get("survivingWork", "") == ""

    w_ok = sup.seed_s6_world(tmp_path, "s6_ok")
    cfg_ok = sup.make_cfg(w_ok, "out-ok")
    res_ok = orchestrator.run_curation_pipeline(cfg_ok, backend=_s6_be(), fail_fast=False)
    assert res_ok.ok and res_ok.checkpoint_path
    ckpt_p = Path(res_ok.checkpoint_path)
    assert ckpt_p.is_file() and ckpt_p.with_name(CHECKPOINT_REFS_FILENAME).is_file()
    ckpt = load_post_mqc_checkpoint(ckpt_p)
    assert ckpt.round_num == 1 and ckpt.memory_tree_id == capture_live_tree(w_ok.mem_wt)
    out_ok, ok_flag = _build_completed_outcome(
        sup.rec_json(tmp_path / "ro.json", cfg_ok),
        res_ok,
        capture_live_tree(w_ok.code_wt),
        capture_live_tree(w_ok.mem_wt),
    )
    assert ok_flag and out_ok["status"] == "completed"
    assert out_ok["checkpointPath"] == res_ok.checkpoint_path

    w_sig, orig_w, fired = (
        sup.seed_s6_world(tmp_path, "s6_sig"),
        wt_mod._write_candidate_bytes,
        [False],
    )

    def _sigterm_write(dst: Path, data: bytes, mode: int = 0o644) -> None:
        if not fired[0]:
            fired[0] = True
            curation_lease._SIGTERM_STATE.handle(15, None)
        orig_w(dst, data, mode)

    with (
        curation_lease.sigterm_guard(),
        patch.object(wt_mod, "_write_candidate_bytes", _sigterm_write),
        pytest.raises(curation_lease.TerminationRequested) as se,
    ):
        orchestrator.run_curation_pipeline(
            sup.make_cfg(w_sig, "out-sig"), backend=_s6_be(), fail_fast=False
        )
    assert se.value.run_result is not None and se.value.run_result.checkpoint_path
    assert load_post_mqc_checkpoint(Path(se.value.run_result.checkpoint_path)).round_num == 1


# ---------------------------------------------------------------------------
# Scenario 7 (L123): 1-based coherence + redacted extraBody + MQC affected + rn>1 + ROW fast-fail
# ---------------------------------------------------------------------------


def _assert_s7_redaction(secret: str, raw_extra: Mapping[str, Any]) -> None:
    oa = OpenAICompatBackend(
        OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:18080/v1",
            model="local-test",
            max_context=16_384,
            max_tokens=1_024,
            extra_body=dict(raw_extra),
        )
    )
    fp = oa.profile_fingerprint()
    oa.close()
    assert fp["extraBody"]["keys"] == ["api_secret", "top_k"]
    assert len(fp["extraBody"]["sha256"]) == 64 and secret not in json.dumps(fp)
    ov = check_request_budget(
        LLMCallRequest(
            phase="stage3_coherence",
            call_id="c1",
            slice_key="s1",
            system_prompt="sys",
            user_prompt="tok " * 500,
        ),
        budget=10,
        fingerprint={"kind": "x", "extraBody": dict(raw_extra)},
    )
    assert isinstance(ov, str) and "slice_overflow" in ov and secret not in ov


def _run_s7_round1(
    world: sup.HardenedWorld, ids: tuple[str, str], secret: str, raw_extra: Mapping[str, Any]
) -> Path:
    coh_repairs, published, orig_coh, pub_n = [], [], InProcessARBridge.curator_coherence, [0]

    def _wrapped_coh(self: InProcessARBridge, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") == "publish" and self.cfg.memory_root != world.mem_wt:
            pub_n[0] += 1
            published.append(list(payload.get("judgments") or ()))
            if pub_n[0] == 1:
                prob = {"where_section": "judgments", "where_index": 1, "message": "Revise first."}
                return {"ok": False, "state": "invalid", "problems": [prob]}
        return orig_coh(self, payload)

    def _r1(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        if req.phase.startswith("stage1_"):
            return sup.s1_reply(req.user_prompt)
        if req.phase.startswith("stage2a_invariants"):
            return {
                "items": [
                    {
                        "id": it["id"],
                        "disposition": "no_impact",
                        "entries": [],
                        "history_row": sup.hrow(
                            it["id"],
                            "no_impact",
                            "Same.",
                            covers=[{"id": r} for r in it.get("required_cover_ids") or ()],
                        ),
                    }
                    for it in sup.pinputs(req.user_prompt)
                ]
            }
        if req.phase.startswith("stage3_coherence"):
            reply = rrs._coherence_reply_for_prompt(req.user_prompt)
            if "repair" in req.phase:
                coh_repairs.append(req.user_prompt)
                for j in reply["judgments"]:
                    j["rationale"] = "REVISED_FIRST_JUDGMENT"
            return reply
        raise AssertionError(f"Unexpected R1 phase {req.phase}")

    cfg = sup.make_cfg(world, "out-r1", req_id=ids[0], agent_id=ids[1])
    be = sup.FpReplayBackend(
        _r1, {"kind": "openai_compatible", "model": "s7-model", "extraBody": dict(raw_extra)}
    )
    with patch.object(InProcessARBridge, "curator_coherence", _wrapped_coh):
        res = orchestrator.run_curation_pipeline(cfg, backend=be, fail_fast=False)

    assert res.ok and res.checkpoint_path and len(coh_repairs) == 1, res
    assert len(published) >= 2 and len(published[0]) >= 2
    assert published[1][0]["rationale"] == "REVISED_FIRST_JUDGMENT"
    assert published[1][1] == published[0][1]
    ptxt = (cfg.out_dir / "run_provenance.json").read_text("utf-8")
    ctxt = (cfg.out_dir / "llm_calls.jsonl").read_text("utf-8")
    assert secret not in ptxt and secret not in ctxt
    eb = json.loads(ptxt)["profileFingerprint"]["extraBody"]
    assert eb["keys"] == ["api_secret", "top_k"] and len(eb["sha256"]) == 64
    return Path(res.checkpoint_path)


def _run_s7_round2(world: sup.HardenedWorld, ckpt_r1: Path, ids: tuple[str, str]) -> Path:
    hist = json.loads((world.mem_wt / f"knowledge/history/{sup.LEAF_ID}.json").read_text("utf-8"))
    row_id = str(next(r["id"] for r in hist["rows"] if r.get("subject") == "INV-A10001"))
    assert row_id.startswith("ROW-")
    v_r2 = sup.write_s7_verdict(
        world,
        ckpt_r1,
        "verdict-r2",
        [RepairDirective(action="update_history", target=row_id, reason="Clarify.")],
    )
    cfg_r2 = sup.make_cfg(world, "out-r2", req_id=ids[0], agent_id=ids[1])
    r1_sent = fx.write_text(cfg_r2.out_dir / "handoff-mqc-r1.json", '{"sentinel":"r1-untouched"}\n')

    mqc_prompts, coh_attempts, orig_coh = [], [], InProcessARBridge.curator_coherence

    def _track_coh(self: InProcessARBridge, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") == "publish":
            coh_attempts.append(str(payload.get("delivery_attempt") or ""))
        return orig_coh(self, payload)

    def _r2(req: LLMCallRequest, _i: int) -> dict[str, Any]:
        if req.phase.startswith("stage3_review_repair"):
            return {"upsert_history": [sup.hrow("INV-A10001", "no_impact", "Clarified R2.")]}
        if req.phase.startswith("stage3_mqc_repair"):
            mqc_prompts.append(req.user_prompt)
            row = sup.hrow(
                "INV-A10001", "no_impact", "MQC verified R2.", covers=[{"id": "RLZ-A10001"}]
            )
            return {"upsert_history": [row]}
        if req.phase.startswith("stage3_coherence"):
            return rrs._coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected R2 phase {req.phase}")

    with patch.object(InProcessARBridge, "curator_coherence", _track_coh):
        res_r2 = scoped_repair.run_scoped_review_repair(
            cfg_r2,
            repair_verdict_path=v_r2,
            backend=rrs._RoutingReplayBackend(_r2),
            fail_fast=False,
        )

    assert res_r2.ok and res_r2.checkpoint_path and len(mqc_prompts) == 1, res_r2
    mqc_pay = sup.pjson(mqc_prompts[0], "--- PROBLEMS & AFFECTED ---\n")
    assert "RLZ-A10001" in [e.get("id") for e in mqc_pay["affected"]["entries"]]
    assert "Round: 2" in mqc_prompts[0] and (cfg_r2.out_dir / "handoff-mqc-r2.json").is_file()
    assert json.loads(r1_sent.read_text("utf-8")) == {"sentinel": "r1-untouched"}
    r2_calls = [
        json.loads(ln)
        for ln in (cfg_r2.out_dir / "llm_calls.jsonl").read_text("utf-8").splitlines()
        if ln.strip()
    ]
    assert r2_calls and all(str(c["callId"]).startswith("r2-") for c in r2_calls)
    assert "curated-attempt-r2" in coh_attempts
    assert load_post_mqc_checkpoint(Path(res_r2.checkpoint_path)).round_num == 2
    return Path(res_r2.checkpoint_path)


def test_hardened_e2e_s7_coherence_1based_redaction_mqc_r2_and_row_fast_fail(
    tmp_path: Path,
) -> None:
    world = sup.seed_s7_world(tmp_path)
    secret, ids = "SUPER-SECRET-TOKEN-12345", (str(uuid.uuid4()), "cur-s7")
    raw_extra = {"api_secret": secret, "top_k": 20}

    _assert_s7_redaction(secret, raw_extra)
    ckpt_r1 = _run_s7_round1(world, ids, secret, raw_extra)
    ckpt_r2 = _run_s7_round2(world, ckpt_r1, ids)

    pre_tree = capture_live_tree(world.mem_wt)
    bad_v = sup.write_s7_verdict(
        world,
        ckpt_r2,
        "verdict-missing-row",
        [RepairDirective(action="update_history", target="ROW-MISSING99", reason="Bogus.")],
        review_round=2,
    )
    be_bad = rrs._RoutingReplayBackend(sup.forbid_llm)
    res_bad = scoped_repair.run_scoped_review_repair(
        sup.make_cfg(world, "out-r2-bad", req_id=ids[0], agent_id=ids[1]),
        repair_verdict_path=bad_v,
        backend=be_bad,
        fail_fast=False,
    )
    assert not res_bad.ok and res_bad.stop_reason == StopReason.REPAIR_TARGET_VIOLATION.value
    assert "Unresolved ROW-*" in res_bad.detail and "ROW-MISSING99" in res_bad.detail
    assert len(be_bad.calls) == 0 and capture_live_tree(world.mem_wt) == pre_tree
