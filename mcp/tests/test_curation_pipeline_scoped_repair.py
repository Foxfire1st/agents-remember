"""Subtest-packed tests for scoped repair confinement, MemoryTransaction isolation, and Publisher."""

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
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline import publisher as pub_mod
from agents_remember.application.curation_pipeline import worktree_tx as wt_mod
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
    extract_structured_mqc_findings,
)
from agents_remember.application.curation_pipeline.assembler import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.orchestrator import run_curation_pipeline
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_FILENAME,
    capture_live_tree,
    load_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as s3_coh
from agents_remember.application.curation_pipeline.stage3 import publish as s3_pub
from agents_remember.application.curation_pipeline.stage3 import repair_scope as rs
from agents_remember.application.curation_pipeline.stage3 import review_repair as rr
from agents_remember.cli.curate_execution import execute_pipeline_receipt
from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.file_lock import try_file_lease
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome
from agents_remember.models.lifecycles import curator_coherence as cc_models
from agents_remember.worktrees.integration.closeout import curator_coherence_judgments as ccj
from agents_remember.worktrees.integration.closeout import curator_coherence_paths as ccp
from agents_remember.worktrees.integration.lifecycle import lifecycle_operation_location as loc_mod
from agents_remember.worktrees.worktree_contract import WorktreeContract
from curator_coherence_test_support import write_curator_attestation, write_curator_task_topology

_CITE_OK = dict(ok=True, refused=[], unresolvedTargets=[], unreadableSidecars=[])
_MQC_GATE = {"state": "pass", "openItemCount": 0, "violationCount": 0}
_MQC_OK: dict[str, Any] = {"ok": True, "blockingCount": 0, "knowledgeGateSummary": _MQC_GATE}
_MQC_OK["qualityChecklistStatus"] = "ready-for-closeout"
_WT = "agents_remember.application.curation_pipeline.worktree_tx"
_RR = "agents_remember.application.curation_pipeline.stage3.review_repair"
_CE = "agents_remember.cli.curate_execution"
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


def _ent(eid: str = "ENT-1", **kw: Any) -> dict[str, Any]:
    b = dict(id=eid, statement="Rule.", kind="clause", disposition="satisfied", evidence="ev")
    return {**b, "found_at": [], **kw}


def _run_rep(cfg: PipelineConfig, vj: Path, vs: str, be: Any) -> Any:
    kw: dict[str, Any] = dict(repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be)
    return rr.run_scoped_review_repair(cfg, **kw)


def _pub_abort(tc: unittest.TestCase, tx: Any, **kw: Any) -> Any:
    with tc.assertRaises(HarnessAbort) as err:
        _Pub().promote_and_finalize(tx, refresh_briefs=False, **kw)
    return err.exception.stop_reason


def _assert_scoped_reask_formatting(tc: unittest.TestCase) -> None:
    chk, fmt, eq = rr._check_scoped_record_errors, rr._format_scoped_record_errors, tc.assertEqual
    cases = (
        ({"path": "secret/file.py", "locator": {"kind": "file"}}, "Received an object."),
        ("secret-raw-target", "Received a string."),
        (42, "Received a number."),
        (True, "Received a boolean."),
    )
    for raw_t, phrase in cases:
        p = {"upsert_entries": [_ent(target=raw_t)]}
        s = fmt(chk(p), p)
        tc.assertTrue("upsert_entries[1] (ENT-1)" in s and phrase in s)
        tc.assertIn("'target' must be a JSON array, even for a single target.", s)
        tc.assertTrue(all(bad not in s for bad in ("secret/file.py", "secret-raw-target", " | ")))
    ok_t = [dict(path="src/app.py", locator={"kind": "file"}, rationale="Owns rule.")]
    valid = _ent(target=ok_t)
    eq(chk({"upsert_entries": [valid]}), [])
    mix = {"upsert_entries": [valid, _ent("ENT-2", target={"path": "x.py"})]}
    ms = fmt(chk(mix), mix)
    tc.assertTrue("upsert_entries[2] (ENT-2)" in ms and "Received an object." in ms)
    evp = {"upsert_entries": [_ent("ENT-EV", target=[], evidence={"k": "secret"})]}
    es = fmt(chk(evp), evp)
    tc.assertIn("'evidence' must be a JSON string or a JSON array of strings.", es)
    tc.assertNotIn("secret", es)
    h = dict(subject="INV-AAA111", disposition="kept", reason="ok", ref="raw", considered="raw")
    hs = fmt(chk({"upsert_history": [h]}), {"upsert_history": [h]})
    tc.assertTrue("upsert_history[1] (INV-AAA111)" in hs and "'ref' must be a JSON object" in hs)
    tc.assertTrue("'considered' must be a JSON array" in hs and "raw" not in hs)
    e1, e2 = (
        dict(where="entries[9] (ENT-X)", message="'target' is a list"),
        dict(where="entries[1] (ENT-Y)", message="other"),
    )
    ns = fmt([e1, e2], {})
    tc.assertTrue("upsert_entries[9] (ENT-X)" in ns and "Received " not in ns)
    tc.assertIn("upsert_entries[1] (ENT-Y): other", ns)


def _assert_scoped_reask_roundtrip(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, ct: WorktreeContract, td: Path
) -> None:
    assert ct.memory_worktree is not None
    eq, mw = tc.assertEqual, ct.memory_worktree
    ck, ctree, mtree = fx.sample_checkpoint(ct, root / "round-1-reask")
    vj, vs = fx.write_repair_verdict_fixture(root, ck, ctree, mtree, td)
    emp: dict[str, Any] = {"upsert_records": [], "upsert_history": []}
    tobj = dict(path="src/app.py", locator={"kind": "file"}, rationale="secret-a1")
    bad1 = {**emp, "upsert_entries": [_ent("ENT-R100", invariant_id="INV-AAA111", target=tobj)]}
    bad2 = {
        **emp,
        "upsert_entries": [_ent("ENT-R100", invariant_id="INV-AAA111", target="secret-a2")],
    }
    pre, fbe = _cap(mw), fx.ScriptedBackend([{"items": []}, bad1, bad2])
    rf = _run_rep(cfg, vj, vs, fbe)
    eq((rf.stop_reason, rf.phases["stop"]["reason"]), ("gate_failed", "repair_exhausted"))
    pr = fbe.calls[-1].user_prompt
    tc.assertTrue("upsert_entries[1] (ENT-R100)" in pr and "Received an object." in pr)
    tc.assertTrue('"target": [{"path": "relative/file.py"' in pr and "secret-a1" not in pr)
    tc.assertTrue("Received a string." in rf.detail and "secret-a2" not in rf.detail)
    eq(_cap(mw), pre)
    brec = {"upsert_records": [dict(id="INV-UNLISTED", kind="invariant", statement="x")]}
    eq(
        _run_rep(cfg, vj, vs, fx.ScriptedBackend([{"items": []}, bad1, brec])).stop_reason,
        "repair_target_violation",
    )
    ok_t = [dict(path="src/app.py", locator={"kind": "file"}, rationale="Owns rule.")]
    val2 = {**emp, "upsert_entries": [_ent("ENT-R100", invariant_id="INV-AAA111", target=ok_t)]}
    cf = _w(root / "coh_r100.json", '{"candidates": []}')

    def _wh(sb: Any, _p: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            _w(
                sb.cfg.memory_root / "knowledge/invariants/INV-AAA111.json",
                '{"id": "INV-AAA111", "statement": "Up."}\n',
            )
        return {"ok": True, "state": "written", "problems": []}

    with _patch_br(wh=_wh, mqc=_MQC_OK, coh=_coh_seq(cf, "dig-r100"), kic=_kic_ok()):
        rok = _run_rep(cfg, vj, vs, fx.ScriptedBackend([{"items": []}, bad1, val2]))
    tc.assertTrue(rok.ok and rok.counts["itemReasks"] == 1, rok.detail)
    tc.assertTrue((mw / "knowledge/invariants/INV-AAA111.json").is_file())


def _assert_full_scoped_repair(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, verdict: tuple[Path, str], mtree: str
) -> None:
    eq, (vj, vs) = tc.assertEqual, verdict
    cj = _w(root / "coh_candidates.json", '{"candidates": []}')
    bcalls: list[tuple[str, ...]] = []

    def _wh(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            _w(sb.cfg.memory_root / _HIST, hp.read_text(encoding="utf-8"))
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
    eq(len([c for c in logged if c.startswith("r2-call-")]), 4)
    invs = [f for f in prov["dispositionFlips"] if f["subject"] == "INV-AAA111"]
    dpds = [f for f in prov["dispositionFlips"] if f["subject"] == "DPD-DOC111"]
    tc.assertTrue(len(invs) == 1 and invs[0]["trigger"].startswith("reviewer_finding:MF-2:"))
    eq((dpds[0]["afterDisposition"], ckpt.round_num), ("deferred", 2))
    tc.assertNotEqual(ckpt.memory_tree_id, mtree)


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


def _assert_verdict_scoping_and_confinement(tc: unittest.TestCase, root: Path) -> None:
    _c, _r, ct, _td = fx.build_leaf_world(root)
    assert ct.memory_worktree is not None
    mem, SF, eq = ct.memory_worktree, rs.SealedFindingSpec, tc.assertEqual

    def _sp(
        md: Path, fids: tuple[str, ...], sl: tuple[rs.SealedFindingSpec, ...]
    ) -> rs.RepairVerdictSpec:
        return rs.RepairVerdictSpec(
            1, 2, "a" * 40, "b" * 40, root / CHECKPOINT_FILENAME, md.name, md, fids, sl
        )

    with tc.subTest("< 8KB verdict excludes passed targets, MF-1 vs MF-10 & subjects"):
        body = (
            f"# Memory Review — Round 1\n\n## Passed checks\n- INV-BBB222 clean; DPD-OLD999 clean; {_OTH_MD} clean.\n\n"
            f"## Findings\n- MF-10 (closed): Fix INV-CCC333 and {_OTH_MD}.\n"
            f"- MF-1: Update {_APP_MD} card prose.\n- MF-2: Re-evaluate INV-AAA111 and defer DPD-DOC111.\n"
        )
        vmd = _w(root / "short_verdict.md", body)
        sl = (
            SF("MF-1", f"Update {_APP_MD}"),
            SF("MF-2", "Re-evaluate INV-AAA111 and defer DPD-DOC111"),
        )
        sc = rs.derive_repair_target_scope(mem, _sp(vmd, ("MF-1", "MF-2"), sl))
        eq(sc.allowed_cards, frozenset({_APP_MD}))
        tc.assertTrue({"INV-AAA111", "DPD-DOC111"}.issubset(sc.allowed_record_ids))
        tc.assertTrue(
            all(b not in sc.allowed_record_ids for b in ("INV-BBB222", "INV-CCC333", "DPD-OLD999"))
        )
        tc.assertNotIn(_OTH_MD, sc.allowed_cards)
        eq(sc.allowed_rejudgment_subjects, {"INV-AAA111": "MF-2"})
        eq(sc.allowed_record_findings["DPD-DOC111"], "MF-2")

    with tc.subTest("unrelated verdict rejected; card-only MF-1 skips knowledge repair"):
        unrel = _w(root / "unrelated.md", "# Unrelated\nNo findings.\n")
        mf1 = (SF("MF-1", f"Check {_APP_MD}"),)
        with tc.assertRaises(HarnessAbort) as ab:
            rs.derive_repair_target_scope(mem, _sp(unrel, ("MF-1",), mf1))
        eq(ab.exception.stop_reason, StopReason.REPAIR_TARGET_VIOLATION)
        co = _w(root / "card_only.md", "# Memory Review Verdict: BLOCK\n- MF-1: check app.py.md\n")
        co_sc = rs.derive_repair_target_scope(mem, _sp(co, ("MF-1",), mf1))
        tc.assertFalse(co_sc.needs_knowledge_repair)
        onb_rec = {"upsert_records": [dict(kind="onboarding", id="onboarding:src/app.py")]}
        tc.assertTrue(rr._check_scoped_record_errors(onb_rec))

    with tc.subTest("patch, merged-work & changed-paths confinement guards"):
        de = [
            {"id": "ENT-AAA", "invariant_id": "INV-AAA111"},
            {"id": "ENT-BBB", "invariant_id": "INV-BBB222"},
        ]
        ur = [{"id": "INV-AAA111", "key": "INV-BBB222", "kind": "invariant"}]
        bp = dict(upsert_entries=[{}], upsert_records=ur, remove_entry_ids=["ENT-BBB", ""])
        bp["remove_record_keys"] = [""]
        tc.assertGreaterEqual(len(rs.check_patch_target_confinement(bp, sc, draft_entries=de)), 5)
        mw_errs = rs.check_merged_work_confinement(
            [], [{"id": "INV-BBB222", "kind": "invariant"}], [], sc
        )
        eq(len(mw_errs), 1)
        okp = [_APP_SC, _HIST]
        offp = ["knowledge/history/261210-OTHER-L9.json", "onboarding/src/other.py.json"]
        eq(rs.check_changed_paths_confinement(okp, sc, leaf_id=_LEAF), [])
        eq(rs.check_changed_paths_confinement([*okp, *offp], sc, leaf_id=_LEAF), offp)
        _w(root / "bad_verdict.json", '{"schema": "wrong"}')
        with tc.assertRaises(HarnessAbort):
            rs.load_repair_verdict_spec(root / "bad_verdict.json")

    with tc.subTest("scoped reask formatting"):
        _assert_scoped_reask_formatting(tc)


def _assert_rollback_and_noop(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, ct: WorktreeContract, td: Path
) -> tuple[Path, str, str]:
    assert ct.memory_worktree is not None
    eq, mw = tc.assertEqual, ct.memory_worktree
    sc = _w(mw / _APP_SC, '{"path":"src/app.py","v":1}\n')
    ck, ctree, mtree = fx.sample_checkpoint(ct, root / "round-1-sc")
    vj, vs = fx.write_repair_verdict_fixture(root, ck, ctree, mtree, td)
    orig = sc.read_bytes()

    def _mut(sb: Any, *_a: Any, **_kw: Any) -> dict[str, Any]:
        _w(sb.cfg.memory_root / _APP_SC, '{"path":"src/app.py","v":2}\n')
        return dict(_CITE_OK)

    with tc.subTest("off-target record, KIC new report & MQC failure leave live untouched"):
        r0 = [dict(subject="INV-AAA111", disposition="changed", effect="clarify", reason="ok")]
        off = (r0, [dict(id="INV-BBB222", kind="invariant", fields={"statement": "sneaky"})], [])
        with (
            _patch_br(cite=_mut, route_index=False, kic=_kic_ok()),
            patch(f"{_RR}._execute_rejudgments", return_value=off),
        ):
            roff = _run_rep(cfg, vj, vs, fx.build_full_repair_backend())
        eq((roff.stop_reason, capture_live_tree(mw)), ("repair_target_violation", mtree))
        eq(sc.read_bytes(), orig)

        cand = _w(root / "coh_kic.json", '{"candidates": []}')
        v1 = dict(rule="R99", path=_APP_SC, field="references.0.targets.0", message="m")
        kics = [_kic_ok([v1]), _kic_ok([v1, {**v1, "field": "references.1.targets.0"}])]
        wh_ok = {"ok": True, "state": "written"}
        with _patch_br(cite=_mut, wh=wh_ok, mqc=_MQC_OK, coh=_coh_seq(cand, "d"), kic=kics):
            rk = _run_rep(cfg, vj, vs, fx.build_full_repair_backend())
        eq((rk.ok, rk.phases["knowledge_integrity_check"]["newReportCount"]), (False, 1))
        eq((capture_live_tree(mw), sc.read_bytes()), (mtree, orig))

        bmqc = dict(ok=False, blockingCount=1, qualityChecklistStatus="blocked", repairFindings=[])
        with _patch_br(cite=_CITE_OK, wh=wh_ok, mqc=bmqc, kic=_kic_ok()):
            rm = _run_rep(replace(cfg, max_repair_rounds=0), vj, vs, fx.build_full_repair_backend())
        eq((rm.stop_reason, rm.phases["stop"]["reason"]), ("gate_failed", "mqc_repair_exhausted"))
        eq((capture_live_tree(mw), sc.read_bytes()), (mtree, orig))

    with tc.subTest("zero net progress fails closed with repair_no_progress"):
        nop_p = dict(upsert_entries=[], upsert_records=[], upsert_history=[])
        noop = fx.ScriptedBackend([{"items": [dict(id=_APP_MD, action="keep")]}, nop_p])
        with _patch_br(kic=_kic_ok()):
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


def _assert_tx_raise_and_busy_lease(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm = tc.assertEqual, w.live_mem
    with tc.subTest("allow_developer_raise=False refusal & busy writer lease"):
        tc.assertFalse(w.cfg.allow_developer_raise)
        h = [dict(subject="INV-AAA111", disposition="raise", question="Keep?")]
        rp, pre = (
            _wj(w.root / "raise.json", dict(entries=[], records=[], history=h)),
            _surface(w.contract),
        )
        with _Tx(w.tx_cfg) as tx:
            reps = (
                InProcessARBridge(w.cfg).write_handoff(rp, commit=True),
                w.sb(tx).write_handoff(rp, commit=True),
            )
        for r in reps:
            vp = (r.get("validationProblems") or [])[0]
            eq((r["ok"], r["state"], vp["code"]), (False, "refused", "developer_raise_forbidden"))
            eq(
                (vp["where_section"], vp["where_field"], vp["target_id"]),
                ("history", "disposition", "INV-AAA111"),
            )
            eq(r["writeManifest"], dict(written=[], removed=[], external_written=[]))
        eq(_surface(w.contract), pre)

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
            s0 = Stage0State(_LEAF, "261210_demo/01_leaf.json", "abc", {}, {}, {}, [], {})
            cli = BatchModelClient(backend=be, system_prompt="sys")
            res3 = s3_pub.Stage3Result(handoff_path=w.root / "h.json")
            a1 = (s_cfg, s0, Stage1Result(), Stage2Result(), sb, cli)
            s3_ctx = s3_pub._Stage3Context(*a1, HandoffDraft(), ProvenanceLedger(), res3)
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


def _assert_zero_live_writes_on_failures(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, base = tc.assertEqual, _surface(w.contract)
    ids = frozenset({"INV-AAA111", "onboarding:src/app.py"})
    m2 = {"INV-AAA111": "MF-2"}
    sc = rs.RepairTargetScope(frozenset({_APP_MD}), ids, m2, m2, True, True, True, ())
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


class CurationPipelineScopedRepairTests(unittest.TestCase):
    def test_scoped_repair_scoping_confinement_renewal_and_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, root = Path(tmp), Path(tmp) / "repair"
            _assert_verdict_scoping_and_confinement(self, base / "scope")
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
            with self.subTest("scoped knowledge reask carries where/entry/example"):
                _assert_scoped_reask_roundtrip(self, root, cfg, ct, td)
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
