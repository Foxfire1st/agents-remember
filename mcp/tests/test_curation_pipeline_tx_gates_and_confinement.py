"""MemoryTransaction scratch MQC/coherence drift, Round-1 confinement, and shared Publisher tests."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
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
from agents_remember.application.curation_pipeline.repair import scoped_repair as sr
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as s3_coh
from agents_remember.application.curation_pipeline.stage3 import publish as s3_pub
from agents_remember.application.curation_pipeline.stage3.mqc import (
    extract_structured_mqc_findings,
)
from agents_remember.errors import CuratorCoherenceError
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome, RepairDirective
from agents_remember.models.lifecycles import curator_coherence as cc_models
from agents_remember.worktrees.integration.closeout import curator_coherence_judgments as ccj
from agents_remember.worktrees.integration.closeout import curator_coherence_paths as ccp
from agents_remember.worktrees.integration.lifecycle import lifecycle_operation_location as loc_mod
from curator_coherence_test_support import write_curator_attestation, write_curator_task_topology
from test_curation_pipeline_tx_promotion import _seed_raise_decision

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
        eq((ma.exception.stop_reason, cblk), (SR.GATE_FAILED, []))
        eq((lm / _APP_MD).read_bytes(), v2b)
        with tc.assertRaises(HarnessAbort) as ca:
            _rpub(b"# v4\n", lambda: _MQC_OK, lambda _p: (CO.VALIDATION_FAILED, {"ok": False}))
        eq((ca.exception.stop_reason, (lm / _APP_MD).read_bytes()), (SR.GATE_FAILED, v2b))


class TestMemoryTransactionGatesAndConfinement(unittest.TestCase):
    """Zero-live-write failure isolation, coherence binding drift, and Round-1 confinement."""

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
