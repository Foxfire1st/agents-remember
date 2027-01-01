"""MemoryTransaction parity, CAS promotion safety, SIGTERM deferral, and route-index rollback tests."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline import publication_fs as pub_fs
from agents_remember.application.curation_pipeline import publisher as pub_mod
from agents_remember.application.curation_pipeline import worktree_tx as wt_mod
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.repair import scoped_repair as sr
from agents_remember.kernel.file_lock import try_file_lease
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.integration.closeout import curator_coherence_paths as ccp
from agents_remember.worktrees.integration.lifecycle import lifecycle_operation_location as loc_mod
from agents_remember.worktrees.worktree_contract import write_contract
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
        eq(ferr.exception.stop_reason, StopReason.GATE_FAILED)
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
        _assert_busy_lease_prevents_scratch(tc, w)


def _assert_busy_lease_prevents_scratch(tc: unittest.TestCase, w: _TxWorld) -> None:
    eq, lm = tc.assertEqual, w.live_mem
    with tc.subTest("busy writer lease aborts scratch creation cleanly"):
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
    r2, rep = pub_fs._renameat2, os.replace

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

        with _Tx(cfg) as tx, patch.object(pub_fs, "_renameat2", _ex):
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

    with _Tx(cfg) as tx, patch.object(pub_fs, "_renameat2", _del):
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
            patch.object(pub_fs, "_renameat2", side_effect=enosys),
            patch.object(os, "replace", _spy),
        ):
            _w(tx.active_memory_root / "new.md", "cand-new")
            eq(_pub_abort(tc, tx), SR.SCHEMA_OR_REGISTRY_DRIFT)
        eq(((mem / "new.md").exists(), hits, list(mem.glob("*.tx-tmp"))), (False, [], []))
        with _Tx(cfg) as tx, patch.object(pub_fs, "_renameat2", side_effect=enosys):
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

        orig = wt_mod._write_candidate_bytes

        def _edit_u(dst: Path, data: bytes, mode: int = 0o644) -> None:
            orig(dst, data, mode)
            _w(mem / "untouched.md", "ext-u")

        with _Tx(cfg) as tx, patch.object(wt_mod, "_write_candidate_bytes", _edit_u):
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


class TestMemoryTransactionPromotion(unittest.TestCase):
    """Isolated candidate transaction parity, CAS guards, raise staging, and route-index rollback."""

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
