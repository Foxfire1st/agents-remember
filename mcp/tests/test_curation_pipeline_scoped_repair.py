"""Subtest-packed tests for typed scoped repair, prose invariance, MemoryTransaction, and Publisher."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
from agents_remember.application.curation_pipeline import apply as cp_apply
from agents_remember.application.curation_pipeline import ar_bridge as ar_br_mod
from agents_remember.application.curation_pipeline import draft as cp_draft
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline import orchestrator as cp_orch
from agents_remember.application.curation_pipeline import (
    post_mqc_checkpoint as cp_ckpt,
)
from agents_remember.application.curation_pipeline import publisher as pub_mod
from agents_remember.application.curation_pipeline import worktree_tx as wt_mod
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.orchestrator import run_curation_pipeline
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_FILENAME,
    capture_live_tree,
    load_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.repair import scoped_repair as sr
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1 import cards as s1_cards
from agents_remember.application.curation_pipeline.stage1 import renderer as s1_r
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as s3_coh
from agents_remember.application.curation_pipeline.stage3 import mqc as s3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as s3_pub
from agents_remember.application.curation_pipeline.stage3.mqc import (
    extract_structured_mqc_findings,
)
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.delivery_handoff import compose_failure_notice
from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel import route_index as kernel_route_index
from agents_remember.kernel.file_lock import try_file_lease
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.memory_quality.knowledge_validator.validator import LeafCommit
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome, RepairDirective
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.lifecycles import curator_coherence as cc_models
from agents_remember.tasks.route_review import AddedFindingRef, ReviewFinding
from agents_remember.worktrees.integration.closeout import curator_coherence_judgments as ccj
from agents_remember.worktrees.integration.closeout import curator_coherence_paths as ccp
from agents_remember.worktrees.integration.lifecycle import lifecycle_operation_location as loc_mod
from agents_remember.worktrees.review import directives as review_directives
from agents_remember.worktrees.worktree_contract import WorktreeContract, write_contract
from curator_coherence_test_support import write_curator_attestation, write_curator_task_topology

_CITE_OK = dict(ok=True, refused=[], unresolvedTargets=[], unreadableSidecars=[])
_MQC_GATE = {"state": "pass", "openItemCount": 0, "violationCount": 0}
_MQC_OK: dict[str, Any] = {"ok": True, "blockingCount": 0, "knowledgeGateSummary": _MQC_GATE}
_MQC_OK["qualityChecklistStatus"] = "ready-for-closeout"
_WT = "agents_remember.application.curation_pipeline.worktree_tx"
_REJ = "agents_remember.application.curation_pipeline.stage3.rejudge"
_CE = "agents_remember.cli.pipeline.curate_execution"
_ORCH = "agents_remember.application.curation_pipeline.orchestrator"
_APP_MD, _APP_SC = "onboarding/src/app.py.md", "onboarding/src/app.py.json"
_OTH_MD, _LEAF = "onboarding/src/other.py.md", "261210-DM-L1"
_HIST = "knowledge/history/261210-DM-L1.json"
_Tx, _Pub, _TxCfg = wt_mod.MemoryTransaction, wt_mod.Publisher, wt_mod.TransactionConfig
_cap, _TxWorld = wt_mod.capture_memory_tree, fx.TxWorld
_w, _wj, _git, _init_git = fx.write_text, fx.write_json, fx.git_cmd, fx.init_git_files
_wt_paths, _surface = fx.wt_paths, fx.live_surface
_briefs_hook, _leaf_cfg, _build_tx_world = fx.make_briefs_hook, fx.make_leaf_cfg, fx.build_tx_world
_kic_ok, _coh_seq = fx.kic_ok, fx.coh_seq
_patch_br, _entities_doc = fx.patch_bridge, fx.entities_doc


def _sc(rlz: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"schema": "ar-onboarding-file/v1", "path": "src/app.py"}
    return {**s, "references": {}, "realizes": list(rlz or ())}


def _run_rep(cfg: PipelineConfig, vj: Path, vs: str, be: Any) -> Any:
    kw: dict[str, Any] = dict(repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be)
    return sr.run_scoped_review_repair(cfg, **kw)


def _pub_abort(tc: unittest.TestCase, tx: Any, **kw: Any) -> Any:
    with tc.assertRaises(HarnessAbort) as err:
        _Pub().promote_and_finalize(tx, refresh_briefs=False, **kw)
    return err.exception.stop_reason


def _assert_prose_invariance_and_directive_semantics(tc: unittest.TestCase, root: Path) -> None:
    """Executable prose-invariance property test across all 7 RepairAction kinds + fail-closed checks."""
    eq = tc.assertEqual
    _c, _r, ct, td = fx.build_leaf_world(root)
    assert ct.memory_worktree is not None
    mw = ct.memory_worktree

    # Seed a history file with ROW-ABCD12 and a sidecar with reference note 1 for semantic delta tests.
    _wj(
        mw / _HIST,
        {
            "rows": [
                {
                    "id": "ROW-ABCD12",
                    "subject": "INV-ROW999",
                    "disposition": "moved",
                    "reason": "v1",
                },
                {
                    "id": "ROW-OTHER1",
                    "subject": "INV-KEEP00",
                    "disposition": "no_impact",
                    "reason": "v1",
                },
            ]
        },
    )
    _wj(
        mw / "onboarding/src/note_only.py.json",
        {
            "schema": "ar-onboarding-file/v1",
            "path": "src/note_only.py",
            "references": {"1": {"note": "Old note text."}},
            "realizes": [],
        },
    )
    _w(mw / "onboarding/src/note_only.py.md", "# note_only.py\n\n- Claim [1]\n")
    _w(mw / "onboarding/src/del_me.py.md", "# del_me.py\n")
    _git(mw, "add", "-A")
    _git(mw, "commit", "-q", "-m", "seed directive targets")
    pre_tree = _cap(mw)

    all_seven_directives = (
        RepairDirective(action="edit_card", target=_APP_MD, reason="Update prose"),
        RepairDirective(
            action="delete_card", target="onboarding/src/del_me.py.md", reason="Deleted source"
        ),
        RepairDirective(
            action="revise_note",
            target="onboarding/src/note_only.py.md",
            refNumbers=(1,),
            reason="Fix note 1",
        ),
        RepairDirective(action="update_record", target="DEC-111AAA", reason="Update decision"),
        RepairDirective(action="rejudge_invariant", target="INV-AAA111", reason="Rejudge rule"),
        RepairDirective(action="update_history", target="ROW-ABCD12", reason="Update ROW"),
        RepairDirective(
            action="update_history", target="file:src/app.py@absent", reason="Update file history"
        ),
        RepairDirective(
            action="refresh_route_index", target="onboarding/overview.index.json", reason="Refresh"
        ),
    )

    with tc.subTest("executable prose-invariance property across ALL 7 RepairAction kinds"):
        adversarial_proses = (
            ("Short description.", "# Verdict\n**Verdict:** BLOCK\n"),
            ("", ""),
            (
                "ADVERSARIAL DECOY: edit onboarding/src/other.py.md, INV-BBB222, FAM-DECOY1, DPD-DECOY9, ROW-OTHER1!",
                "## Round 1\n- MF-1: Touch INV-BBB222 and onboarding/src/other.py.md and DEC-ZZZZZZ!\n"
                "| ID | Locations |\n| --- | --- |\n| MF-1 | `INV-DECOY1`, `FAM-DECOY2` |\n",
            ),
            (
                "Completely rewritten natural language without mentioning ANY ids or paths at all.",
                "Unrelated prose with zero tokens.",
            ),
            (
                "L4-M1-F01 .. L4-M1-F99 summary mentioning INV-ZKEF8F and FAM-QDEPNF.",
                "Summary mentioning onboarding/overview.md, INV-ZKEF8F, FAM-QDEPNF, WKN-DECOY1.",
            ),
        )
        baseline_plan: sr.ScopedWorkPlan | None = None
        for idx, (desc, verdict_text) in enumerate(adversarial_proses):
            vmd = _w(root / f"prose_{idx}.md", verdict_text)
            spec = sr.RepairVerdictSpec(
                review_round=1,
                repair_round=2,
                expected_memory_tree=pre_tree,
                expected_code_tree="b" * 40,
                checkpoint_path=root / CHECKPOINT_FILENAME,
                verdict_ref=vmd.name,
                verdict_file_path=vmd,
                remaining_finding_ids=("MF-1",),
                sealed_findings=(sr.SealedFindingSpec("MF-1", desc, all_seven_directives),),
                verdict_file_text=verdict_text,
            )
            plan = sr.plan_scoped_repair(mw, spec)
            if baseline_plan is None:
                baseline_plan = plan
            else:
                eq(plan, baseline_plan, f"prose mutation #{idx} changed ScopedWorkPlan!")

        assert baseline_plan is not None
        eq(baseline_plan.edit_cards, frozenset({_APP_MD}))
        eq(baseline_plan.delete_cards, frozenset({"onboarding/src/del_me.py.md"}))
        eq(baseline_plan.revise_notes, {"onboarding/src/note_only.py.md": (1,)})
        eq(baseline_plan.update_records, frozenset({"DEC-111AAA"}))
        eq(baseline_plan.rejudge_invariants, {"INV-AAA111": "reviewer_finding:MF-1"})
        eq(baseline_plan.update_history_rows, {"ROW-ABCD12": (_HIST, "INV-ROW999")})
        tc.assertTrue(
            {"file:src/app.py@absent", "INV-ROW999"}.issubset(baseline_plan.update_history_subjects)
        )
        eq(baseline_plan.refresh_route_indexes, frozenset({"onboarding/overview.index.json"}))
        for decoy in (
            "INV-BBB222",
            "INV-DECOY1",
            "FAM-DECOY1",
            "FAM-QDEPNF",
            "DEC-ZZZZZZ",
            "WKN-DECOY1",
        ):
            tc.assertNotIn(decoy, baseline_plan.allowed_record_ids)
        tc.assertNotIn(_OTH_MD, baseline_plan.allowed_cards)
        tc.assertNotIn("onboarding/src/note_only.py.md", baseline_plan.allowed_cards)

    _assert_unstructured_block_fails_closed(tc, root, (_c, ct, td), mw, pre_tree)
    _assert_directive_delta_semantics(tc, root, mw, pre_tree, baseline_plan)


def _assert_unstructured_block_fails_closed(
    tc: unittest.TestCase,
    root: Path,
    world: tuple[Any, Any, Path],
    mw: Path,
    pre_tree: str,
) -> None:
    eq, (c, ct, td) = tc.assertEqual, world
    with tc.subTest("legacy unstructured BLOCK without RepairDirectives fails closed"):
        for bad_dirs in (None, ()):
            spec_un = sr.RepairVerdictSpec(
                1,
                2,
                pre_tree,
                "b" * 40,
                root / CHECKPOINT_FILENAME,
                "u.md",
                root / "u.md",
                ("MF-1",),
                (sr.SealedFindingSpec("MF-1", f"Fix {_APP_MD}", bad_dirs),),
            )
            with tc.assertRaises(HarnessAbort) as ab:
                sr.plan_scoped_repair(mw, spec_un)
            eq(ab.exception.stop_reason, StopReason.UNSTRUCTURED_REVIEW_DIRECTIVES)

        # End-to-end run_scoped_review_repair on unstructured verdict fails closed with zero calls/writes.
        ck, ctree, mtree = fx.sample_checkpoint(ct, root / "r1-unstruct")
        vj_u, _ = fx.write_repair_verdict_fixture(root, ck, ctree, mtree, td)
        raw_v = json.loads(vj_u.read_text("utf-8"))
        for f in raw_v["sealedFindings"]:
            f["directives"] = None
        v_bytes = json.dumps(raw_v).encode("utf-8")
        vj_u.write_bytes(v_bytes)
        vs_u = hashlib.sha256(v_bytes).hexdigest()
        leaf_p = td / "01_leaf.json"
        ldoc = json.loads(leaf_p.read_text("utf-8"))
        for bf in ldoc["memoryReviewState"]["baselineFindings"]:
            bf["directives"] = None
        leaf_p.write_text(json.dumps(ldoc), "utf-8")
        be_u = fx.ScriptedBackend([])
        cfg_u = _leaf_cfg(ct, c.config_path, c.coordination_root, root / "r2-unstruct")
        res_u = _run_rep(cfg_u, vj_u, vs_u, be_u)
        eq(
            (res_u.ok, res_u.stop_reason, len(be_u.calls), _cap(mw)),
            (False, "unstructured_review_directives", 0, mtree),
        )


def _assert_directive_delta_semantics(
    tc: unittest.TestCase,
    root: Path,
    mw: Path,
    pre_tree: str,
    baseline_plan: sr.ScopedWorkPlan,
) -> None:
    eq = tc.assertEqual
    with tc.subTest(
        "revise_note .md confinement, ROW-* semantic delta, delete_card & route_index checks"
    ):
        # revise_note modifying .md fails BOTH changed-paths confinement AND verify_directive_deltas!
        eq(
            sr.check_changed_paths_confinement(
                ["onboarding/src/note_only.py.md", "onboarding/src/note_only.py.json"],
                baseline_plan,
                leaf_id=_LEAF,
            ),
            ["onboarding/src/note_only.py.md"],
        )
        eq(
            sr.check_changed_paths_confinement(
                ["onboarding/src/note_only.py.json", _APP_SC, _HIST],
                baseline_plan,
                leaf_id=_LEAF,
            ),
            [],
        )
        # Mutate ONLY ROW-OTHER1 in history and leave note 1 unchanged -> ROW-ABCD12 & revise_note fail!
        _wj(
            mw / _HIST,
            {
                "rows": [
                    {
                        "id": "ROW-ABCD12",
                        "subject": "INV-ROW999",
                        "disposition": "moved",
                        "reason": "v1",
                    },
                    {
                        "id": "ROW-OTHER1",
                        "subject": "INV-KEEP00",
                        "disposition": "no_impact",
                        "reason": "v2",
                    },
                ]
            },
        )
        delta_bad = wt_mod.TreeDelta(
            pre_tree=pre_tree,
            candidate_tree="c" * 40,
            written=(
                _APP_MD,
                "onboarding/src/note_only.py.md",
                "onboarding/src/note_only.py.json",
                _HIST,
            ),
            removed=(),
        )
        errs_bad = sr.verify_directive_deltas(
            mw, delta_bad, baseline_plan, pre_tree=pre_tree, route_index_refreshed=False
        )
        tc.assertTrue(
            any("revise_note:onboarding/src/note_only.py.md modified .md" in e for e in errs_bad)
        )
        tc.assertTrue(
            any("revise_note:onboarding/src/note_only.py.md[1] unchanged" in e for e in errs_bad)
        )
        tc.assertTrue(
            any("delete_card:onboarding/src/del_me.py.md not removed" in e for e in errs_bad)
        )
        tc.assertTrue(any("update_history:ROW-ABCD12 row unchanged" in e for e in errs_bad))
        tc.assertTrue(any("refresh_route_index" in e for e in errs_bad))

        # Now apply real semantic deltas for all 7 admissible kinds -> verify_directive_deltas == []!
        (mw / "onboarding/src/del_me.py.md").unlink()
        _wj(
            mw / "onboarding/src/note_only.py.json",
            {
                "schema": "ar-onboarding-file/v1",
                "path": "src/note_only.py",
                "references": {"1": {"note": "Revised note text."}},
                "realizes": [],
            },
        )
        _wj(mw / "knowledge/decisions/DEC-111AAA-demo.json", {"id": "DEC-111AAA", "revision": 2})
        _wj(
            mw / _HIST,
            {
                "rows": [
                    {
                        "id": "ROW-ABCD12",
                        "subject": "INV-ROW999",
                        "disposition": "no_impact",
                        "reason": "v2",
                    },
                    {
                        "id": "ROW-OTHER1",
                        "subject": "INV-KEEP00",
                        "disposition": "no_impact",
                        "reason": "v1",
                    },
                    {
                        "id": "ROW-INV111",
                        "subject": "INV-AAA111",
                        "disposition": "changed",
                        "effect": "clarify",
                        "reason": "rejudged",
                    },
                    {
                        "id": "ROW-FILE1",
                        "subject": "file:src/app.py@absent",
                        "disposition": "no_invariant",
                        "reason": "updated",
                    },
                ]
            },
        )
        _wj(mw / "onboarding/overview.index.json", {"schemaVersion": 1})
        delta_ok = wt_mod.TreeDelta(
            pre_tree=pre_tree,
            candidate_tree="d" * 40,
            written=(
                _APP_MD,
                "onboarding/src/note_only.py.json",
                "knowledge/decisions/DEC-111AAA-demo.json",
                "onboarding/overview.index.json",
                _HIST,
            ),
            removed=("onboarding/src/del_me.py.md",),
        )
        eq(
            sr.verify_directive_deltas(
                mw,
                delta_ok,
                baseline_plan,
                pre_tree=pre_tree,
                route_index_refreshed={
                    "ok": True,
                    "writtenIndexes": ["overview.index.json"],
                    "indexes": ["overview.index.json"],
                    "staleIndexes": ["overview.index.json"],
                },
            ),
            [],
        )
        # Real kernel/route_index.py output (refreshed index appears in BOTH staleIndexes & writtenIndexes).
        ri_root = root / "ri-real"
        (ri_root / "src").mkdir(parents=True)
        (ri_root / "src" / "overview.md").write_text("# Source\n", encoding="utf-8")
        ri_survey = kernel_route_index._RouteIndexSurvey(
            ri_root, "app", {"src": "src/overview.md"}, {}, {}, {}
        )
        ri_res = kernel_route_index._build_indexes(ri_survey, dry_run=False, build_missing=False)
        ri_ref = {**ri_res.to_dict(), "ok": True, "writtenIndexes": ri_res.written_indexes}
        eq(sr._check_route_index("onboarding/src/overview.index.json", ri_ref, frozenset()), [])
        # Exact record ID matching rejects prefix-overlapping IDs and update_record requires a record file.
        tc.assertFalse(
            sr._matches_record_path("knowledge/invariants/INV-11111122-name.json", "INV-111111")
        )
        tc.assertTrue(
            sr._matches_record_path("knowledge/invariants/INV-111111-name.json", "INV-111111")
        )
        # Canonical grammar check on admitted update_record ID DPD-222BBB.
        review_directives._check_grammar(
            "MF-2", RepairDirective(action="update_record", target="DPD-222BBB")
        )
        # Invalid verdict JSON schema fails closed.
        _w(root / "bad_verdict.json", '{"schema": "wrong"}')
        with tc.assertRaises(HarnessAbort):
            sr.load_repair_verdict_spec(root / "bad_verdict.json")
        # Onboarding record rejected by pre-check.
        onb_rec = {"upsert_records": [dict(kind="onboarding", id="onboarding:src/app.py")]}
        tc.assertTrue(s3_mqc._validate_patch_pre(onb_rec))


def _assert_full_scoped_repair(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, verdict: tuple[Path, str], mtree: str
) -> None:
    eq, (vj, vs) = tc.assertEqual, verdict
    cj = _w(root / "coh_candidates.json", '{"candidates": []}')
    bcalls: list[tuple[str, ...]] = []

    def _wh(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            hp_dst = sb.cfg.memory_root / _HIST
            cur = json.loads(hp_dst.read_text(encoding="utf-8")) if hp_dst.is_file() else {}
            inc = json.loads(hp.read_text(encoding="utf-8"))
            by_s = {
                r["subject"]: r
                for r in (cur.get("rows") or cur.get("history") or ())
                if isinstance(r, dict) and r.get("subject")
            }
            for r in inc.get("history") or ():
                if isinstance(r, dict) and r.get("subject"):
                    by_s[r["subject"]] = r
            _wj(hp_dst, {"rows": list(by_s.values())})
            for rec in inc.get("records") or ():
                if isinstance(rec, dict) and (rid := str(rec.get("id") or "")):
                    sub = cp_draft.RECORD_SUBDIR_BY_PREFIX.get(rid.partition("-")[0], "records")
                    _wj(sb.cfg.memory_root / "knowledge" / sub / f"{rid}.json", rec)
        return {"ok": True, "state": "written"}

    debt = dict(rule="R22.3", path="onboarding/old.json", subject="old", message="debt")
    with (
        _patch_br(cite=_CITE_OK, wh=_wh, mqc=_MQC_OK, coh=_coh_seq(cj), kic=_kic_ok([debt])),
        patch(
            f"{_WT}.after_memory_files_written",
            side_effect=_briefs_hook(bcalls, "partial brief write"),
        ),
    ):
        res = _run_rep(cfg, vj, vs, fx.build_full_repair_backend(include_bad_first_card=True))
    tc.assertTrue(res.ok, res.detail)
    eq((res.stop_reason, res.counts.get("itemReasks")), ("completed", 1))
    eq(res.phases["knowledge_integrity_check"]["newReportCount"], 0)
    doc, prov = res.to_document(), json.loads(Path(res.provenance_path).read_text(encoding="utf-8"))
    for rec in (doc, prov):
        eq(rec["briefsProblem"], "partial brief write")
        eq(rec["briefsManifest"]["written"], ["briefs/src/app.py.md"])
        eq(rec["publication"]["briefsStatus"], "partial")
    eq(bcalls, [tuple(sorted(doc["publication"]["promotedDelta"]["written"]))])
    ckpt = load_post_mqc_checkpoint(Path(res.checkpoint_path))
    logged = set(ckpt.logged_call_ids)
    tc.assertTrue({"call-001", "call-002"}.issubset(logged))
    eq(
        len([c for c in logged if c.startswith("r2-call-")]),
        4,
        f"logged={logged} calls={[c['phase'] for c in prov['calls']]}",
    )
    invs = [f for f in prov["dispositionFlips"] if f["subject"] == "INV-AAA111"]
    dpds = [f for f in prov["dispositionFlips"] if f["subject"] == "DPD-222BBB"]
    tc.assertTrue(len(invs) == 1 and invs[0]["trigger"] == "reviewer_finding:MF-2")
    eq((dpds[0]["afterDisposition"], ckpt.round_num), ("deferred", 2))
    tc.assertNotEqual(ckpt.memory_tree_id, mtree)


def _assert_inprocess_kic_leaf_commit(tc: unittest.TestCase, root: Path) -> None:
    eq = tc.assertEqual
    c2, _r2, ct2, _td2 = fx.build_leaf_world(root / "kic-leaf-commit")
    assert ct2.memory_worktree is not None
    mw2 = ct2.memory_worktree
    seen_lp: list[Any] = []
    orig_vt = ar_br_mod.validate_tree

    def _spy_vt(*args: Any, **kw: Any) -> Any:
        seen_lp.append(kw.get("leaf_publication"))
        return orig_vt(*args, **kw)

    cfg2 = _leaf_cfg(ct2, c2.config_path, c2.coordination_root, root / "kic-lc-out")
    with patch.object(ar_br_mod, "validate_tree", side_effect=_spy_vt):
        k_open = InProcessARBridge(cfg2).knowledge_integrity_check()
    eq((k_open["ok"], k_open["refusalCount"]), (True, 0))
    tc.assertIsInstance(seen_lp[-1], LeafCommit)
    eq(seen_lp[-1].frozen, ())

    # Overview body-citation rule runs only when leaf_publication is enabled via LeafCommit.
    ov_p = _w(mw2 / "onboarding/overview.md", "# Ov\n\n## A\n\nBad [1].\n\n## B\n\nEnd.\n")
    k_r80 = InProcessARBridge(cfg2).knowledge_integrity_check()
    tc.assertTrue(not k_r80["ok"] and k_r80["refusalCount"] >= 1)
    ov_p.unlink()

    # Closed-out leaf forwards exact history tree of recorded memory_content_commit.
    _w(
        mw2 / _HIST,
        canonical_text({"schema": "ar-history/v1", "leaf": _LEAF, "closed": True, "rows": []}),
    )
    _git(mw2, "add", _HIST)
    _git(mw2, "commit", "-q", "-m", "recorded closeout")
    closed_sha = _git(mw2, "rev-parse", "HEAD")
    ct_closed = replace(ct2, closeout_status="completed", memory_content_commit=closed_sha)
    write_contract(ct2.contract_path, ct_closed)
    # Advance HEAD with an unrelated commit so HEAD != closed_sha.
    _w(mw2 / "README-later.md", "later\n")
    _git(mw2, "add", "README-later.md")
    _git(mw2, "commit", "-q", "-m", "post-closeout")
    seen_lp.clear()
    tx_cfg2 = _TxCfg(mw2, ct2.code_worktree, c2.coordination_root, contract=ct_closed)
    with patch.object(ar_br_mod, "validate_tree", side_effect=_spy_vt):
        k_live = InProcessARBridge(cfg2).knowledge_integrity_check()
        with _Tx(tx_cfg2) as tx2:
            scfg2 = replace(cfg2, memory_root=tx2.active_memory_root)
            k_scr = InProcessARBridge(scfg2, transaction=tx2).knowledge_integrity_check()
    eq((k_live["ok"], k_scr["ok"], len(seen_lp)), (True, True, 2))
    for lp in seen_lp:
        tc.assertIsInstance(lp, LeafCommit)
        eq([t.label for t in lp.frozen], [f"history of {closed_sha}"])


def _assert_inprocess_kic(
    tc: unittest.TestCase, root: Path, cpath: Path, cfg: PipelineConfig
) -> None:
    eq = tc.assertEqual
    with tc.subTest("unmocked InProcessARBridge KIC valid, base-less & refused"):
        br = InProcessARBridge(cfg)
        k = br.knowledge_integrity_check()
        eq((k["ok"], k["state"], k["refusalCount"], k["violations"]), (True, "reported", 0, []))
        eq(br.stats.call_counts.get("knowledge_integrity_check"), 1)
        kept = [
            ln for ln in cpath.read_text("utf-8").splitlines() if "memory base" not in ln.lower()
        ]
        nb = _w(root / "contract-no-base.md", "\n".join(kept) + "\n")
        c_nb = replace(cfg, contract_path=nb, out_dir=root / "kic-nb")
        knb = InProcessARBridge(c_nb).knowledge_integrity_check()
        eq((knb["ok"], knb["state"], knb["refusalCount"]), (True, "reported", 0))
        c_bad = replace(cfg, memory_root=root / "missing", out_dir=root / "kic-bad")
        ref = InProcessARBridge(c_bad).knowledge_integrity_check()
        eq(
            (ref["ok"], ref["state"], ref["refusalCount"], ref["reportCount"]),
            (False, "refused", 1, 0),
        )
        tc.assertTrue(ref["violations"] == [] and ref["detail"])

    with tc.subTest("KIC forwards LeafCommit(closed_out_memory(contract)), never HEAD"):
        _assert_inprocess_kic_leaf_commit(tc, root)


def _assert_rollback_and_noop(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, ct: WorktreeContract, td: Path
) -> tuple[Path, str, str]:
    assert ct.memory_worktree is not None
    eq, mw = tc.assertEqual, ct.memory_worktree
    sc = _w(mw / _APP_SC, '{"path":"src/app.py","v":1}\n')
    ck, ctree, mtree = fx.sample_checkpoint(ct, root / "round-1-sc")
    vj, vs = fx.write_repair_verdict_fixture(root, ck, ctree, mtree, td)
    orig = sc.read_bytes()

    def _wh_off(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            _w(sb.cfg.memory_root / "knowledge/invariants/INV-BBB222.json", '{"id":"INV-BBB222"}\n')
            _w(sb.cfg.memory_root / _HIST, hp.read_text(encoding="utf-8"))
        return {"ok": True, "state": "written"}

    with tc.subTest("off-target record, KIC new report & MQC failure leave live untouched"):
        r0 = [dict(subject="INV-AAA111", disposition="changed", effect="clarify", reason="ok")]
        off = (r0, [dict(id="INV-BBB222", kind="invariant", fields={"statement": "sneaky"})], [])
        with (
            _patch_br(cite=_CITE_OK, wh=_wh_off, kic=_kic_ok()),
            patch(f"{_REJ}._execute_rejudgments", return_value=off),
        ):
            roff = _run_rep(cfg, vj, vs, fx.build_full_repair_backend())
        eq(
            (roff.stop_reason, capture_live_tree(mw)),
            ("repair_target_violation", mtree),
            roff.detail,
        )
        eq(sc.read_bytes(), orig)

        cand = _w(root / "coh_kic.json", '{"candidates": []}')
        v1 = dict(rule="R99", path=_APP_SC, field="references.0.targets.0", message="m")
        kics = [_kic_ok([v1]), _kic_ok([v1, {**v1, "field": "references.1.targets.0"}])]

        def _wh_hist(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
            if commit:
                hp_dst = sb.cfg.memory_root / _HIST
                cur = json.loads(hp_dst.read_text(encoding="utf-8")) if hp_dst.is_file() else {}
                inc = json.loads(hp.read_text(encoding="utf-8"))
                by_s = {
                    r["subject"]: r
                    for r in (cur.get("rows") or cur.get("history") or ())
                    if isinstance(r, dict) and r.get("subject")
                }
                for r in inc.get("history") or ():
                    if isinstance(r, dict) and r.get("subject"):
                        by_s[r["subject"]] = r
                _wj(hp_dst, {"rows": list(by_s.values())})
                for rec in inc.get("records") or ():
                    if isinstance(rec, dict) and (rid := str(rec.get("id") or "")):
                        sub = cp_draft.RECORD_SUBDIR_BY_PREFIX.get(rid.partition("-")[0], "records")
                        _wj(sb.cfg.memory_root / "knowledge" / sub / f"{rid}.json", rec)
            return {"ok": True, "state": "written"}

        with _patch_br(cite=_CITE_OK, wh=_wh_hist, mqc=_MQC_OK, coh=_coh_seq(cand, "d"), kic=kics):
            rk = _run_rep(cfg, vj, vs, fx.build_full_repair_backend())
        eq((rk.ok, rk.phases["knowledge_integrity_check"]["newReportCount"]), (False, 1))
        eq((capture_live_tree(mw), sc.read_bytes()), (mtree, orig))

        bmqc = dict(ok=False, blockingCount=1, qualityChecklistStatus="blocked", repairFindings=[])
        with _patch_br(cite=_CITE_OK, wh=_wh_hist, mqc=bmqc, kic=_kic_ok()):
            rm = _run_rep(replace(cfg, max_repair_rounds=0), vj, vs, fx.build_full_repair_backend())
        eq((rm.stop_reason, rm.phases["stop"]["reason"]), ("gate_failed", "mqc_repair_exhausted"))
        eq((capture_live_tree(mw), sc.read_bytes()), (mtree, orig))

    with tc.subTest("zero net progress fails closed with repair_no_progress"):
        nop_card = {"card": _APP_MD, "action": "update", "summary": "noop", "section_edits": []}
        nop_rejudge = {
            "items": [
                {
                    "id": "INV-AAA111",
                    "disposition": "moved",
                    "history_row": {
                        "subject": "INV-AAA111",
                        "disposition": "moved",
                        "reason": "noop",
                    },
                }
            ]
        }
        nop_p = dict(upsert_entries=[], upsert_records=[], upsert_history=[])
        noop = fx.ScriptedBackend([{"items": [nop_card]}, nop_rejudge, nop_p])
        with _patch_br(wh={"ok": True, "state": "written"}, kic=_kic_ok()):
            res = _run_rep(cfg, vj, vs, noop)
        eq((res.stop_reason, noop.closed), ("repair_no_progress", True))
    return vj, vs, mtree


def _assert_receipt_repair_flow(tc: unittest.TestCase, root: Path) -> None:
    eq = tc.assertEqual
    config, tref, ct, td = fx.build_leaf_world(root)
    ck, ctree, mtree = fx.sample_checkpoint(ct, root / "round-1")
    vj, vs = fx.write_repair_verdict_fixture(root, ck, ctree, mtree, td)
    rp, rep, brec, stub = fx.make_repair_receipt_fixture(root, (config, tref, ct), (vj, vs), mtree)

    def _mk_res(ok: bool, stop: str, ckpt: str) -> SimpleNamespace:
        d: dict[str, Any] = dict(ok=ok, state="completed" if ok else "stopped", stop_reason=stop)
        d.update(detail="ok" if ok else "zero", computation_ok=ok, checkpoint_path=ckpt)
        d.update(evidence_flushed=True, inner_seats_archived=True)
        d.update(out_dir=(root / "round-2").as_posix(), counts={"repairRound": 2})
        return SimpleNamespace(**d)

    def _run_rec(obj: Any, *, deliver: bool = False) -> tuple[int, Any]:
        _wj(rp, brec)
        with ExitStack() as st:
            st.enter_context(patch(f"{_CE}.load_agentic_settings", return_value=stub))
            st.enter_context(patch(f"{_CE}.build_backend", return_value=fx.ScriptedBackend([])))
            mr = st.enter_context(patch(f"{_CE}.run_scoped_review_repair", return_value=obj))
            if deliver:
                dlv = dict(handoffDelivered=True, deliveryState="delivered", pendingDelivery=None)
                st.enter_context(patch(f"{_CE}.deliver_candidate_to_reviewer", return_value=dlv))
            return execute_pipeline_receipt(rp, repair_verdict_path=vj), mr

    with tc.subTest("failed & completed R2+ receipts"):
        eq(_run_rec(_mk_res(False, "repair_no_progress", ""))[0], 1)
        tc.assertIn("## Prior Rounds", rep.read_text(encoding="utf-8"))
        rc, mr = _run_rec(_mk_res(True, "completed", ck.as_posix()), deliver=True)
        txt = rep.read_text(encoding="utf-8")
        eq((rc, mr.call_args.kwargs["expected_verdict_sha256"]), (0, vs))
        tc.assertTrue("## Prior Rounds" in txt and "Post-MQC checkpoint" in txt)


def _assert_tx_parity_and_id_preservation(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm = tc.assertEqual, w.live_mem
    with tc.subTest("dirty tracked & untracked parity without mutating HEAD/index"):
        db, ub = b"# Index\ndirty tracked edit\n", b"exact untracked bytes\nline 2\n"
        (lm / "INDEX.md").write_bytes(db)
        (lm / "notes_untracked.txt").write_bytes(ub)

        def _gs() -> tuple[str, str, str]:
            return (
                _git(lm, "rev-parse", "HEAD"),
                _git(lm, "write-tree"),
                _git(lm, "status", "--porcelain"),
            )

        snap = _gs()
        with _Tx(w.tx_cfg) as tx:
            am = tx.active_memory_root
            eq((tx.pre_tree, am.is_relative_to(lm)), (_cap(lm), False))
            eq((am / "INDEX.md").read_bytes(), db)
            eq((am / "notes_untracked.txt").read_bytes(), ub)
            tc.assertTrue(tx.candidate_delta().is_empty)
            eq(_gs(), snap)
        (lm / "notes_untracked.txt").unlink()
        _git(lm, "checkout", "--", "INDEX.md")

    with tc.subTest("randomized writer ID materializes once and promotes byte-for-byte"):
        loc = {"kind": "symbol", "name": "extra"}
        tgt = [dict(path="src/app.py", locator=loc, role="primary-authority", rationale="Defines.")]
        scp = dict(applicability="Whenever extra() is called.", conditions=[], exclusions=[])
        adm = dict(criteria=["prevents_costly_mistake"], justification="Callers depend on ok.")
        e0: dict[str, Any] = {"id": "ent-new", "title": "Extra marker"}
        e0.update(
            statement="extra() returns 'ok'.", scope=scp, admission=adm, target=tgt, proofs=[]
        )
        hp = _wj(w.root / "new_inv_handoff.json", dict(entries=[e0], records=[], history=[]))
        with _Tx(w.tx_cfg) as tx:
            sb, am = w.sb(tx), tx.active_memory_root
            tc.assertFalse(sb.refresh_briefs)
            rep = sb.write_handoff(hp, commit=True)
            eq((rep.get("ok"), rep.get("state")), (True, "written"))
            sinvs = sorted((am / "knowledge/invariants").glob("INV-*.json"))
            eq(len(sinvs), 1)
            irel = sinvs[0].relative_to(am).as_posix()
            mid = json.loads(sinvs[0].read_text(encoding="utf-8"))["id"]
            sib, ssb = sinvs[0].read_bytes(), (am / _APP_SC).read_bytes()
            tc.assertFalse((lm / "knowledge/invariants").exists() or (lm / "briefs").exists())
            tc.assertTrue({irel, _APP_SC}.issubset(tx.promote_delta().written))
        linvs = sorted((lm / "knowledge/invariants").glob("INV-*.json"))
        eq((len(linvs), linvs[0].relative_to(lm).as_posix()), (1, irel))
        eq((json.loads(linvs[0].read_text())["id"], linvs[0].read_bytes()), (mid, sib))
        eq((lm / _APP_SC).read_bytes(), ssb)


def _assert_tx_cas_and_pruning(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm, sp, CO = tc.assertEqual, w.live_mem, w.scratch_parent, CoherencePublicationOutcome
    with tc.subTest("CAS refusal preserves concurrent external live edits byte-for-byte"):
        ec, ef = b"# app.py\n\nCONCURRENT EXTERNAL EDIT\n", b"external concurrent\n"
        calls = {"mqc": 0, "coh": 0}
        with _Tx(w.tx_cfg) as tx:
            (tx.active_memory_root / _APP_MD).write_bytes(b"SCRATCH EDIT\n")
            (tx.active_memory_root / "scratch_only.md").write_bytes(b"scratch\n")
            (lm / _APP_MD).write_bytes(ec)
            (lm / "concurrent_ext.md").write_bytes(ef)
            with tc.assertRaises(HarnessAbort) as ed:
                tx.promote_delta()
            tx.staged_coherence_publish = {"judgments": []}
            ep = _pub_abort(
                tc,
                tx,
                run_live_mqc=lambda: (calls.update(mqc=1), dict(_MQC_OK))[1],
                publish_live_coherence=lambda _p: (calls.update(coh=1), (CO.PUBLISHED, {}))[1],
            )
            eq((ed.exception.stop_reason, ep), (StopReason.CHECKPOINT_DRIFT,) * 2)
        eq((calls, (lm / _APP_MD).read_bytes()), ({"mqc": 0, "coh": 0}, ec))
        eq((lm / "concurrent_ext.md").read_bytes(), ef)
        tc.assertFalse((lm / "scratch_only.md").exists() or (lm / "briefs").exists())

    with tc.subTest("dead-PID scratch pruning and guaranteed finally worktree cleanup"):
        dd = sp / "tx-99999999-deadbeef"
        ld, od = sp / f"tx-{os.getpid()}-livekeep", sp / "unrelated-dir"
        for d in (dd, ld, od):
            _w(d / "marker", "x")
        eq(wt_mod.prune_dead_pid_scratches(sp, live_memory_root=lm, coordination_root=w.coord), 1)
        tc.assertTrue(not dd.exists() and ld.is_dir() and od.is_dir())
        ad = sp / "tx-99999999-autoprune"
        ad.mkdir(parents=True, exist_ok=True)
        bw = _wt_paths(lm)
        with _Tx(w.tx_cfg) as tok:
            okr = tok.scratch_root
            assert okr is not None
            tc.assertTrue(not ad.exists() and len(_wt_paths(lm)) == len(bw) + 1)
        eq((_wt_paths(lm), okr.exists()), (bw, False))
        er: Path | None = None
        with tc.assertRaises(RuntimeError), _Tx(w.tx_cfg) as te:
            er = te.scratch_root
            raise RuntimeError("simulated abort")
        assert er is not None
        eq((_wt_paths(lm), er.exists()), (bw, False))


def _seed_raise_decision(lm: Path, inv_id: str, dec_id: str) -> None:
    _w(
        lm / f"knowledge/invariants/{inv_id}-rule.json",
        canonical_text(
            {
                "schema": "ar-invariant/v1",
                "id": inv_id,
                "revision": 1,
                "status": "accepted",
                "statement": "Base invariant.",
                "applicability": "Always.",
                "conditions": [],
                "exclusions": [],
                "supersedes": [],
                "admission": {
                    "criteria": ["prevents_costly_mistake"],
                    "justification": "Base invariant for reconsideration.",
                },
                "origin": {"task": "261210-DM", "leaf": _LEAF},
            }
        ),
    )
    _w(
        lm / f"knowledge/decisions/{dec_id}-choice.json",
        canonical_text(
            {
                "schema": "ar-decision/v1",
                "id": dec_id,
                "revision": 1,
                "status": "active",
                "context": "Choice subject to reconsideration.",
                "alternatives": [
                    {"option": "Keep", "status": "chosen", "reason": "Baseline."},
                    {
                        "option": "Switch",
                        "status": "rejected",
                        "reason": "Too costly.",
                        "reconsider_when": "Cost drops.",
                    },
                ],
                "consequences": ["Follows baseline."],
                "decider": "developer",
                "supersedes": [],
                "links": [
                    {"relation": "explains", "target": inv_id},
                    {"relation": "reconsider_on", "target": inv_id, "alternative": 1},
                ],
                "admission": {
                    "criteria": ["real_alternatives"],
                    "justification": "Weighed alternatives.",
                },
                "origin": {"task": "261210-DM", "leaf": _LEAF},
            }
        ),
    )
    _git(lm, "add", "knowledge/")
    _git(lm, "commit", "-q", "-m", "seed decision for raise test")


def _assert_staged_raise_flush_and_rollback(
    tc: unittest.TestCase, w: _TxWorld, subj: str, dec_id: str, rp2: Path
) -> None:
    eq, lm, CO = tc.assertEqual, w.live_mem, CoherencePublicationOutcome
    leaf_doc = w.contract.task_root / "01_leaf.json"
    leaf_md = leaf_doc.with_suffix(".md")
    before_task, pre_tree = leaf_doc.read_bytes(), _cap(lm)

    # Flush refusal rolls back live memory atomically and never runs coherence.
    coh_called: list[bool] = []
    with _Tx(w.tx_cfg) as tx:
        tc.assertTrue(w.sb(tx).write_handoff(rp2, commit=True)["ok"])
        assert tx.open_questions_port is not None
        tx.staged_coherence_publish = {
            "semantic_requirement_revision": "r1",
            "delivery_attempt": "a1",
            "judgments": [],
        }
        with (
            patch.object(
                type(tx.open_questions_port),
                "append_many",
                return_value="task_doc busy",
            ),
            tc.assertRaises(HarnessAbort) as ferr,
        ):
            _Pub().promote_and_finalize(
                tx,
                run_live_mqc=lambda: dict(_MQC_OK),
                publish_live_coherence=lambda _p: (
                    coh_called.append(True),
                    (CO.PUBLISHED, {"ok": True}),
                )[1],
                refresh_briefs=False,
            )
        eq(ferr.exception.stop_reason, StopReason.MQC_REPAIR_EXHAUSTED)
        eq(
            (coh_called, tx.promoted, _cap(lm), leaf_doc.read_bytes()),
            ([], False, pre_tree, before_task),
        )

    # Successful promote_and_finalize runs MQC before flush, then flushes openQuestions before
    # coherence so coherence sees the final task bytes, and records keys + external paths.
    gate_saw_untouched: list[bool] = []
    with _Tx(w.tx_cfg) as tx:
        wres = w.sb(tx).write_handoff(rp2, commit=True)
        tc.assertTrue(wres["ok"])
        key = wres["questionsStaged"][0]
        tx.staged_coherence_publish = {
            "semantic_requirement_revision": "r1",
            "delivery_attempt": "a1",
            "judgments": [],
        }
        pub = _Pub().promote_and_finalize(
            tx,
            run_live_mqc=lambda: (
                gate_saw_untouched.append(leaf_doc.read_bytes() == before_task),
                dict(_MQC_OK),
            )[1],
            publish_live_coherence=lambda _p: (
                gate_saw_untouched.append(leaf_doc.read_bytes() == before_task),
                (CO.PUBLISHED, {"ok": True}),
            )[1],
            refresh_briefs=False,
        )
        eq((gate_saw_untouched, pub.questions_published), ([True, False], (key,)))
        expected_ext = {leaf_doc.as_posix(), leaf_md.as_posix()}
        eq(set(pub.questions_external_written), expected_ext)
        summary = pub.to_summary()
        eq((summary["questionsPublished"], set(summary["externalWritten"])), ([key], expected_ext))
    flushed_qs = json.loads(leaf_doc.read_text(encoding="utf-8")).get("openQuestions") or []
    tc.assertTrue(any(subj in str(q) and "Cost dropped v2." in str(q) for q in flushed_qs))
    dec_after = json.loads(
        (lm / f"knowledge/decisions/{dec_id}-choice.json").read_text(encoding="utf-8")
    )
    eq(dec_after["status"], "under_reconsideration")


def _prepare_atomic_coh_raise_world(root: Path) -> tuple[_TxWorld, str, str, Path]:
    w = _build_tx_world(root)
    dec_id = "DEC-CA5E02"
    subj = f"reconsider:{dec_id}#1"
    _seed_raise_decision(w.live_mem, "INV-BA5E02", dec_id)
    _w(
        w.live_mem / "onboarding/overview.md",
        "# Demo Overview\n\n## Purpose\n\nDemo fixture repository.\n",
    )
    _git(w.live_mem, "add", "onboarding/overview.md")
    _git(w.live_mem, "commit", "-q", "-m", "valid overview for coherence gate")
    # Advance the leaf's recorded memory base to the seeded commit so seeded records belong
    # to the base and only the code edit on src/app.py enters the leaf's knowledge gate.
    new_mem_base = _git(w.live_mem, "rev-parse", "HEAD")
    _git(w.live_mem, "update-ref", "refs/heads/main", new_mem_base)
    _git(w.live_mem, "update-ref", "refs/remotes/origin/main", new_mem_base)
    updated_ct = replace(w.contract, memory_base_commit=new_mem_base)
    write_contract(w.contract.contract_path, updated_ct)
    w = replace(w, contract=updated_ct, tx_cfg=replace(w.tx_cfg, contract=updated_ct))
    write_curator_task_topology(w.contract)
    sp_p = w.coord / "tasks" / w.contract.repo_name / "sprint/task.json"
    _wj(sp_p, {**json.loads(sp_p.read_text("utf-8")), "integrationBranch": "sprint-int"})
    tr = w.contract.task_root
    (tr / "master.json").unlink(missing_ok=True)
    ldoc = json.loads((tr / "01_leaf.json").read_text("utf-8"))
    (tr / "01_leaf.json").unlink(missing_ok=True)
    leaf_doc = _wj(tr / f"{_LEAF}.json", {**ldoc, "slug": _LEAF, "master": "task.md"})
    _w(tr / f"{_LEAF}.md", "# Demo Leaf\n")
    loc_mod.publish_new_lifecycle_operation_location(
        w.contract, contract_text=w.contract.contract_path.read_text("utf-8")
    )
    return w, dec_id, subj, leaf_doc


def _stage_real_raise_and_coh(
    tc: unittest.TestCase, tx: _Tx, w: _TxWorld, subj: str, evidence_ref: str
) -> tuple[list[dict[str, Any]], str]:
    sb = w.sb(tx)
    mqc_pre = sb.memory_quality_check()
    wl_items = [
        it
        for it in (mqc_pre.get("knowledgeWorklist") or {}).get("items") or ()
        if isinstance(it, dict)
    ]
    unexplained_by_trace: dict[str, list[str]] = {}
    for it in wl_items:
        if it.get("kind") in {"unexplained_hunk", "unexplained_file"}:
            tsubj = ((it.get("facts") or {}).get("onboardingTrace") or {}).get("subject")
            if isinstance(tsubj, str) and isinstance(it.get("id"), str):
                unexplained_by_trace.setdefault(tsubj, []).append(it["id"])
    history_rows: list[dict[str, Any]] = [
        {"subject": subj, "disposition": "raise", "reason": "Threshold met."}
    ]
    for it in wl_items:
        if it.get("kind") == "onboarding_trace" and isinstance(it.get("subject"), str):
            tsubj = it["subject"]
            ids = [it["id"], *unexplained_by_trace.get(tsubj, ())]
            history_rows.append(
                {
                    "subject": tsubj,
                    "disposition": "no_impact",
                    "reason": "Card remains accurate.",
                    "items": ids,
                }
            )
    rp = _wj(
        w.root / "raise-atomic-resolved.json",
        {"entries": [], "records": [], "history": history_rows},
    )
    wres = sb.write_handoff(rp, commit=True)
    tc.assertTrue(wres["ok"], wres)
    key = wres["questionsStaged"][0]
    cp = str(w.cfg.contract_path)
    prep = sb.curator_coherence({"action": "prepare", "contract_path": cp})
    tc.assertTrue(prep["ok"], prep)
    cands = json.loads(Path(prep["candidatesPath"]).read_text("utf-8"))["candidates"]
    tc.assertTrue(cands)
    bj = dict(
        disposition="reconciled", rationale="Verified against task doc.", evidenceRef=evidence_ref
    )
    req: dict[str, Any] = dict(
        action="publish",
        contract_path=cp,
        delivery_attempt="attempt-1",
        semantic_requirement_revision="rev-1",
        expected_prepared_binding_digest=prep["preparedBindingDigest"],
        judgments=[{**c, **bj} for c in cands],
    )
    pub_s = sb.curator_coherence(req)
    tc.assertTrue(pub_s["ok"], pub_s)
    return cands, key


def _assert_atomic_raise_refusal_cases(tc: unittest.TestCase, base: Path) -> None:
    eq = tc.assertEqual
    for label, pre_canon in (
        ("real staged coherence + task_doc refusal with absent canonical", None),
        (
            "real staged coherence + task_doc refusal with pre-existing canonical",
            b'{"prior":"canonical-authority"}\n',
        ),
    ):
        with tc.subTest(label):
            slug = "absent-canon" if pre_canon is None else "pre-canon"
            w, _dec, subj, leaf_doc = _prepare_atomic_coh_raise_world(base / slug)
            cpaths = ccp.curator_coherence_paths(w.contract)
            qpair = (
                w.contract.worktree_group / "reports/curator-memory-quality.md",
                w.contract.worktree_group / "reports/curator-memory-quality.json",
            )
            prior_q_bytes: tuple[bytes, bytes] | None = None
            if pre_canon is not None:
                cpaths.canonical.parent.mkdir(parents=True, exist_ok=True)
                cpaths.canonical.write_bytes(pre_canon)
                prior_q_att = write_curator_attestation(w.contract, source_candidates=[])
                prior_q_bytes = (qpair[0].read_bytes(), prior_q_att.read_bytes())
            before_task, pre_tree = leaf_doc.read_bytes(), _cap(w.live_mem)
            live_br = InProcessARBridge(w.cfg)
            with _Tx(w.tx_cfg) as tx:
                cands, _key = _stage_real_raise_and_coh(tc, tx, w, subj, f"task:{_LEAF}.json")
                live_br.bind_active_transaction(tx)
                assert tx.open_questions_port is not None
                try:
                    with (
                        patch.object(
                            type(tx.open_questions_port),
                            "append_many",
                            return_value="task_doc refused",
                        ),
                        tc.assertRaises(HarnessAbort),
                    ):
                        _Pub().promote_and_finalize(
                            tx,
                            run_live_mqc=lambda ct=w.contract, cs=cands: (
                                write_curator_attestation(ct, source_candidates=cs),
                                dict(_MQC_OK),
                            )[1],
                            publish_live_coherence=live_br.publish_coherence_live,
                            refresh_briefs=False,
                        )
                finally:
                    live_br.bind_active_transaction(None)
            eq((_cap(w.live_mem), leaf_doc.read_bytes()), (pre_tree, before_task))
            if pre_canon is None:
                tc.assertFalse(cpaths.canonical.exists())
                tc.assertFalse(any(p.exists() for p in qpair))
            else:
                eq(cpaths.canonical.read_bytes(), pre_canon)
                eq((qpair[0].read_bytes(), qpair[1].read_bytes()), prior_q_bytes)


def _assert_atomic_raise_cited_task_success(tc: unittest.TestCase, root: Path) -> None:
    eq, CO = tc.assertEqual, CoherencePublicationOutcome
    w, dec_id, subj, leaf_doc = _prepare_atomic_coh_raise_world(root)
    live_br = InProcessARBridge(w.cfg)
    with _Tx(w.tx_cfg) as tx:
        cands, key = _stage_real_raise_and_coh(tc, tx, w, subj, f"task:{_LEAF}.json")
        live_br.bind_active_transaction(tx)
        try:
            pub = _Pub().promote_and_finalize(
                tx,
                run_live_mqc=lambda: (
                    write_curator_attestation(w.contract, source_candidates=cands),
                    dict(_MQC_OK),
                )[1],
                publish_live_coherence=live_br.publish_coherence_live,
                refresh_briefs=False,
            )
        finally:
            live_br.bind_active_transaction(None)
    eq(pub.coherence_outcome, CO.PUBLISHED)
    eq(pub.questions_published, (key,))
    expected_ext = {leaf_doc.as_posix(), leaf_doc.with_suffix(".md").as_posix()}
    eq(set(pub.questions_external_written), expected_ext)
    eq(pub.to_summary()["questionsPublished"], [key])
    eq(set(pub.to_summary()["externalWritten"]), expected_ext)
    val = live_br.curator_coherence(
        {"action": "validate", "contract_path": str(w.cfg.contract_path)}
    )
    eq((val.get("ok"), val.get("state")), (True, "valid"), val)
    qs = json.loads(leaf_doc.read_text(encoding="utf-8")).get("openQuestions") or []
    tc.assertTrue(any(subj in str(q) and "Threshold met." in str(q) for q in qs), qs)
    dec_after = json.loads(
        (w.live_mem / f"knowledge/decisions/{dec_id}-choice.json").read_text(encoding="utf-8")
    )
    eq(dec_after["status"], "under_reconsideration")


def _assert_atomic_raise_coherence_end_to_end(tc: unittest.TestCase, base: Path) -> None:
    from agents_remember.application.worktree_services import (  # noqa: PLC0415
        bind_worktree_services,
        build_default_worktree_services,
    )

    bind_worktree_services(build_default_worktree_services())
    _assert_atomic_raise_refusal_cases(tc, base)
    with tc.subTest(
        "success with staged raise + coherence citing task:<leaf>.json validates current"
    ):
        _assert_atomic_raise_cited_task_success(tc, base / "success-cited-task")


def _assert_tx_raise_and_busy_lease(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm = tc.assertEqual, w.live_mem
    with tc.subTest(
        "retired allow_developer_raise, scratch-safe staged openQuestions & busy lease"
    ):
        tc.assertFalse(hasattr(w.cfg, "allow_developer_raise"))
        dec_id = "DEC-CA5E01"
        subj = f"reconsider:{dec_id}#1"
        _seed_raise_decision(lm, "INV-BA5E01", dec_id)
        leaf_doc = w.contract.task_root / "01_leaf.json"
        raw_leaf = json.loads(leaf_doc.read_text(encoding="utf-8"))
        raw_leaf.pop("master", None)
        _wj(leaf_doc, raw_leaf)
        before_task, pre_tree = leaf_doc.read_bytes(), _cap(lm)
        rp1 = _wj(
            w.root / "raise-v1.json",
            {
                "entries": [],
                "records": [],
                "history": [
                    {"subject": subj, "disposition": "raise", "reason": "Cost dropped v1."}
                ],
            },
        )
        rp2 = _wj(
            w.root / "raise-v2.json",
            {
                "entries": [],
                "records": [],
                "history": [
                    {"subject": subj, "disposition": "raise", "reason": "Cost dropped v2."}
                ],
            },
        )

        # Direct live dry-run (commit=False) validates via check() with zero disk writes.
        dry = InProcessARBridge(w.cfg).write_handoff(rp1, commit=False)
        eq((dry["ok"], dry["state"]), (True, "planned"), dry)
        eq((leaf_doc.read_bytes(), _cap(lm)), (before_task, pre_tree))

        # Scratch write_handoff stages latest-per-key with zero live task.json mutation; rollback leaves clean.
        with _Tx(w.tx_cfg) as tx:
            r1 = w.sb(tx).write_handoff(rp1, commit=True)
            eq(
                (
                    r1["ok"],
                    r1["state"],
                    r1["questionsPublished"],
                    r1["writeManifest"]["external_written"],
                ),
                (True, "written", [], []),
            )
            eq(len(tx.staged_open_questions), 1)
            key = next(iter(tx.staged_open_questions))
            eq(r1["questionsStaged"], [key])
            tc.assertTrue(any("staged (deferred until promotion)" in n for n in r1["notes"]))
            tc.assertFalse(any("published" in n for n in r1["notes"]))
            tc.assertIn("Cost dropped v1.", tx.staged_open_questions[key])
            eq(leaf_doc.read_bytes(), before_task)
            r2 = w.sb(tx).write_handoff(rp2, commit=True)
            eq(
                (r2["ok"], r2["state"], r2["questionsPublished"], r2["questionsStaged"]),
                (True, "written", [], [key]),
            )
            eq(len(tx.staged_open_questions), 1)
            tc.assertIn("Cost dropped v2.", tx.staged_open_questions[key])
            eq(leaf_doc.read_bytes(), before_task)
        eq((leaf_doc.read_bytes(), _cap(lm)), (before_task, pre_tree))

        _assert_staged_raise_flush_and_rollback(tc, w, subj, dec_id, rp2)

        lp, bw = w.root / "busy-lease-scratches", _wt_paths(lm)
        lp.mkdir(parents=True, exist_ok=True)
        held = try_file_lease(
            curation_lease.curation_lease_path(w.coord, lm), curation_lease.LEASE_RESOURCE_NAME
        )
        assert held is not None
        bcfg = replace(w.tx_cfg, scratch_parent=lp)
        try:
            with tc.assertRaises(HarnessAbort) as berr, _Tx(bcfg):
                pass
            eq(
                (berr.exception.stop_reason, list(lp.iterdir()), _wt_paths(lm)),
                (StopReason.BACKEND_ERROR, [], bw),
            )
        finally:
            held.close()
        with _Tx(bcfg) as ta:
            tc.assertTrue(ta.active_memory_root.is_dir())


def _assert_f01_fsync_and_after_finalize(tc: unittest.TestCase, base: Path) -> None:
    eq, CO = tc.assertEqual, CoherencePublicationOutcome
    with tc.subTest("F01 concurrent save during os.fsync (existing + new) & after_finalize"):
        root, mem = base / "fsync", base / "fsync/memory"
        _init_git(mem, {"card.md": "base"})
        cfg = _TxCfg(mem, root / "code", root / "coord")
        dst, new_dst, real_fsync = mem / "card.md", mem / "new.md", os.fsync

        def _race(target: Path, payload: bytes) -> Any:
            def _fn(fd: int) -> None:
                real_fsync(fd)
                if os.readlink(f"/proc/self/fd/{fd}").endswith(".tx-tmp"):
                    target.write_bytes(payload)

            return _fn

        for tgt, cand, ext in (
            (dst, "candidate", b"external save"),
            (new_dst, "cand-new", b"ext-new"),
        ):
            with _Tx(cfg) as tx, patch.object(os, "fsync", _race(tgt, ext)):
                _w(tx.active_memory_root / tgt.name, cand)
                eq(_pub_abort(tc, tx), StopReason.CHECKPOINT_DRIFT)
            eq((tgt.read_bytes(), list(mem.glob("*.tx-tmp"))), (ext, []))

        dst.write_text("base", encoding="utf-8")
        new_dst.unlink()
        ptr, att, p_ok = _w(root / "ptr", "base"), _w(root / "att", "base"), (CO.PUBLISHED, {})
        with _Tx(cfg) as tx:
            _w(tx.active_memory_root / "card.md", "cand-hook")
            tx.staged_coherence_publish = {"judgments": []}
            kw: dict[str, Any] = dict(
                run_live_mqc=lambda: (att.write_text(dst.read_text()), {"ok": True})[1],
                publish_live_coherence=lambda _p: (ptr.write_text(dst.read_text()), p_ok)[1],
                after_finalize=lambda _p: (_ for _ in ()).throw(OSError("ckpt failed")),
            )
            with tc.assertRaises(OSError):
                _Pub().promote_and_finalize(tx, refresh_briefs=False, **kw)
            eq((tx.promoted, tx.last_publication), (False, None))
            eq((dst.read_text(), ptr.read_text(), att.read_text()), ("base", "base", "base"))


def _assert_f01_renameat2_races(tc: unittest.TestCase, cfg: Any, mem: Path) -> None:
    eq, dst, drop = tc.assertEqual, mem / "card.md", mem / "drop.md"
    r2, rep = pub_mod._renameat2, os.replace

    def _atomic_ext(p: Path, data: bytes) -> None:
        alt = p.with_name(".ext-compete.tmp")
        alt.write_bytes(data)
        rep(alt, p)

    for fn, ext in ((lambda p, b: p.write_bytes(b), b"ext-inplace"), (_atomic_ext, b"ext-replace")):
        dst.write_text("base", encoding="utf-8")
        hit = [False]

        def _ex(
            s: Path, d: Path, fl: int, _fn: Any = fn, _b: bytes = ext, _h: list[bool] = hit
        ) -> None:
            if d == dst and fl == pub_mod._RENAME_EXCHANGE and not _h[0]:
                _h[0] = True
                _fn(dst, _b)
            r2(s, d, fl)

        with _Tx(cfg) as tx, patch.object(pub_mod, "_renameat2", _ex):
            _w(tx.active_memory_root / "card.md", "candidate")
            eq(_pub_abort(tc, tx), StopReason.CHECKPOINT_DRIFT)
        eq((dst.read_bytes(), list(mem.glob("*.tx-tmp"))), (ext, []))

    dst.write_text("base", encoding="utf-8")
    hit_d = [False]

    def _del(s: Path, d: Path, fl: int) -> None:
        if s == drop and fl == pub_mod._RENAME_NOREPLACE and not hit_d[0]:
            hit_d[0] = True
            drop.write_bytes(b"ext-keep")
        r2(s, d, fl)

    with _Tx(cfg) as tx, patch.object(pub_mod, "_renameat2", _del):
        (tx.active_memory_root / "drop.md").unlink()
        eq(_pub_abort(tc, tx), StopReason.CHECKPOINT_DRIFT)
    eq((drop.read_bytes(), list(mem.glob("*.tx-del"))), (b"ext-keep", []))


def _assert_f01_renameat2_enosys(tc: unittest.TestCase, base: Path) -> None:
    eq, SR = tc.assertEqual, StopReason
    with tc.subTest("F01 renameat2 exchange/delete races & ENOSYS fail-closed"):
        root, mem = base / "r2", base / "r2/memory"
        _init_git(mem, {"card.md": "base", "drop.md": "base"})
        cfg, dst = _TxCfg(mem, root / "code", root / "coord"), mem / "card.md"
        _assert_f01_renameat2_races(tc, cfg, mem)
        enosys, rep, hits = OSError(errno.ENOSYS, "enosys"), os.replace, []

        def _spy(s: Any, d: Any) -> None:
            if Path(d) == mem / "new.md":
                hits.append(Path(d))
            rep(s, d)

        with (
            _Tx(cfg) as tx,
            patch.object(os, "link", side_effect=OSError(errno.EPERM, "no link")),
            patch.object(pub_mod, "_renameat2", side_effect=enosys),
            patch.object(os, "replace", _spy),
        ):
            _w(tx.active_memory_root / "new.md", "cand-new")
            eq(_pub_abort(tc, tx), SR.SCHEMA_OR_REGISTRY_DRIFT)
        eq(((mem / "new.md").exists(), hits, list(mem.glob("*.tx-tmp"))), (False, [], []))
        with _Tx(cfg) as tx, patch.object(pub_mod, "_renameat2", side_effect=enosys):
            _w(tx.active_memory_root / "card.md", "cand-enosys")
            eq((_pub_abort(tc, tx), dst.read_text()), (SR.SCHEMA_OR_REGISTRY_DRIFT, "base"))


def _assert_promotion_safety_and_sigterm(tc: unittest.TestCase, base: Path) -> None:
    eq = tc.assertEqual
    for n in (2, 20):
        with tc.subTest(f"failure-safe promotion, same_file & SIGTERM N={n}"):
            root, mem = base / f"probe-{n}", base / f"probe-{n}/memory"
            _init_git(mem, {f"{i:03}.md": "base" for i in range(n)})
            exp = {
                "second_write": ("OSError", 0, "base", "base", [], 0, 0),
                "mqc": ("HarnessAbort", 0, "base", "base", ["mqc"], 0, 0),
                "sigterm": ("TerminationRequested", n, "candidate", "candidate", ["mqc"], 0, 0),
                "external": ("HarnessAbort", 0, "base", "external", [], 0, 0),
                "same_file": ("HarnessAbort", 0, "external", "base", [], 0, 0),
            }
            for sc, want in exp.items():
                eq(fx.run_tx_probe(root, mem, n, sc), want, f"N={n} {sc}")
    _assert_f01_fsync_and_after_finalize(tc, base)
    _assert_f01_renameat2_enosys(tc, base)

    with tc.subTest("pre-promote SIGTERM, untouched edit & frozen-delta immutability"):
        root, mem = base / "extra", base / "extra/memory"
        _init_git(mem, {"a.md": "base-a", "untouched.md": "base-u"})
        cfg = _TxCfg(mem, root / "code", root / "coord")
        with _Tx(cfg) as tx, curation_lease.sigterm_guard():
            _w(tx.active_memory_root / "a.md", "cand-a")
            curation_lease._SIGTERM_STATE.sigterm_received = True
            with tc.assertRaises(curation_lease.TerminationRequested):
                _Pub().promote_and_finalize(tx, refresh_briefs=False)
        eq((mem / "a.md").read_text(), "base-a")

        orig = wt_mod._atomic_copy_file

        def _edit_u(src: Path, dst: Path) -> None:
            orig(src, dst)
            _w(mem / "untouched.md", "ext-u")

        with _Tx(cfg) as tx, patch.object(wt_mod, "_atomic_copy_file", _edit_u):
            _w(tx.active_memory_root / "a.md", "cand-a")
            eq(_pub_abort(tc, tx), StopReason.CHECKPOINT_DRIFT)
        eq(((mem / "a.md").read_text(), (mem / "untouched.md").read_text()), ("base-a", "ext-u"))

        _w(mem / "untouched.md", "base-u")
        with _Tx(cfg) as tx:
            _w(tx.active_memory_root / "a.md", "pinned-v1")
            tx.freeze_validated_delta()
            _w(tx.active_memory_root / "a.md", "mutated-after")
            pub = _Pub().promote_and_finalize(tx, refresh_briefs=False)
            eq(((mem / "a.md").read_text(), pub.live_memory_tree), ("pinned-v1", _cap(mem)))


def _assert_dirty_onboarding_route_index(tc: unittest.TestCase, base: Path) -> None:
    eq, cj = (
        tc.assertEqual,
        dict(schema="ar-onboarding-file/v1", path="README.md", references={}, realizes=[]),
    )
    with tc.subTest("F03 pre-existing dirty onboarding sidecar + non-onboarding delta refreshes"):
        _code, mem3, tcfg, _ri = fx.make_route_index_world(base / "dirty-ri")
        eq(_ri(mem3).built_indexes, ["overview.index.json"])
        _wj(mem3 / "onboarding/README.md.json", cj)
        stale_log: list[list[str]] = []
        with _Tx(tcfg) as tx:
            _w(tx.active_memory_root / "other.md", "unrelated")
            _ri(tx.active_memory_root, build_route_indexes)
            eq(
                (_ri(tx.active_memory_root).stale_indexes, tx.candidate_delta().changed_paths),
                ([], ("other.md",)),
            )

            def _fin() -> dict[str, Any]:
                st = list(_ri(mem3).stale_indexes)
                stale_log.append(st)
                return {"ok": not st, "blockingCount": len(st)}

            pub = _Pub().promote_and_finalize(tx, refresh_briefs=False, run_live_mqc=_fin)
        eq((stale_log, pub.route_indexes_refreshed), ([[]], ("onboarding/overview.index.json",)))
        with _Tx(tcfg) as tx2:
            _w(tx2.active_memory_root / "other2.md", "clean-warm")
            pub2 = _Pub().promote_and_finalize(tx2, refresh_briefs=False)
        eq((pub2.route_indexes_refreshed, _ri(mem3).stale_indexes), ((), []))


def _assert_live_route_index_refresh_and_rollback(tc: unittest.TestCase, base: Path) -> None:
    eq, cj = (
        tc.assertEqual,
        dict(schema="ar-onboarding-file/v1", path="README.md", references={}, realizes=[]),
    )
    with tc.subTest("warm live route index refreshed before MQC and rolled back on failure"):
        _code, mem2, tcfg, _ri = fx.make_route_index_world(base / "ri")
        eq(_ri(mem2).built_indexes, ["overview.index.json"])
        with _Tx(tcfg) as tx:
            _wj(tx.active_memory_root / "onboarding/README.md.json", cj)
            _ri(tx.active_memory_root, build_route_indexes)
            _pub_abort(tc, tx, run_live_mqc=lambda: {"ok": False, "blockingCount": 1})
        eq(((mem2 / "onboarding/README.md.json").exists(), _ri(mem2).stale_indexes), (False, []))

        stale_log: list[list[str]] = []
        with _Tx(tcfg) as tx:
            _wj(tx.active_memory_root / "onboarding/README.md.json", cj)
            _ri(tx.active_memory_root, build_route_indexes)

            def _fin2() -> dict[str, Any]:
                st = list(_ri(mem2).stale_indexes)
                stale_log.append(st)
                return {"ok": not st, "blockingCount": len(st)}

            pub2 = _Pub().promote_and_finalize(tx, refresh_briefs=False, run_live_mqc=_fin2)
        eq(
            (stale_log, pub2.to_summary()["routeIndexesRefreshed"]),
            ([[]], ["onboarding/overview.index.json"]),
        )
        tc.assertTrue((mem2 / "onboarding/README.md.json").is_file())


def _assert_scratch_mqc_isolation_and_typed_worklist(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm = tc.assertEqual, w.live_mem
    ebad, eok = _entities_doc("src/ghost.py"), _entities_doc("src/app.py")
    with tc.subTest("scratch MQC isolates entities.md both ways, onboarding trace & typed F14"):
        _w(lm / "onboarding/entities.md", ebad)
        pre = _surface(w.contract)
        with _Tx(w.tx_cfg) as tx:
            _w(tx.active_memory_root / "onboarding/entities.md", eok)
            mf = w.sb(tx).memory_quality_check()
            rfs = mf.get("repairFindings", [])
            eq([f for f in rfs if f.get("check") == "entity-evidence"], [])
            tc.assertTrue([f for f in rfs if f.get("check") == "onboarding-trace"])
            wl = (mf.get("knowledgeWorklist") or {}).get("items")
            assert isinstance(wl, list)
            tc.assertTrue(len(wl) >= 1 and (mf.get("knowledgeWorklist") or {}).get("path") is None)
            stripped = json.loads(json.dumps(mf))
            for f in stripped.get("repairFindings") or ():
                if isinstance(f, dict):
                    f["message"] = f["reason"] = "opaque wording"
            ext = extract_structured_mqc_findings(stripped)
            tc.assertTrue([f for f in ext if f.get("itemId") and f.get("facts") is not None])
        eq(_surface(w.contract), pre)

        _w(lm / "onboarding/entities.md", eok)
        pre2 = _surface(w.contract)
        with _Tx(w.tx_cfg) as tx:
            _w(tx.active_memory_root / "onboarding/entities.md", ebad)
            mb = w.sb(tx).memory_quality_check()
            tc.assertTrue(
                [f for f in mb.get("repairFindings", []) if f.get("check") == "entity-evidence"]
            )
        eq(_surface(w.contract), pre2)


def _assert_coherence_binding_and_drift(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq = tc.assertEqual
    with tc.subTest("coherence binding rejects bad digest & same-identity drift before writes"):
        pre, cp = _surface(w.contract), str(w.cfg.contract_path)
        with _Tx(w.tx_cfg) as tx:
            sb = w.sb(tx)
            _w(tx.active_memory_root / _APP_MD, "# app.py\n\n## Role\n\nRuns app & extra.\n")
            prep = sb.curator_coherence({"action": "prepare", "contract_path": cp})
            tc.assertTrue(prep["ok"], prep)
            cands = json.loads(Path(prep["candidatesPath"]).read_text("utf-8"))["candidates"]
            tc.assertTrue(cands)
            base_j = dict(
                disposition="reconciled", rationale="Updated.", evidenceRef="code:src/app.py"
            )
            jrows = [{**c, **base_j} for c in cands]
            breq = dict(action="publish", contract_path=cp, judgments=jrows)
            tc.assertFalse(
                sb.curator_coherence({**breq, "expected_prepared_binding_digest": "0" * 64})["ok"]
            )
            okreq = {**breq, "expected_prepared_binding_digest": prep["preparedBindingDigest"]}
            tc.assertTrue(sb.curator_coherence(okreq)["ok"])
            vok = sb.curator_coherence({"action": "validate", "contract_path": cp})
            tc.assertTrue(vok["ok"] and vok["closeoutReady"])
            cf = w.contract.code_worktree / "src/app.py"
            orig_c = cf.read_bytes()
            _w(cf, orig_c.decode("utf-8") + "\n# drifted\n")
            tc.assertFalse(sb.curator_coherence({"action": "validate", "contract_path": cp})["ok"])
            with tc.assertRaises(HarnessAbort) as derr:
                _Pub().promote_and_finalize(tx, refresh_briefs=False)
            eq(derr.exception.stop_reason, StopReason.CHECKPOINT_DRIFT)
            eq(_surface(w.contract), pre)
            cf.write_bytes(orig_c)
            pub = _Pub().promote_and_finalize(tx, refresh_briefs=False)
            eq(pub.delta.written, (_APP_MD,))


def _assert_f14_mixed_worklist_and_distinct_id_dedup(tc: unittest.TestCase) -> None:
    eq = tc.assertEqual

    def _run(rows: list[Any], items: list[Any]) -> list[dict[str, Any]]:
        mqc = dict(repairFindings=rows, knowledgeWorklist={"items": items})
        return extract_structured_mqc_findings({**mqc, "knowledgeGate": {"openItemCount": 2}})

    def _proj(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return [(f["itemId"], f["kind"], f["subject"], f["facts"]) for f in rows]

    with tc.subTest("F14 mixed worklist, duplicate path/message distinct IDs & open_cnt union"):
        r1 = [
            dict(code="knowledge-item-open", path="a", itemId="A", message="opaque"),
            dict(code="onboarding-trace-missing", path="b", itemId="B", message="opaque"),
        ]
        i1 = [
            dict(id="A", kind="touched_record", subject="INV-1", facts={"fact": "ordinary"}),
            dict(id="B", kind="onboarding_trace", subject="onboarding/b.md", facts={"fact": "tr"}),
        ]
        w1 = [("A", "touched_record", "INV-1", {"fact": "ordinary"})]
        w1.append(("B", "onboarding_trace", "onboarding/b.md", {"fact": "tr"}))
        eq(_proj(_run(r1, i1)), w1)
        r2 = [
            dict(code="onboarding-trace-missing", path="s.md", itemId=x, message="o")
            for x in ("X1", "X2")
        ]
        i2 = [
            dict(id=x, kind="changed_document", subject=s, facts={"k": k})
            for x, s, k in (("X1", "s1", 1), ("X2", "s2", 2))
        ]
        eq(
            _proj(_run(r2, i2)),
            [
                ("X1", "changed_document", "s1", {"k": 1}),
                ("X2", "changed_document", "s2", {"k": 2}),
            ],
        )
        i3 = [
            dict(id=x, kind="touched_record", subject=s, facts={"f": k})
            for x, s, k in (("A", "INV-1", 1), ("U", "INV-2", 2))
        ]
        e3 = _run([dict(code="knowledge-item-open", path="a", itemId="A", message="x")], i3)
        eq((len(e3), e3[0]["itemId"], e3[0]["facts"]), (2, "A", {"f": 1}))
        eq((e3[1]["id"], e3[1]["facts"]), ("U", {"f": 2}))


def _assert_f05_judgment_time_evidence_drift(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq = tc.assertEqual
    with tc.subTest("F05 same-tuple task:task.md drift between batches & before publish"):
        _w(w.contract.code_worktree / "src/other.py", "def other():\n    return 9\n")
        task_md = _w(w.contract.task_root / "task.md", "# Task V1\n")
        pre, cp = _surface(w.contract), str(w.cfg.contract_path)
        with _Tx(w.tx_cfg) as tx:
            sb, s_cfg = w.sb(tx), replace(w.cfg, memory_root=tx.active_memory_root)
            prep = sb.curator_coherence({"action": "prepare", "contract_path": cp})
            cands = json.loads(Path(prep["candidatesPath"]).read_text("utf-8"))["candidates"]
            tc.assertGreaterEqual(len(cands), 2)
            j1 = {
                **cands[0],
                **dict(disposition="reconciled", rationale="r1", evidenceRef="task:task.md"),
            }
            j2 = {
                **cands[1],
                **dict(disposition="reconciled", rationale="r2", evidenceRef="code:src/app.py"),
            }

            def _edit_between(idx: int) -> None:
                if idx == 1:
                    st = task_md.stat()
                    task_md.write_bytes(b"# Task V2\n")
                    os.utime(task_md, ns=(st.st_atime_ns, st.st_mtime_ns))

            be = fx.SingleBatchBackend(
                [{"judgments": [j1]}, {"judgments": [j2]}], on_call=_edit_between
            )
            base_c = w.contract.code_base_commit or ""
            s0 = Stage0State(_LEAF, "261210_demo/01_leaf.json", base_c, {}, {}, {}, [], {})
            cli = BatchModelClient(backend=be, system_prompt="sys")
            res3 = s3_pub.Stage3Result()
            a1 = (s_cfg, s0, Stage1Result(), Stage2Result(), sb, cli)
            s3_ctx = s3_pub.Stage3Inputs(*a1, HandoffDraft(), ProvenanceLedger(), res3)
            with tc.assertRaises(HarnessAbort) as berr:
                s3_coh._run_coherence(s3_ctx)
            eq(berr.exception.stop_reason, StopReason.CHECKPOINT_DRIFT)

            _w(task_md, "# Task V3\n")
            sha_before = hashlib.sha256(task_md.read_bytes()).hexdigest()
            prep2 = sb.curator_coherence({"action": "prepare", "contract_path": cp})
            _w(task_md, "# Task V4\n")
            be_pub = fx.SingleBatchBackend([])
            s3_ctx2 = replace(s3_ctx, client=BatchModelClient(backend=be_pub, system_prompt="sys"))
            env = s3_coh._CoherenceEnv([], {}, judged_evidence_digests={"task:task.md": sha_before})
            with tc.assertRaises(HarnessAbort) as perr:
                s3_coh._publish_coherence(
                    s3_ctx2, env, cands, [j1, j2], prep2["preparedBindingDigest"]
                )
            eq((perr.exception.stop_reason, len(be_pub.calls)), (StopReason.CHECKPOINT_DRIFT, 0))
        eq(_surface(w.contract), pre)


def _stage_live_coherence_case(tc: unittest.TestCase, w: _TxWorld) -> tuple[dict[str, Any], Any]:
    write_curator_task_topology(w.contract)
    sp_p = w.coord / "tasks" / w.contract.repo_name / "sprint/task.json"
    _wj(sp_p, {**json.loads(sp_p.read_text("utf-8")), "integrationBranch": "sprint-int"})
    tr = w.contract.task_root
    (tr / "master.json").unlink(missing_ok=True)
    ldoc = json.loads((tr / "01_leaf.json").read_text("utf-8"))
    (tr / "01_leaf.json").unlink(missing_ok=True)
    _wj(tr / f"{_LEAF}.json", {**ldoc, "slug": _LEAF, "master": f"{_LEAF}-MASTER"})
    ct_txt = w.contract.contract_path.read_text("utf-8")
    loc_mod.publish_new_lifecycle_operation_location(w.contract, contract_text=ct_txt)
    cp = str(w.cfg.contract_path)
    with _Tx(w.tx_cfg) as tx:
        sb = w.sb(tx)
        prep = sb.curator_coherence({"action": "prepare", "contract_path": cp})
        cands = json.loads(Path(prep["candidatesPath"]).read_text("utf-8"))["candidates"]
        tc.assertTrue(cands)
        bj = dict(disposition="reconciled", rationale="Ok.", evidenceRef="task:evidence.md")
        req: dict[str, Any] = dict(action="publish", contract_path=cp, delivery_attempt="attempt-1")
        req.update(
            semantic_requirement_revision="rev-1",
            expected_prepared_binding_digest=prep["preparedBindingDigest"],
            judgments=[{**c, **bj} for c in cands],
        )
        tc.assertTrue(sb.curator_coherence(req)["ok"])
        staged, binding = tx.staged_coherence_publish, tx.staged_coherence_binding
    write_curator_attestation(w.contract, source_candidates=cands)
    assert staged is not None and binding is not None
    return staged, binding


def _assert_f05_canonical_live_prepare_drift(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, ev = tc.assertEqual, _w(w.contract.task_root / "evidence.md", "reviewed")
    with tc.subTest("F05 canonical exact_curator_judgments & live prepare task: evidence drift"):
        orig_sha = hashlib.sha256(ev.read_bytes()).hexdigest()
        cd = {"sourceFile": "src/app.py", "onboardingFile": _APP_MD, "classification": "changed"}
        cand = cc_models.CuratorSourceCandidate.model_validate(cd)
        jkw = dict(disposition="reconciled", rationale="Reviewed.", evidenceRef="task:evidence.md")
        row = cc_models.CuratorCoherenceJudgment.model_validate({**cd, **jkw})
        ev.write_text("modified", encoding="utf-8")
        exp = {"task:evidence.md": orig_sha}
        with tc.assertRaises(CuratorCoherenceError) as jerr:
            ccj.exact_curator_judgments(w.contract, [cand], [row], expected_evidence_digests=exp)
        eq(jerr.exception.status, "curator-coherence-evidence-drifted")

        ev.write_text("reviewed", encoding="utf-8")
        staged, binding = _stage_live_coherence_case(tc, w)
        live_br, cpaths = InProcessARBridge(w.cfg), ccp.curator_coherence_paths(w.contract)
        real_coh = live_br.curator_coherence

        def _mut_prep(req: dict[str, Any]) -> dict[str, Any]:
            res = real_coh(req)
            if req.get("action") == "prepare":
                ev.write_text("modified-during-prepare", encoding="utf-8")
            return res

        with patch.object(live_br, "curator_coherence", _mut_prep):
            out, pay = live_br.publish_coherence_live(staged, binding=binding)
        want = (CoherencePublicationOutcome.VALIDATION_FAILED, "curator-coherence-evidence-drifted")
        got = (out, pay.get("status"), cpaths.canonical.exists(), cpaths.generations.exists())
        eq(got, (*want, False, False))
        ev.write_text("reviewed", encoding="utf-8")
        rec = ccj.exact_curator_judgments(w.contract, [cand], [row], expected_evidence_digests=exp)
        eq(rec[0].evidenceSha256, orig_sha)


def _assert_admission_and_r1_confinement(tc: unittest.TestCase, base: Path, w: _TxWorld) -> None:
    eq, SR = tc.assertEqual, StopReason
    with tc.subTest("missing .git fails closed & stale repo refuses before transaction"):
        ng = base / "no-git-mem"
        ng.mkdir(parents=True)
        rng = run_curation_pipeline(
            replace(w.cfg, memory_root=ng, out_dir=base / "out-ng"), backend=fx.ScriptedBackend([])
        )
        eq((rng.ok, rng.phases["stop"]["reason"]), (False, SR.SCHEMA_OR_REGISTRY_DRIFT.value))
        raw = {**json.loads(w.cfg.config_path.read_text("utf-8")), "repositories": {}}
        scfg = replace(
            w.cfg, config_path=_wj(base / "stale-cfg.json", raw), out_dir=base / "out-st"
        )
        cl = BatchModelClient(backend=fx.ScriptedBackend([]), system_prompt="sys")
        with (
            tc.assertRaises(HarnessAbort) as serr,
            wt_mod.enter_scratch_transaction(scfg, InProcessARBridge(scfg), cl),
        ):
            pass
        eq(serr.exception.stop_reason, SR.SCHEMA_OR_REGISTRY_DRIFT)

    with tc.subTest("Round-1 authorized effects confinement"), _Tx(w.tx_cfg) as tx:
        am, inv1 = tx.active_memory_root, ("INV-AAA111",)
        tc.assertFalse(hasattr(tx, "record_rewritten_sidecar_invariants"))
        tx.record_authorized_effects(
            paths=(_APP_MD, _APP_SC, _HIST), history_subjects=inv1, invariant_ids=inv1
        )
        _w(am / _APP_MD, "# ok\n")
        eq(tx.validate_authorized_effects(leaf_id=_LEAF), [])
        rog = _w(am / "rogue.md", "x\n")
        tc.assertIn("rogue.md", tx.validate_authorized_effects(leaf_id=_LEAF))
        rog.unlink()
        hp = _wj(am / _HIST, {"rows": [dict(subject="INV-ROGUE", disposition="changed")]})
        tc.assertIn(f"{_HIST}::subject:INV-ROGUE", tx.validate_authorized_effects(leaf_id=_LEAF))
        hp.unlink()
        _wj(am / _APP_SC, _sc([dict(id="RLZ-1", invariant="INV-ROGUE")]))
        tc.assertIn(f"{_APP_SC}::realizes:INV-ROGUE", tx.validate_authorized_effects(leaf_id=_LEAF))
        _wj(
            am / _APP_SC,
            _sc(
                [dict(id="RLZ-1", invariant="INV-AAA111"), dict(id="RLZ-2", invariant="INV-UNAUTH")]
            ),
        )
        tc.assertIn(
            f"{_APP_SC}::realizes:INV-UNAUTH", tx.validate_authorized_effects(leaf_id=_LEAF)
        )
        from agents_remember.application.curation_pipeline.ar_bridge import (  # noqa: PLC0415
            _record_handoff_write_effects,
        )

        _record_handoff_write_effects(
            tx,
            {
                "written": [_APP_SC, _HIST],
                "carried": ["RLZ-2"],
                "carriedHistorySubjects": ["INV-CARRY01"],
            },
            {"history": [], "entries": []},
        )
        _wj(am / _HIST, {"rows": [dict(subject="INV-CARRY01", disposition="moved")]})
        eq(tx.validate_authorized_effects(leaf_id=_LEAF), [])

    _assert_citation_fix_shared_sidecar_confinement(tc, base)


def _assert_citation_fix_shared_sidecar_confinement(tc: unittest.TestCase, base: Path) -> None:
    eq = tc.assertEqual
    with tc.subTest(
        "citation_fix on shared sidecar passes while unrelated realizes edit stays refused"
    ):
        from agents_remember.application.knowledge_writer.code_anchors import (  # noqa: PLC0415
            CodeSnapshot,
        )

        w_cf = _build_tx_world(base / "cite-shared-json")
        # Seed a real converted reference + an unrelated realizes row on onboarding/src/app.py.json,
        # then shift src/app.py by one line so citation_fix rewrites references only.
        src_p = w_cf.contract.code_worktree / "src/app.py"
        head_snap = CodeSnapshot.at_commit(w_cf.contract.code_worktree, "HEAD")
        run_anchor = head_snap.resolve(
            "src/app.py", {"kind": "symbol", "name": "run"}
        ).to_document()
        file_anchor = head_snap.resolve("src/app.py", {"kind": "file"}).to_document()
        head_src = _git(w_cf.contract.code_worktree, "show", "HEAD:src/app.py") + "\n"
        _w(w_cf.live_mem / _APP_MD, "# app.py\n\n## Role\n\nRuns app [1].\n")
        _wj(
            w_cf.live_mem / _APP_SC,
            {
                "schema": "ar-onboarding-file/v1",
                "path": "src/app.py",
                "references": {
                    "1": {
                        "note": "Entrypoint.",
                        "targets": [{"kind": "code", "anchor": run_anchor}],
                    }
                },
                "realizes": [
                    {
                        "id": "RLZ-KEEP01",
                        "invariant": "INV-KEEP01",
                        "role": "primary-authority",
                        "rationale": "Preserved.",
                        "anchor": file_anchor,
                    }
                ],
            },
        )
        _git(w_cf.live_mem, "add", _APP_MD, _APP_SC)
        _git(w_cf.live_mem, "commit", "-q", "-m", "seed shared sidecar")
        _w(src_p, "# shifted comment\n" + head_src)
        with _Tx(w_cf.tx_cfg) as tx_cf:
            sb_cf = w_cf.sb(tx_cf)
            cres = sb_cf.citation_fix(documents=[_APP_MD], dry_run=False)
            eq((cres["ok"], cres["rewrittenCount"]), (True, 1), cres)
            eq(tx_cf.validate_authorized_effects(leaf_id=_LEAF), [])
            # Now mutate an unrelated realizes row on that exact citation-refreshed sidecar: must refuse!
            sc_path = tx_cf.active_memory_root / _APP_SC
            sc_doc = json.loads(sc_path.read_text(encoding="utf-8"))
            sc_doc["realizes"].append(
                {
                    "id": "RLZ-SNEAKY",
                    "invariant": "INV-SNEAKY",
                    "role": "primary-authority",
                    "rationale": "Unrelated.",
                    "anchor": sc_doc["realizes"][0]["anchor"],
                }
            )
            _wj(sc_path, sc_doc)
            tc.assertIn(
                f"{_APP_SC}::realizes:INV-SNEAKY", tx_cf.validate_authorized_effects(leaf_id=_LEAF)
            )


def _assert_r1_orchestrator_partial_briefs(tc: unittest.TestCase, base: Path, w: _TxWorld) -> None:
    eq = tc.assertEqual
    with tc.subTest("Round-1 orchestrator persists partial briefs manifest & publication"):
        bcalls: list[tuple[str, ...]] = []
        with (
            patch(
                f"{_ORCH}._run_stages_body", side_effect=fx.make_r1_fake_stages_body(_LEAF, _APP_MD)
            ),
            patch(
                f"{_WT}.after_memory_files_written",
                side_effect=_briefs_hook(bcalls, "brief deferred"),
            ),
            patch.object(InProcessARBridge, "memory_quality_check", return_value=_MQC_OK),
        ):
            r1 = run_curation_pipeline(
                replace(w.cfg, out_dir=base / "out-r1"), backend=fx.ScriptedBackend([])
            )
        tc.assertTrue(r1.ok, r1.detail)
        doc, prov = r1.to_document(), json.loads(Path(r1.provenance_path).read_text("utf-8"))
        for rec in (doc, prov):
            eq(rec["briefsProblem"], "brief deferred")
            eq(rec["briefsManifest"]["written"], ["briefs/src/app.py.md"])
            eq(rec["publication"]["briefsStatus"], "partial")
        eq(bcalls, [(_APP_MD,)])

    with tc.subTest(
        "Round-1 orchestrator persists questionsPublished and externalWritten in summary"
    ):
        w_q = _build_tx_world(base / "r1-raise-summary")
        dec_id = "DEC-CA5E03"
        subj = f"reconsider:{dec_id}#1"
        _seed_raise_decision(w_q.live_mem, "INV-BA5E03", dec_id)
        leaf_doc = w_q.contract.task_root / "01_leaf.json"
        raw_leaf = json.loads(leaf_doc.read_text(encoding="utf-8"))
        raw_leaf.pop("master", None)
        _wj(leaf_doc, raw_leaf)
        rp = _wj(
            w_q.root / "r1-raise.json",
            {
                "entries": [],
                "records": [],
                "history": [{"subject": subj, "disposition": "raise", "reason": "Orchestrated."}],
            },
        )
        base_stages = fx.make_r1_fake_stages_body(_LEAF, _APP_MD)
        staged_keys: list[str] = []

        def _stages_with_raise(env: Any) -> Any:
            s0, s1, s2, s3 = base_stages(env)
            wres = env.bridge.write_handoff(rp, commit=True)
            tc.assertTrue(wres["ok"], wres)
            eq(wres["questionsPublished"], [])
            staged_keys.extend(wres["questionsStaged"])
            return s0, s1, s2, s3

        with (
            patch(f"{_ORCH}._run_stages_body", side_effect=_stages_with_raise),
            patch(f"{_WT}.after_memory_files_written", side_effect=_briefs_hook([])),
            patch.object(InProcessARBridge, "memory_quality_check", return_value=_MQC_OK),
        ):
            rq = run_curation_pipeline(
                replace(w_q.cfg, out_dir=base / "out-r1-raise"), backend=fx.ScriptedBackend([])
            )
        tc.assertTrue(rq.ok, rq.detail)
        eq(len(staged_keys), 1)
        expected_ext = {leaf_doc.as_posix(), leaf_doc.with_suffix(".md").as_posix()}
        doc_q = rq.to_document()
        prov_q = json.loads(Path(rq.provenance_path).read_text(encoding="utf-8"))
        for rec in (doc_q["publication"], prov_q["publication"], prov_q["phases"]["publication"]):
            eq(rec["questionsPublished"], staged_keys)
            eq(set(rec["externalWritten"]), expected_ext)


def _assert_zero_live_writes_on_failures(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, base = tc.assertEqual, _surface(w.contract)
    ids = frozenset({"INV-AAA111", "onboarding:src/app.py"})
    sc = sr.ScopedWorkPlan(
        directives=(
            RepairDirective(action="edit_card", target=_APP_MD, reason="r"),
            RepairDirective(action="rejudge_invariant", target="INV-AAA111", reason="r"),
        ),
        edit_cards=frozenset({_APP_MD}),
        delete_cards=frozenset(),
        revise_notes={},
        update_records=frozenset(),
        rejudge_invariants={"INV-AAA111": "reviewer_finding:MF-2"},
        update_history_subjects=frozenset(),
        update_history_rows={},
        refresh_route_indexes=frozenset(),
        allowed_cards=frozenset({_APP_MD}),
        allowed_record_ids=ids,
        allowed_history_subjects=ids,
    )
    with tc.subTest("zero live writes on exception, scratch MQC, KIC, and confinement"):
        with tc.assertRaises(RuntimeError), _Tx(w.tx_cfg) as tx:
            _w(tx.active_memory_root / _APP_MD, "# mut\n")
            assert tx.scratch_contract is not None
            _w(tx.scratch_contract.worktree_group / "reports/scratch.json", "{}\n")
            raise RuntimeError("boom")
        eq(_surface(w.contract), base)

        with _Tx(w.tx_cfg) as tx:
            am = tx.active_memory_root
            _w(am / _APP_MD, "# app.py\n\nBroken [99].\n")
            mr = w.sb(tx).memory_quality_check()
            eq(mr.get("operation"), "memory_quality_check")
            tc.assertFalse(mr.get("ok") and mr.get("blockingCount") == 0)
            inv_bad = '{"schema":"ar-invariant/v1","id":"BAD"}\n'
            _w(am / "knowledge/invariants/INV-BROKEN.json", inv_bad)
            kr = w.sb(tx).knowledge_integrity_check()
            tc.assertTrue(not kr["ok"] and kr["refusalCount"] >= 1)
            _w(am / _OTH_MD, "# off\n")
            tc.assertIn(_OTH_MD, tx.validate_confinement(sc, leaf_id=_LEAF))
        eq(_surface(w.contract), base)

        with _Tx(w.tx_cfg) as tx:
            am = tx.active_memory_root
            r1 = dict(subject="INV-AAA111", disposition="changed")
            r2 = dict(subject="INV-BBB222", disposition="changed")
            hp = _wj(am / _HIST, {"rows": [r1, r2]})
            eq(tx.validate_confinement(sc, leaf_id=_LEAF), [f"{_HIST}::subject:INV-BBB222"])
            hp.unlink()
            ok_r = [dict(id="RLZ-OK0001", invariant="INV-AAA111")]
            _wj(am / _APP_SC, _sc(ok_r))
            eq(tx.validate_confinement(sc, leaf_id=_LEAF), [])
            _wj(am / _APP_SC, _sc([*ok_r, dict(id="RLZ-OFF001", invariant="INV-BBB222")]))
            eq(tx.validate_confinement(sc, leaf_id=_LEAF), [f"{_APP_SC}::realizes:INV-BBB222"])
        eq(_surface(w.contract), base)


def _assert_shared_publisher(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm, CO, SR = tc.assertEqual, w.live_mem, CoherencePublicationOutcome, StopReason
    bcalls, msaw, cpays = [], [], []
    staged = dict(semantic_requirement_revision="rev-1", delivery_attempt="a1", judgments=[])

    def _rpub(data: bytes, mfn: Any, cfn: Any, *, refresh: bool = False) -> Any:
        with _Tx(w.tx_cfg) as tx:
            (tx.active_memory_root / _APP_MD).write_bytes(data)
            tx.staged_coherence_publish = dict(staged)
            return _Pub().promote_and_finalize(
                tx, run_live_mqc=mfn, publish_live_coherence=cfn, refresh_briefs=refresh
            )

    with tc.subTest("shared Publisher single deterministic pass: briefs, MQC & coherence"):
        v1 = b"# app.py\n\n## Role\n\nPromoted v1.\n"
        with patch(f"{_WT}.after_memory_files_written", side_effect=_briefs_hook(bcalls)):
            pub = _rpub(
                v1,
                lambda: (msaw.append((lm / _APP_MD).read_bytes()), dict(_MQC_OK))[1],
                lambda p: (cpays.append(dict(p)), (CO.PUBLISHED, {"ok": True}))[1],
                refresh=True,
            )
        eq((pub.delta.written, bcalls), ((_APP_MD,), [(_APP_MD,)]))
        eq((pub.briefs_manifest.written, msaw), (("briefs/src/app.py.md",), [v1]))
        eq((cpays, pub.coherence_outcome, pub.live_memory_tree), ([staged], CO.PUBLISHED, _cap(lm)))

        m2_d = {**_MQC_OK, "ok": False, "checklistStatus": "coherence-required"}
        p2 = _rpub(b"# v2\n", lambda: m2_d, lambda _p: (CO.ALREADY_CURRENT, {"ok": True}))
        eq(p2.coherence_outcome, CO.ALREADY_CURRENT)
        v2b, cblk = (lm / _APP_MD).read_bytes(), []
        m3_d = dict(ok=False, blockingCount=2, qualityChecklistStatus="blocked")
        with tc.assertRaises(HarnessAbort) as ma:
            _rpub(b"# v3\n", lambda: m3_d, lambda _p: (cblk.append(1), (CO.PUBLISHED, {}))[1])
        eq((ma.exception.stop_reason, cblk), (SR.MQC_REPAIR_EXHAUSTED, []))
        eq((lm / _APP_MD).read_bytes(), v2b)
        with tc.assertRaises(HarnessAbort) as ca:
            _rpub(b"# v4\n", lambda: _MQC_OK, lambda _p: (CO.VALIDATION_FAILED, {"ok": False}))
        eq((ca.exception.stop_reason, (lm / _APP_MD).read_bytes()), (SR.MQC_REPAIR_EXHAUSTED, v2b))


def _assert_f01_f02_f03_f04_f16_contracts(tc: unittest.TestCase, root: Path) -> None:
    """Executable proofs for final-delta checks, note/patch confinement, canonical authority, and scaling."""
    c, _r, ct, td = fx.build_leaf_world(root)
    assert ct.memory_worktree is not None
    mw = ct.memory_worktree
    note_md, note_sc = "onboarding/src/two.py.md", "onboarding/src/two.py.json"
    _w(mw / note_md, "# two.py\n\n## Role\n\n- A [1]\n- B [2]\n")
    _wj(
        mw / note_sc,
        {
            "schema": "ar-onboarding-file/v1",
            "path": "src/two.py",
            "references": {
                "1": {"note": "Old 1", "targets": [{"kind": "file", "path": "src/app.py"}]},
                "2": {"note": "Old 2", "targets": [{"kind": "file", "path": "src/app.py"}]},
            },
            "realizes": [],
        },
    )
    _wj(
        mw / _HIST,
        {
            "rows": [
                {
                    "id": "ROW-TGT001",
                    "subject": "INV-SAME01",
                    "disposition": "moved",
                    "reason": "v1",
                },
                {
                    "id": "ROW-SIB002",
                    "subject": "INV-SAME01",
                    "disposition": "moved",
                    "reason": "v1",
                },
            ]
        },
    )
    _git(mw, "add", "-A")
    _git(mw, "commit", "-q", "-m", "seed hardening targets")
    pre_tree = _cap(mw)
    _assert_hardening_final_deltas(tc, root, (c, ct, td, mw), pre_tree)
    _assert_hardening_notes_and_patches(tc, root, (ct, mw), (note_md, note_sc))
    _assert_hardening_authority_and_notices(tc, root, (c, ct, td))
    _assert_hardening_scaling(tc, root, ct.code_worktree)


def _assert_hardening_final_deltas(
    tc: unittest.TestCase, root: Path, world: tuple[Any, ...], pre_tree: str
) -> None:
    eq, (c, ct, td, mw) = tc.assertEqual, world
    with tc.subTest(
        "same-subject sibling ROW, partial 1-of-2 history, unrelated index, reverted MQC delta"
    ):
        dirs_f01 = (
            RepairDirective(action="update_history", target="ROW-TGT001", reason="Fix target row"),
            RepairDirective(action="update_history", target="file:a.py@absent", reason="Row A"),
            RepairDirective(action="update_history", target="file:b.py@absent", reason="Row B"),
            RepairDirective(
                action="refresh_route_index",
                target="onboarding/src/overview.index.json",
                reason="Refresh src index",
            ),
        )
        v_f01 = sr.RepairVerdictSpec(
            1,
            2,
            pre_tree,
            "b" * 40,
            root / CHECKPOINT_FILENAME,
            "v",
            root / "v",
            ("MF-1",),
            (sr.SealedFindingSpec("MF-1", "repair", dirs_f01),),
        )
        plan_f01 = sr.plan_scoped_repair(mw, v_f01)
        # Mutate ONLY sibling ROW-SIB002 (same subject!) + file:a.py@absent + unrelated other index.
        _wj(
            mw / _HIST,
            {
                "rows": [
                    {
                        "id": "ROW-TGT001",
                        "subject": "INV-SAME01",
                        "disposition": "moved",
                        "reason": "v1",
                    },
                    {
                        "id": "ROW-SIB002",
                        "subject": "INV-SAME01",
                        "disposition": "no_impact",
                        "reason": "v2",
                    },
                    {
                        "id": "ROW-FILEA",
                        "subject": "file:a.py@absent",
                        "disposition": "no_invariant",
                        "reason": "a",
                    },
                ]
            },
        )
        delta_part = wt_mod.TreeDelta(
            pre_tree, "c" * 40, written=(_HIST, "onboarding/other/overview.index.json")
        )
        errs_part = sr.verify_directive_deltas(
            mw,
            delta_part,
            plan_f01,
            pre_tree=pre_tree,
            route_index_refreshed={
                "ok": True,
                "writtenIndexes": ["other/overview.index.json"],
                "indexes": ["other/overview.index.json"],
                "staleIndexes": [],
            },
        )
        tc.assertTrue(any("ROW-TGT001" in e for e in errs_part), errs_part)
        tc.assertTrue(any("file:b.py@absent" in e for e in errs_part), errs_part)
        tc.assertTrue(any("onboarding/src/overview.index.json" in e for e in errs_part), errs_part)
        # Reverted effect after MQC: MQC reverts _APP_MD back to pre_tree -> final delta fails before promote!
        _git(mw, "checkout", "--", _HIST)
        (root / "rev").mkdir(parents=True, exist_ok=True)
        ck_rev, ct_rev, mt_rev = fx.sample_checkpoint(ct, root / "r1-rev")
        vj_rev, vs_rev = fx.write_repair_verdict_fixture(root / "rev", ck_rev, ct_rev, mt_rev, td)
        cfg_rev = _leaf_cfg(ct, c.config_path, c.coordination_root, root / "r2-rev")
        orig_app_bytes = (mw / _APP_MD).read_bytes()

        seen_scopes: list[Any] = []

        def _revert_in_mqc(sctx: Any, *, patch_scope: Any = None) -> None:
            seen_scopes.append(patch_scope)
            (sctx.cfg.memory_root / _APP_MD).write_bytes(orig_app_bytes)

        cj_rev = _w(root / "coh-rev.json", '{"candidates": []}')

        def _wh_merge(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
            if commit:
                dst = sb.cfg.memory_root / _HIST
                cur = json.loads(dst.read_text("utf-8")) if dst.is_file() else {}
                inc = json.loads(hp.read_text("utf-8"))
                by_k = {
                    (r.get("id") or r["subject"]): r
                    for r in (cur.get("rows") or ())
                    if isinstance(r, dict)
                }
                for r in inc.get("history") or ():
                    by_k[r["subject"]] = r
                _wj(dst, {"rows": list(by_k.values())})
                for rec in inc.get("records") or ():
                    if isinstance(rec, dict) and (rid := str(rec.get("id") or "")):
                        sub = cp_draft.RECORD_SUBDIR_BY_PREFIX.get(rid.partition("-")[0], "records")
                        _wj(sb.cfg.memory_root / "knowledge" / sub / f"{rid}.json", rec)
            return {"ok": True, "state": "written"}

        with (
            _patch_br(
                cite=_CITE_OK, wh=_wh_merge, mqc=_MQC_OK, coh=_coh_seq(cj_rev), kic=_kic_ok()
            ),
            patch(
                "agents_remember.application.curation_pipeline.stage3.mqc._run_mqc_gate",
                side_effect=_revert_in_mqc,
            ),
        ):
            res_rev = _run_rep(cfg_rev, vj_rev, vs_rev, fx.build_full_repair_backend())
        eq((res_rev.ok, res_rev.stop_reason, _cap(mw)), (False, "repair_no_progress", mt_rev))
        tc.assertTrue(seen_scopes and seen_scopes[0] is not None)


def _assert_hardening_notes_and_patches(
    tc: unittest.TestCase, root: Path, world: tuple[Any, ...], note_pair: tuple[str, str]
) -> None:
    eq, (ct, mw), (note_md, note_sc) = tc.assertEqual, world, note_pair
    with tc.subTest(
        "two-ref sidecar note confinement at plan, apply, tx, post-MQC & overlapping edit"
    ):
        w_note = s1_cards._CardWork(
            note_md, (mw / note_md).read_text("utf-8"), {}, [], {}, ("1",), (1,), ("update",), True
        )
        _, bad_np, bad_ne = s1_cards._parse_and_plan(
            w_note,
            {
                "action": "update",
                "card": note_md,
                "revise_notes": [{"ref": 1, "note": "N1"}, {"ref": 2, "note": "N2"}],
            },
            ct.code_worktree,
        )
        tc.assertIsNone(bad_np)
        tc.assertIn("outside allowed refNumbers", bad_ne or "")
        # Transaction confinement catches unrequested ref 2 mutation (both note-only AND overlapping edit_card).
        tx_w = _build_tx_world(root / "tx-note")
        _w(tx_w.live_mem / note_md, "# two.py\n\n## Role\n\n- A [1]\n- B [2]\n")
        _wj(
            tx_w.live_mem / note_sc,
            {
                "schema": "ar-onboarding-file/v1",
                "path": "src/two.py",
                "references": {
                    "1": {"note": "Old 1", "targets": [{"kind": "file", "path": "src/app.py"}]},
                    "2": {"note": "Old 2", "targets": [{"kind": "file", "path": "src/app.py"}]},
                },
                "realizes": [],
            },
        )
        _git(tx_w.live_mem, "add", "-A")
        _git(tx_w.live_mem, "commit", "-q", "-m", "seed two ref")
        for label, dirs_n in (
            (
                "note_only",
                (
                    RepairDirective(
                        action="revise_note", target=note_md, refNumbers=(1,), reason="Fix 1"
                    ),
                ),
            ),
            (
                "overlapping_edit",
                (
                    RepairDirective(action="edit_card", target=note_md, reason="Edit prose"),
                    RepairDirective(
                        action="revise_note", target=note_md, refNumbers=(1,), reason="Fix 1"
                    ),
                ),
            ),
        ):
            v_n = sr.RepairVerdictSpec(
                1,
                2,
                _cap(tx_w.live_mem),
                "b" * 40,
                root / "ck",
                "v",
                root / "v",
                ("MF-N",),
                (sr.SealedFindingSpec("MF-N", "note", dirs_n),),
            )
            plan_n = sr.plan_scoped_repair(tx_w.live_mem, v_n)
            with _Tx(tx_w.tx_cfg) as tx:
                sc_p = tx.active_memory_root / note_sc
                doc_m = json.loads(sc_p.read_text("utf-8"))
                doc_m["references"]["1"]["note"] = "New 1"
                doc_m["references"]["2"]["note"] = "SNEAKY 2"
                sc_p.write_text(json.dumps(doc_m), encoding="utf-8")
                bad_tx = tx.validate_confinement(plan_n, leaf_id=_LEAF)
                tc.assertTrue(any("references[2]" in b for b in bad_tx), f"{label}: {bad_tx}")
            # Overlapping edit_card + revise_note[1] also refuses removing sibling ref [2]!
            with _Tx(tx_w.tx_cfg) as tx:
                sc_p = tx.active_memory_root / note_sc
                doc_rm = json.loads(sc_p.read_text("utf-8"))
                doc_rm["references"]["1"]["note"] = "New 1"
                doc_rm["references"].pop("2")
                sc_p.write_text(json.dumps(doc_rm), encoding="utf-8")
                bad_rm = tx.validate_confinement(plan_n, leaf_id=_LEAF)
                tc.assertTrue(any("references[2]" in b for b in bad_rm), f"{label} rm: {bad_rm}")
        # Renderer also refuses withdraw_refs under overlapping edit_card + revise_note scope.
        with tc.assertRaises(ValueError):
            s1_r.plan_card_decision(
                (mw / note_md).read_text("utf-8"),
                s1_r.CardDecision(
                    card=note_md,
                    action="update",
                    revise_notes=[s1_r.NoteRevisionEdit(ref=1, note="N1")],
                    withdraw_refs=[2],
                ),
                scope=s1_r.CardPlanScope(allowed_note_refs=frozenset({1}), note_only=False),
            )

    with tc.subTest("scoped patch mixed removal, remove/re-add bypass, INV flip ban & snapshot"):
        dr_p = HandoffDraft(
            entries=[
                {"id": "ENT-A", "invariant_id": "INV-A"},
                {"id": "ENT-B", "invariant_id": "INV-B"},
            ],
            records=[{"key": "FAM-B", "id": "FAM-B", "kind": "family", "fields": {}}],
            history=[
                {"subject": "INV-A", "disposition": "moved", "reason": "r1"},
                {"subject": "INV-B", "disposition": "no_impact", "reason": "r1"},
            ],
        )
        pr_p = ProvenanceLedger(baseline_dispositions={"INV-A": "moved", "INV-B": "no_impact"})
        scope_a = cp_draft.PatchScope(
            allowed_record_ids=frozenset({"INV-A"}),
            allowed_history_subjects=frozenset({"INV-A"}),
            allowed_rejudgment_subjects=frozenset(),
            allowed_entry_ids=frozenset({"ENT-A"}),
            authorized_flip_subjects=frozenset(),
        )
        orig_c = cp_draft.CallOrigin("c1", "repair", "sha")
        # Mixed patch changing A while removing unrelated B fails pre-mutation!
        res_rm = cp_draft.apply_scoped_repair_patch(
            dr_p,
            {
                "upsert_history": [{"subject": "INV-A", "disposition": "moved", "reason": "r2"}],
                "remove_history_subjects": ["INV-B"],
                "remove_entry_ids": ["ENT-B"],
                "remove_record_keys": ["FAM-B"],
            },
            pr_p,
            orig_c,
            scope_a,
        )
        tc.assertFalse(res_rm.applied)
        eq(len(res_rm.schema_errors), 3)
        tc.assertTrue(any(h["subject"] == "INV-B" for h in dr_p.history))
        # Remove + re-add bypass trying to flip INV-A disposition without fresh rejudgment is refused!
        res_flip = cp_draft.apply_scoped_repair_patch(
            dr_p,
            {
                "remove_history_subjects": ["INV-A"],
                "upsert_history": [
                    {"subject": "INV-A", "disposition": "no_impact", "reason": "sneak"}
                ],
            },
            pr_p,
            orig_c,
            scope_a,
        )
        tc.assertFalse(res_flip.applied)
        tc.assertTrue(res_flip.unauthorized_flips)
        eq(next(h["disposition"] for h in dr_p.history if h["subject"] == "INV-A"), "moved")
        # Unscoped apply_repair_patch_guarded also refuses remove_record_keys without explicit authorization.
        dr_u = HandoffDraft(records=[{"id": "DEC-111111", "key": "DEC-111111"}])
        res_u = cp_draft.apply_repair_patch_guarded(
            dr_u, {"remove_record_keys": ["DEC-111111"]}, ProvenanceLedger(), orig_c
        )
        tc.assertFalse(res_u.applied)
        tc.assertTrue(any("remove_record_keys" in e for e in res_u.schema_errors))
        eq(len(dr_u.records), 1)


def _assert_hardening_authority_and_notices(
    tc: unittest.TestCase, root: Path, world: tuple[Any, ...]
) -> None:
    eq, (c, ct, td) = tc.assertEqual, world
    with tc.subTest(
        "canonical authority drift, addedFindings, zero stale handoff, fallback OSError, notices"
    ):
        (root / "auth").mkdir(parents=True, exist_ok=True)
        ck_a, ct_a, mt_a = fx.sample_checkpoint(ct, root / "r1-auth")
        vj_a, vs_a = fx.write_repair_verdict_fixture(root / "auth", ck_a, ct_a, mt_a, td)
        cfg_a = _leaf_cfg(ct, c.config_path, c.coordination_root, root / "r2-auth")
        leaf_p = td / "01_leaf.json"
        saved_leaf = leaf_p.read_bytes()
        # 1) Missing canonical task doc -> CHECKPOINT_DRIFT (never falls back to cached verdict!).
        leaf_p.unlink()
        res_miss = _run_rep(cfg_a, vj_a, vs_a, fx.ScriptedBackend([]))
        eq((res_miss.ok, res_miss.stop_reason), (False, "checkpoint_drift"))
        leaf_p.write_bytes(saved_leaf)
        # 2) Drifted canonical directives vs cached -> CHECKPOINT_DRIFT.
        ldoc = json.loads(saved_leaf.decode("utf-8"))
        ldoc["memoryReviewState"]["baselineFindings"][0]["directives"] = [
            RepairDirective(action="edit_card", target=_OTH_MD, reason="Drifted").model_dump(
                mode="json"
            )
        ]
        leaf_p.write_text(json.dumps(ldoc), encoding="utf-8")
        res_dr = _run_rep(cfg_a, vj_a, vs_a, fx.ScriptedBackend([]))
        eq((res_dr.ok, res_dr.stop_reason), (False, "checkpoint_drift"))
        # 3) Empty canonical directives override populated cached directives AND emit ZERO stale handoff.json!
        ldoc2 = json.loads(saved_leaf.decode("utf-8"))
        for bf in ldoc2["memoryReviewState"]["baselineFindings"]:
            bf["directives"] = []
        leaf_p.write_text(json.dumps(ldoc2), encoding="utf-8")
        out_leg = root / "r2-legacy-clean"
        res_leg = _run_rep(replace(cfg_a, out_dir=out_leg), vj_a, vs_a, fx.ScriptedBackend([]))
        eq((res_leg.ok, res_leg.stop_reason), (False, "unstructured_review_directives"))
        tc.assertFalse(
            (out_leg / "handoff.json").exists(), "legacy refusal must not flush stale handoff"
        )
        # 4) Real persisted review_history shape: typed directives in baselineFindings + route-only AddedFindingRef in addedFindings.
        ldoc3 = json.loads(saved_leaf.decode("utf-8"))
        ldoc3["memoryReviewState"]["remainingFindingIds"] = ["AF-1"]
        ldoc3["memoryReviewState"]["baselineFindings"] = [
            ReviewFinding(
                findingId="AF-1",
                description="Added card fix",
                directives=[
                    RepairDirective(action="edit_card", target=_APP_MD, reason="Fix added")
                ],
            ).model_dump(mode="json")
        ]
        ldoc3["memoryReviewState"]["addedFindings"] = [
            AddedFindingRef(findingId="AF-1", route="curator").model_dump(mode="json")
        ]
        leaf_p.write_text(json.dumps(ldoc3), encoding="utf-8")
        v_af = sr.RepairVerdictSpec(
            1,
            2,
            mt_a,
            ct_a,
            ck_a,
            "v",
            root / "v",
            ("AF-1",),
            (sr.SealedFindingSpec("AF-1", "Added", None),),
        )
        hyd = sr._hydrate_canonical_directives(cfg_a, "261210_demo/01_leaf.json", v_af)
        eq(hyd.sealed_findings[0].directives[0].target, _APP_MD)  # type: ignore[index]
        leaf_p.write_bytes(saved_leaf)
        # 5) OSError in fallback handoff writing still flushes llm_calls.jsonl and run_provenance.json!
        out_io = root / "r2-io"
        out_io.mkdir(parents=True, exist_ok=True)
        out_paths = cp_orch.OutputPaths(out_io)
        be_io = fx.ScriptedBackend([])
        cl_io = BatchModelClient(be_io, "sys")
        res_io = cp_orch.CurationRunResult(True, "completed", "completed", "r-io")
        env_io = cp_orch._StageExecEnv(
            cfg_a,
            InProcessARBridge(cfg_a),
            be_io,
            cl_io,
            HandoffDraft(history=[{"subject": "INV-1", "disposition": "no_impact", "reason": "r"}]),
            ProvenanceLedger(),
            "sys",
            {},
            res_io,
        )
        with patch(f"{_ORCH}.write_strict_handoff", side_effect=OSError("disk full")):
            cp_orch._finalize_run(env_io, out_paths)
        tc.assertFalse(res_io.evidence_flushed)
        tc.assertTrue(out_paths.llm_calls.is_file() and out_paths.provenance.is_file())
        # 6) Failure notices for unstructured_review_directives carry typed-directive & step_up guidance to BOTH roles.
        rec_stub = {
            "agentId": "cur-1234",
            "requestId": "req-1",
            "pipelineLaunchSpec": {"leafId": _LEAF, "profileName": "P", "profileModel": "M"},
            "pipelineOutcome": {"evidenceFlushed": True, "innerSeatsArchived": True},
        }
        for role_name in ("reviewer", "manager"):
            intent_u = {
                "recipientRole": role_name,
                "stopReason": "unstructured_review_directives",
                "internalReason": "unstructured_review_directives",
                "repairRound": 2,
                "detail": "missing directives",
            }
            _, body = compose_failure_notice(c, rec_stub, intent_u, {"agent": "antigravity"})
            tc.assertIn("RepairDirectives", body, role_name)
            tc.assertIn("step_up", body, role_name)


def _assert_hardening_scaling(tc: unittest.TestCase, root: Path, code_wt: Path) -> None:
    eq = tc.assertEqual
    orig_read = cp_draft.read_json_dict
    orig_sval = cp_draft.sval
    orig_wct = cp_apply._ca.worktree_candidate_tree
    with tc.subTest(
        "scaling proof N=10 vs N=100: indexed draft, single-pass ROW scan, shared code scope"
    ):
        for n in (10, 100):
            dr_s, pr_s = HandoffDraft(), ProvenanceLedger()
            for i in range(n):
                dr_s.upsert_history(
                    {"subject": f"INV-{i:06d}", "disposition": "no_impact", "reason": "ok"}
                )
                pr_s.record(cp_draft.ProvenanceItem("history", f"INV-{i:06d}", "c1", "s2a", "sha"))
            eq(
                (
                    len(dr_s.history),
                    len(pr_s.items),
                    pr_s.verify_handoff_coverage(dr_s.to_strict_dict(), {"c1"}),
                ),
                (n, n, []),
            )
            h_dir = root / f"scale-{n}" / "knowledge" / "history"
            h_dir.mkdir(parents=True, exist_ok=True)
            _wj(
                h_dir / "L1.json",
                {"rows": [{"id": f"ROW-{i:06d}", "subject": f"INV-{i:06d}"} for i in range(n)]},
            )
            read_counter = [0]

            def _counted_read(p: Path, cnt: list[int] = read_counter) -> dict[str, Any]:
                cnt[0] += 1
                return orig_read(p)

            dirs_s = tuple(
                RepairDirective(action="update_history", target=f"ROW-{i:06d}", reason="r")
                for i in range(n)
            )
            v_s = sr.RepairVerdictSpec(
                1,
                2,
                "a" * 40,
                "b" * 40,
                root / "ck",
                "v",
                root / "v",
                ("MF-S",),
                (sr.SealedFindingSpec("MF-S", "scale", dirs_s),),
            )
            with patch.object(cp_draft, "read_json_dict", side_effect=_counted_read):
                pl_s = sr.plan_scoped_repair(root / f"scale-{n}", v_s)
            eq((len(pl_s.update_history_rows), read_counter[0]), (n, 1))
            # Linear O(N) row-ID indexing during delta verification: exactly 2*N id reads (10 -> 20, 100 -> 200).
            hf_rel = "knowledge/history/L1.json"
            pre_rows = [
                {"id": f"ROW-{i:06d}", "subject": "file:a.py@absent", "r": "a"} for i in range(n)
            ]
            post_rows = [{**r, "r": "b"} for r in pre_rows]
            id_reads = [0]

            def _counted_sval(row: Any, key: str, *args: Any, cnt: list[int] = id_reads) -> str:
                if key == "id":
                    cnt[0] += 1
                return orig_sval(row, key, *args)

            pair_docs = ({"rows": pre_rows}, {"rows": post_rows})
            with patch.object(cp_draft, "sval", side_effect=_counted_sval):
                hcache = cp_ckpt.HistoryDiffCache(lambda _f, d=pair_docs: d)
                for d_i in dirs_s:
                    eq(
                        sr._check_history_delta(
                            hcache, frozenset({hf_rel}), (hf_rel,), pl_s, d_i.target
                        ),
                        [],
                    )
            eq(id_reads[0], 2 * n)
        # Actual citation authoring inside shared_card_authoring_scope builds code inventory once at 2 & 5 cards.
        list(_w(code_wt / f"src/c{i}.py", f"def c{i}():\n    return {i}\n") for i in range(5))
        for n_cards in (2, 5):
            smem = root / f"cite-scale-{n_cards}"
            _wj(
                smem / "knowledge" / "layout.json",
                {"schema": "ar-memory-layout/v2", "conversion": "1"},
            )
            tree_calls = [0]

            def _counted_wct(*args: Any, cnt: list[int] = tree_calls, **kw: Any) -> str:
                cnt[0] += 1
                return orig_wct(*args, **kw)

            with (
                patch.object(cp_apply._ca, "worktree_candidate_tree", side_effect=_counted_wct),
                cp_apply.shared_card_authoring_scope(code_wt),
            ):
                for i in range(n_cards):
                    crel = f"onboarding/src/c{i}.py.md"
                    plan_c = s1_r.plan_card_decision(
                        None,
                        s1_r.CardDecision(
                            card=crel,
                            action="create",
                            add_citations=[
                                s1_r.StructuredCitation(
                                    finding="App entrypoint.",
                                    anchor="def run",
                                    source="src/app.py",
                                )
                            ],
                        ),
                        code_root=code_wt,
                        scope=s1_r.CardPlanScope(code_root=code_wt, memory_root=smem),
                    )
                    ar = cp_apply.apply_card_plan(smem, code_wt, plan_c, author="test")
                    tc.assertTrue(ar.ok, ar.error)
            eq(tree_calls[0], 1)


class CurationPipelineScopedRepairTests(unittest.TestCase):
    def test_scoped_repair_prose_invariance_confinement_renewal_and_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, root = Path(tmp), Path(tmp) / "repair"
            _assert_prose_invariance_and_directive_semantics(self, base / "scope")
            _assert_f01_f02_f03_f04_f16_contracts(self, base / "hardening")
            c, _r, ct, td = fx.build_leaf_world(root)
            ck, ct_t, mt = fx.sample_checkpoint(ct, root / "round-1")
            vj0, _ = fx.write_repair_verdict_fixture(root, ck, ct_t, mt, td)
            cfg = _leaf_cfg(ct, c.config_path, c.coordination_root, root / "round-2")
            _assert_inprocess_kic(self, root, ct.contract_path, cfg)
            with self.subTest("mutated verdict digest fails closed with CHECKPOINT_DRIFT"):
                rbad = _run_rep(cfg, vj0, "0" * 64, fx.ScriptedBackend([]))
                self.assertEqual(rbad.stop_reason, "checkpoint_drift")
            vj, vs, mt2 = _assert_rollback_and_noop(self, root, cfg, ct, td)
            with self.subTest("full 3-class repair + partial briefs receipt + KIC delta 0 new"):
                _assert_full_scoped_repair(self, root, cfg, (vj, vs), mt2)
            _assert_receipt_repair_flow(self, base / "receipt")


class TestMemoryTransactionAndPublisher(unittest.TestCase):
    """Isolated candidate transaction parity, guards, zero-live-write failures, and Publisher."""

    def test_transaction_parity_id_preservation_cas_pruning_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            world = _build_tx_world(base / "tx")
            _assert_tx_parity_and_id_preservation(self, world)
            _assert_tx_cas_and_pruning(self, world)
            _assert_tx_raise_and_busy_lease(self, world)
            _assert_atomic_raise_coherence_end_to_end(self, base / "atomic-coh-raise")
            _assert_promotion_safety_and_sigterm(self, base / "f01-f02")
            _assert_live_route_index_refresh_and_rollback(self, base / "f03")
            _assert_dirty_onboarding_route_index(self, base / "f03-dirty")

    def test_zero_live_writes_on_failures_and_shared_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            world = _build_tx_world(base / "tx")
            _assert_zero_live_writes_on_failures(self, world)
            _assert_shared_publisher(self, world)
            _assert_scratch_mqc_isolation_and_typed_worklist(self, _build_tx_world(base / "mqc"))
            _assert_f14_mixed_worklist_and_distinct_id_dedup(self)
            _assert_coherence_binding_and_drift(self, _build_tx_world(base / "coh"))
            _assert_f05_judgment_time_evidence_drift(self, _build_tx_world(base / "f05"))
            _assert_f05_canonical_live_prepare_drift(self, _build_tx_world(base / "f05-live"))
            r1w = _build_tx_world(base / "r1")
            _assert_admission_and_r1_confinement(self, base / "r1", r1w)
            _assert_r1_orchestrator_partial_briefs(self, base / "r1", r1w)
