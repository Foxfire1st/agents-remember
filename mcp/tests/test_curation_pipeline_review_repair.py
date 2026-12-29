"""Deterministic subtest-packed tests for post-MQC checkpoint, BLOCK auth, cumulative verdicts & Paseo revisit."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.backends.preflight import (
    SUPPORTED_HOST_SEAT_HARNESS,
    host_seat_exclusion_error,
    pinned_paseo_version,
    unsupported_host_seat_reason,
)
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_FILENAME,
    CHECKPOINT_REFS_FILENAME,
    capture_live_tree,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    verify_checkpoint_live_trees,
)
from agents_remember.application.curation_pipeline.repair.scoped_repair import (
    _kic_reports,
    run_scoped_review_repair,
)
from agents_remember.application.file_briefs.folder import WriteReport as BriefWriteReport
from agents_remember.application.worktree_services import (
    bind_worktree_services,
    build_default_worktree_services,
)
from agents_remember.cli.paseo_catalog import is_role_launch_provider_offered
from agents_remember.cli.paseo_launch import (
    CURATOR_OBSERVER_PROVIDER,
    StartingAgent,
    curator_observer_role_start_refusal,
)
from agents_remember.cli.pipeline.intake import (
    PipelineIntakeError,
    _rollback_starting_to_held,
    handle_pipeline_role_message,
    validate_canonical_code_pass_state,
    verify_code_pass_evidence,
)
from agents_remember.cli.pipeline.observer_journal import (
    PipelineJournalWriter,
    pipeline_journal_path,
    sanitize_journal_event,
)
from agents_remember.cli.pipeline.repair import UNSTRUCTURED_REVIEW_DIRECTIVES
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    ObserverState,
    PipelineSeatStore,
)
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_registry_recovery import is_live_detached_pipeline_receipt
from agents_remember.kernel.agentic_settings import CuratorProfileSettings
from agents_remember.kernel.primitives import paseo_host_contract
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools.knowledge import knowledge_read_payload
from agents_remember.mcp.tools.knowledge_views.read_request import ReadToolRequest
from agents_remember.models.curation_pipeline import RepairDirective
from agents_remember.models.role_agents import RoleMessageCall, RoleMessageResponse
from agents_remember.serving.paseo.paseo_packages import installed_lock_matches
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.store import write_task_doc
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    curator_coherence_paths,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    publish_new_lifecycle_operation_location,
)
from agents_remember.worktrees.review_history import begin_task_review, record_task_review
from agents_remember.worktrees.services import reset_worktree_services
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_repair_fixtures import (
    ScriptedBackend,
    build_full_repair_backend,
    build_leaf_world,
    build_paseo_impact_fixture,
    build_tx_world,
    make_leaf_cfg,
    make_review_state,
    sample_checkpoint,
    setup_block_auth_world,
    write_mem_state,
    write_repair_verdict_fixture,
)

_CKPT_MOD = "agents_remember.application.curation_pipeline.post_mqc_checkpoint"
_WT_MOD = "agents_remember.application.curation_pipeline.worktree_tx"
_CITE_OK = {"ok": True, "refused": [], "unresolvedTargets": [], "unreadableSidecars": []}
_MQC_OK = dict(
    ok=True,
    blockingCount=0,
    qualityChecklistStatus="ready-for-closeout",
    knowledgeGateSummary={"state": "pass", "openItemCount": 0, "violationCount": 0},
)
_KIC_OK = {"ok": True, "state": "reported", "refusalCount": 0, "reportCount": 0, "violations": []}
_R2_APP_CARD = dict(
    card="onboarding/src/app.py.md",
    action="update",
    summary="Update Role for return 2 and extra (r2).",
    section_edits=[
        dict(heading="## Role", operation="replace", body="Runs app returning 2 and extra (r2).")
    ],
)


def _assert_verdict_binding_and_kic_regressions(tc: unittest.TestCase) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, contract, task_dir = build_leaf_world(root)
        assert contract.memory_worktree is not None
        ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "r1")
        verdict_json, verdict_sha = write_repair_verdict_fixture(
            root, ckpt_path, code_tree, mem_tree, task_dir
        )
        cfg = PipelineConfig(
            contract_path=contract.contract_path,
            code_root=contract.code_worktree,
            memory_root=contract.memory_worktree,
            out_dir=root / "r2",
            config_path=config.config_path,
            ar=PipelineARSettings(repo_id="demo-repo", coordination_root=config.coordination_root),
        )
        # Missing memoryReviewState -> fail CLOSED with CHECKPOINT_DRIFT.
        leaf_path = config.coordination_root / "tasks" / "demo-repo" / _ref.path
        orig_doc = json.loads(leaf_path.read_text(encoding="utf-8"))
        no_mem = {**orig_doc, "memoryReviewState": None}
        leaf_path.write_text(json.dumps(no_mem), encoding="utf-8")
        res_missing = run_scoped_review_repair(
            cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=ScriptedBackend([]),
        )
        tc.assertEqual(res_missing.stop_reason, "checkpoint_drift")

        # KIC Counter multiplicity & field differentiation.
        v_a = {
            "rule": "R22.3",
            "path": "onboarding/src/app.py.json",
            "field": "references.0.targets.0",
            "message": "m",
        }
        v_b = {
            "rule": "R22.3",
            "path": "onboarding/src/app.py.json",
            "field": "references.1.targets.0",
            "message": "m",
        }
        pre_c = _kic_reports({"violations": [v_a]})
        tc.assertEqual(sum((_kic_reports({"violations": [v_a, v_a]}) - pre_c).values()), 1)
        tc.assertEqual(sum((_kic_reports({"violations": [v_a, v_b]}) - pre_c).values()), 1)


@contextmanager
def _patch_repair_bridge(cand_path: Path, write_handoff: Any = None) -> Any:
    cand_path.write_text('{"candidates": []}\n', encoding="utf-8")
    prep = dict(
        ok=True,
        state="prepared",
        preparedBindingDigest="dig-r2",
        candidatesPath=cand_path.as_posix(),
        candidateCount=0,
    )
    coh_replies = [
        prep,
        {"ok": True, "state": "published"},
        {"ok": True, "state": "valid", "closeoutReady": True},
    ]

    def _default_wh(sb: Any, hp: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            hist = sb.cfg.memory_root / "knowledge/history/261210-DM-L1.json"
            hist.parent.mkdir(parents=True, exist_ok=True)
            cur = json.loads(hist.read_text(encoding="utf-8")) if hist.is_file() else {}
            inc = json.loads(hp.read_text(encoding="utf-8"))
            by_s = {
                r["subject"]: r
                for r in (cur.get("rows") or cur.get("history") or ())
                if isinstance(r, dict) and r.get("subject")
            }
            for r in inc.get("history") or ():
                if isinstance(r, dict) and r.get("subject"):
                    by_s[r["subject"]] = r
            hist.write_text(json.dumps({"rows": list(by_s.values())}), encoding="utf-8")
            for rec in inc.get("records") or ():
                if isinstance(rec, dict) and (rid := str(rec.get("id") or "")):
                    sub = {"DPD": "dependents", "INV": "invariants", "FAM": "families"}.get(
                        rid.partition("-")[0], "records"
                    )
                    rp = sb.cfg.memory_root / "knowledge" / sub / f"{rid}.json"
                    rp.parent.mkdir(parents=True, exist_ok=True)
                    rp.write_text(json.dumps(rec), encoding="utf-8")
        return {"ok": True, "state": "written"}

    with ExitStack() as st:
        for attr, val in (
            ("route_index_refresh", {"ok": True}),
            ("citation_fix", _CITE_OK),
            ("memory_quality_check", _MQC_OK),
            ("knowledge_integrity_check", _KIC_OK),
        ):
            st.enter_context(patch.object(InProcessARBridge, attr, return_value=val))
        st.enter_context(
            patch.object(InProcessARBridge, "write_handoff", new=write_handoff or _default_wh)
        )
        st.enter_context(
            patch.object(InProcessARBridge, "curator_coherence", side_effect=coh_replies)
        )
        yield


def _seed_real_authority_topology(tc: unittest.TestCase, w: Any, root: Path) -> InProcessARBridge:
    (w.live_mem / "onboarding/overview.md").write_text("# Root\n\n## Purpose\n\nDemo.\n", "utf-8")
    (w.live_mem / "onboarding/src/app.py.md").write_text(
        "# app.py\n\n## Role\n\nRuns app returning 2 and extra.\n", "utf-8"
    )
    base = dict(slug="task", kind="master", status="inProgress", repo="demo-repo")
    base["createdAt"] = "2026-12-12T00:00:00Z"
    node = dict(repository="demo-repo", path="261210_demo/task.json")
    sub = dict(number="261210-DM-L1", name="Demo Leaf", file="01_leaf.md", status="inProgress")
    spr: dict[str, Any] = {
        **base,
        "id": "SPR-1",
        "title": "Sprint",
        "orchestrates": ["261210_demo"],
    }
    spr.update(integrationBranch="sprint/demo", executionGraph={"nodes": [node], "edges": []})
    mst: dict[str, Any] = {**base, "id": "261210-DM", "title": "Demo Master"}
    mst.update(executionNature="organizational", subTasks=[sub])
    write_task_doc(w.coord / "tasks/demo-repo/sprint", TaskDocument.model_validate(spr))
    write_task_doc(w.contract.task_root, TaskDocument.model_validate(mst))
    publish_new_lifecycle_operation_location(
        w.contract, contract_text=w.contract.contract_path.read_text("utf-8")
    )
    bridge, hp = InProcessARBridge(w.cfg), root / "r1-handoff.json"
    rows = [
        dict(subject=s, disposition="updated", reason="r1")
        for s in ("onboarding:overview", "onboarding:src/app.py")
    ]
    hp.write_text(json.dumps({"entries": [], "records": [], "history": rows}), "utf-8")
    tc.assertTrue(bridge.write_handoff(hp).get("ok") and bridge.route_index_refresh().get("ok"))
    return bridge


def _coh_judgments(cands: list[dict[str, Any]], rationale: str) -> list[dict[str, Any]]:
    return [
        {**c, "disposition": "reconciled", "rationale": rationale, "evidenceRef": "code:src/app.py"}
        for c in cands
    ]


def _setup_real_authority_repair_world(tc: unittest.TestCase, root: Path) -> tuple[Any, ...]:
    w = build_tx_world(root)
    bridge, cp = _seed_real_authority_topology(tc, w, root), str(w.cfg.contract_path)
    mqc = bridge.memory_quality_check()
    tc.assertEqual(
        (mqc.get("blockingCount"), mqc.get("qualityChecklistStatus")), (0, "ready-for-closeout")
    )
    prep = bridge.curator_coherence({"action": "prepare", "contract_path": cp})
    cands = json.loads(Path(prep["candidatesPath"]).read_text("utf-8"))["candidates"]
    pub_req: dict[str, Any] = dict(action="publish", contract_path=cp, delivery_attempt="r1")
    pub_req.update(
        semantic_requirement_revision="261210-DM-L1@v1",
        expected_prepared_binding_digest=prep["preparedBindingDigest"],
        judgments=_coh_judgments(cands, "R1 ok."),
    )
    pub = bridge.curator_coherence(pub_req)
    tc.assertEqual((pub.get("ok"), pub.get("state")), (True, "published"))
    ckpt_path, code_tree, mem_tree = sample_checkpoint(w.contract, root / "r1")
    vtxt = "# Review\n**Verdict:** BLOCK\n- MF-1: Fix onboarding/src/app.py.md\n"
    vmd, vj = root / "mem-r1-block.md", root / "round-2/repair_verdict.json"
    vmd.write_text(vtxt, "utf-8")
    write_mem_state(w.contract.task_root, make_review_state(mem_tree))
    vj.parent.mkdir(parents=True, exist_ok=True)
    mf1_dir = RepairDirective(
        action="edit_card",
        target="onboarding/src/app.py.md",
        reason="Fix onboarding/src/app.py.md",
    ).model_dump(mode="json")
    vdoc: dict[str, Any] = dict(
        schema="ar-curation-repair-verdict/v1", reviewRound=1, repairRound=2
    )
    vdoc.update(
        expectedMemoryTree=mem_tree, expectedCodeTree=code_tree, checkpointPath=ckpt_path.as_posix()
    )
    vdoc.update(verdictRef="role-reports/reviewer/mem-r1-block.md", verdictFilePath=vmd.as_posix())
    vdoc.update(
        verdictFileSha256=hashlib.sha256(vtxt.encode("utf-8")).hexdigest(), verdictFileText=vtxt
    )
    vdoc.update(
        remainingFindingIds=["MF-1"],
        allSealedFindingIds=["MF-1"],
        sealedFindings=[
            {
                "findingId": "MF-1",
                "description": "Fix onboarding/src/app.py.md",
                "directives": [mf1_dir],
            }
        ],
    )
    vpay = json.dumps(vdoc)
    vj.write_text(vpay, "utf-8")
    vs = hashlib.sha256(vpay.encode("utf-8")).hexdigest()
    att, ptr = Path(mqc["attestationPath"]), curator_coherence_paths(w.contract).canonical
    return w, ckpt_path, mem_tree, vj, vs, cands, att, ptr


def _assert_real_late_gate_drift_rollback(
    tc: unittest.TestCase,
    world: tuple[Any, ...],
    cfg: PipelineConfig,
    prior: dict[Path, bytes],
    assert_intact: Any,
) -> None:
    w, _ckpt, _mem_tree, vj, vs, cands, _att, _ptr = world
    orig_coh, ev_path = InProcessARBridge.curator_coherence, w.contract.task_root / "evidence.md"
    ev_path.write_text("reviewed", "utf-8")
    ev_rows = [
        {**row, "evidenceRef": "task:evidence.md"} for row in _coh_judgments(cands, "R2 ok.")
    ]

    def _drift(sb: Any, req: dict[str, Any]) -> dict[str, Any]:
        reply = orig_coh(sb, req)
        if sb.transaction is None and req.get("action") == "prepare":
            ev_path.write_text("modified-during-prepare", "utf-8")
        return reply

    with patch.object(InProcessARBridge, "curator_coherence", _drift):
        be = ScriptedBackend([{"items": [_R2_APP_CARD]}, {"judgments": ev_rows}])
        gres = run_scoped_review_repair(
            cfg, repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be
        )
    tc.assertEqual((gres.ok, gres.stop_reason, gres.checkpoint_path), (False, "gate_failed", ""))
    tc.assertIn("curator-coherence-evidence-drifted", gres.detail)
    assert_intact()
    tc.assertEqual({p: p.read_bytes() for p in prior}, prior)
    ev_path.write_text("reviewed", "utf-8")
    prep = InProcessARBridge(w.cfg).curator_coherence(
        {"action": "prepare", "contract_path": str(w.cfg.contract_path)}
    )
    tc.assertTrue(prep.get("ok"), prep)


def _assert_real_authority_rollback_cases(
    tc: unittest.TestCase, world: tuple[Any, ...], prior_auth: tuple[bytes, bytes, bytes], out: Path
) -> tuple[PipelineConfig, Any]:
    w, ckpt_path, mem_tree, vj, vs, cands, att, ptr = world
    mem, rep = w.live_mem, att.with_suffix(".md")

    def _run(target_cfg: PipelineConfig) -> Any:
        be = ScriptedBackend(
            [{"items": [_R2_APP_CARD]}, {"judgments": _coh_judgments(cands, "R2 ok.")}]
        )
        return run_scoped_review_repair(
            target_cfg, repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be
        )

    def _fail_ckpt(target_dir: Path, _ckpt: Any) -> Path:
        (target_dir / CHECKPOINT_REFS_FILENAME).write_bytes(b"corrupted-partial")
        raise OSError("simulated checkpoint disk full")

    def _assert_intact() -> None:
        tc.assertEqual(
            (capture_live_tree(mem), att.read_bytes(), rep.read_bytes(), ptr.read_bytes()),
            (mem_tree, *prior_auth),
        )

    def _expect_ckpt_fail(target_cfg: PipelineConfig) -> None:
        with (
            patch(f"{_CKPT_MOD}.write_post_mqc_checkpoint", side_effect=_fail_ckpt),
            tc.assertRaisesRegex(OSError, "simulated checkpoint disk full"),
        ):
            _run(target_cfg)
        _assert_intact()

    fresh = out.parent / "r2-fresh"
    _expect_ckpt_fail(replace(w.cfg, out_dir=fresh))
    for name in ("handoff.json", CHECKPOINT_FILENAME, CHECKPOINT_REFS_FILENAME):
        tc.assertFalse((fresh / name).exists(), name)
    out.mkdir(parents=True, exist_ok=True)
    prior = {
        out / "handoff.json": b'{"prior":"handoff"}\n',
        out / CHECKPOINT_FILENAME: b'{"prior":"checkpoint"}\n',
        out / CHECKPOINT_REFS_FILENAME: b'{"prior":"refs"}\n',
    }
    for p, data in prior.items():
        p.write_bytes(data)
    cfg = replace(w.cfg, out_dir=out)
    _expect_ckpt_fail(cfg)
    tc.assertEqual({p: p.read_bytes() for p in prior}, prior)
    tc.assertEqual(load_post_mqc_checkpoint(ckpt_path).memory_tree_id, mem_tree)
    _assert_real_late_gate_drift_rollback(tc, world, cfg, prior, _assert_intact)
    return cfg, _run


def _assert_scoped_repair_checkpoint_rollback_and_retry(tc: unittest.TestCase) -> None:
    bind_worktree_services(build_default_worktree_services())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            world = _setup_real_authority_repair_world(tc, root)
            w, _ckpt, mem_tree, _vj, _vs, _cands, att, ptr = world
            prior_auth = (att.read_bytes(), att.with_suffix(".md").read_bytes(), ptr.read_bytes())
            cfg, run_fn = _assert_real_authority_rollback_cases(tc, world, prior_auth, root / "r2")
            retry = run_fn(cfg)
            tc.assertTrue(retry.ok and retry.stop_reason == "completed", retry.detail)
            new_tree = capture_live_tree(w.live_mem)
            new_ckpt = load_post_mqc_checkpoint(Path(retry.checkpoint_path))
            tc.assertEqual((new_ckpt.round_num, new_ckpt.memory_tree_id), (2, new_tree))
            tc.assertNotEqual(new_tree, mem_tree)
            tc.assertNotEqual(att.read_bytes(), prior_auth[0])
            tc.assertIn(new_tree, att.read_text("utf-8"))
            tc.assertNotEqual(ptr.read_bytes(), prior_auth[2])
            old_dig = json.loads(prior_auth[2].decode("utf-8"))["currentRecordDigest"]
            tc.assertNotEqual(json.loads(ptr.read_text("utf-8"))["currentRecordDigest"], old_dig)
    finally:
        reset_worktree_services()


def _assert_scoped_repair_deferred_sigterm_preserves_publication(tc: unittest.TestCase) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, contract, task_dir = build_leaf_world(root)
        assert contract.memory_worktree is not None
        mem_root = contract.memory_worktree
        ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "r1")
        vj, vs = write_repair_verdict_fixture(root, ckpt_path, code_tree, mem_tree, task_dir)
        cfg = make_leaf_cfg(
            contract, config.config_path, config.coordination_root, root / "r2-sigterm"
        )

        def _briefs_with_sigterm(*_a: Any, **_kw: Any) -> BriefWriteReport:
            curation_lease._SIGTERM_STATE.handle(15, None)
            return BriefWriteReport(
                1, 0, 0, 1, 0.01, written_paths=("briefs/src/app.py.md",), problem="partial brief"
            )

        with (
            curation_lease.sigterm_guard(),
            _patch_repair_bridge(root / "coh-sigterm.json"),
            patch(f"{_WT_MOD}.after_memory_files_written", side_effect=_briefs_with_sigterm),
            tc.assertRaises(curation_lease.TerminationRequested) as exc_ctx,
        ):
            run_scoped_review_repair(
                cfg,
                repair_verdict_path=vj,
                expected_verdict_sha256=vs,
                backend=build_full_repair_backend(),
            )
        res = exc_ctx.exception.run_result
        assert res is not None
        doc = res.to_document()
        prov = json.loads(Path(res.provenance_path).read_text("utf-8"))
        for record in (doc, prov):
            pub = record["phases"]["publication"]
            tc.assertEqual((record["state"], record["stopReason"]), ("stopped", "terminated"))
            tc.assertEqual(
                (record["briefsManifest"]["written"], record["briefsProblem"], pub["briefsStatus"]),
                (["briefs/src/app.py.md"], "partial brief", "partial"),
            )
            tc.assertEqual(
                (pub["briefsManifest"]["written"], pub["briefsProblem"], record["publication"]),
                (["briefs/src/app.py.md"], "partial brief", pub),
            )
        tc.assertEqual(capture_live_tree(mem_root), doc["phases"]["publication"]["liveMemoryTree"])
        tc.assertTrue(Path(res.checkpoint_path).is_file())


def _assert_batch_abort_branches(tc: unittest.TestCase) -> None:
    client = BatchModelClient(backend=ScriptedBackend([]), system_prompt="sys")
    cases = (
        ("permission_refused", False, "", StopReason.PERMISSION_REFUSED),
        ("", True, "", StopReason.PERMISSION_REFUSED),
        ("slice_overflow:too_big", False, "", StopReason.SLICE_OVERFLOW),
        ("json_invalid", False, "bad", StopReason.LLM_SCHEMA_INVALID),
        ("timeout", False, "", StopReason.BACKEND_ERROR),
    )
    for err, tool, detail, expected_reason in cases:
        res = SimpleNamespace(error=err, tool_calls_detected=tool, json_error_detail=detail)
        with tc.assertRaises(HarnessAbort) as ctx:
            client._abort_failed_result("p", "s", res)
        tc.assertEqual(ctx.exception.stop_reason, expected_reason)


def _assert_canonical_code_pass_intake(tc: unittest.TestCase, root: Path) -> None:
    from agents_remember.application.task_docs.task_doc_route_review import (  # noqa: PLC0415
        candidate_identity_for_review,
    )
    from agents_remember.models.task_intent import TaskIntentIdentity  # noqa: PLC0415
    from agents_remember.tasks.route_review import (  # noqa: PLC0415
        ReviewFinding,
        ReviewRound,
        ReviewState,
        RouteReviewRecord,
        RouteReviewUnit,
    )

    with patch.dict(os.environ, {"XDG_CONFIG_HOME": (root / "code-pass-xdg").as_posix()}):
        config, task_ref, contract, task_dir = build_leaf_world(root / "code-pass-world")
    code_id = candidate_identity_for_review(config, contract, "demo-repo", {"reviewKind": "code"})
    assert code_id is not None
    code_tree = capture_live_tree(contract.code_worktree)
    verdict_rel = "role-reports/reviewer/code-r1.md"
    verdict_file = contract.worktree_group / verdict_rel
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    # Deliberately contradictory Markdown text proves intake never scrapes Markdown.
    verdict_file.write_text("# Code Review\n\nVerdict: BLOCK\n", encoding="utf-8")

    def _load_base_doc() -> TaskDocument:
        return TaskDocument.model_validate(
            json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
        ).model_copy(update={"reviewState": None, "routeReview": None})

    def _write_code_state(
        verdict: Any, pcc: Any, *, route_verdict: Any = None, open_ids: list[str] | None = None
    ) -> None:
        doc = _load_base_doc()
        rr = (
            RouteReviewRecord(
                candidateTree=code_tree,
                verdict=route_verdict,
                verdictRef=verdict_rel,
                reviewedAt="2026-12-16T00:00:00Z",
                routes=[RouteReviewUnit(route="main", verdict=route_verdict, evidenceRef="e.md")],
                taskIntent=TaskIntentIdentity(digest="0" * 64),
            )
            if route_verdict is not None
            else None
        )
        findings = [ReviewFinding(findingId=fid, description="open") for fid in (open_ids or ())]
        rnd = ReviewRound(
            round=1,
            kind="code",
            findingsRemain=bool(open_ids),
            verdictRef=verdict_rel,
            verdict=verdict,
            producerChecksConfirmed=pcc,
        )
        state = ReviewState(
            round=1,
            pending=False,
            candidateIdentity=code_id,
            baselineFindings=findings,
            remainingFindingIds=list(open_ids or ()),
            recordedRounds=[rnd],
        )
        write_task_doc(task_dir, doc.model_copy(update={"reviewState": state, "routeReview": rr}))

    for ok_verdict in ("pass", "pass-with-notes"):
        _write_code_state(ok_verdict, True, route_verdict="pass")
        ev = verify_code_pass_evidence(config, task_ref, contract)
        tc.assertEqual((ev.round_number, ev.producer_list_checked), (1, True))

    for bad_verdict, bad_pcc, bad_route, open_ids in (
        (None, True, None, None),
        ("block", True, None, None),
        ("pass", False, None, None),
        ("pass", None, None, None),
        ("pass", True, "block", None),
        ("pass", True, None, ["CF-1"]),
    ):
        _write_code_state(bad_verdict, bad_pcc, route_verdict=bad_route, open_ids=open_ids)
        with tc.assertRaises(PipelineIntakeError):
            verify_code_pass_evidence(config, task_ref, contract)
    _assert_routed_code_pass_and_corrections(
        tc, root, (config, task_ref, contract, task_dir), (code_id, code_tree, verdict_rel)
    )


def _assert_routed_code_pass_and_corrections(
    tc: unittest.TestCase,
    root: Path,
    world: tuple[McpRuntimeConfig, Any, Any, Path],
    identity: tuple[str, str, str],
) -> None:
    from agents_remember.application.task_docs.task_doc_route_review import (  # noqa: PLC0415
        apply_review_operation,
    )

    config, task_ref, contract, task_dir = world
    code_id, code_tree, verdict_rel = identity
    base_doc = TaskDocument.model_validate(
        json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
    ).model_copy(update={"reviewState": None, "routeReview": None})

    def _rec_code(doc: TaskDocument, **extra: Any) -> TaskDocument:
        return record_task_review(
            doc,
            {"candidateTree": code_tree, "verdictRef": verdict_rel, **extra},
            actual_candidate=code_id,
        )

    passed = _rec_code(
        begin_task_review(base_doc), verdict="pass", producerChecksConfirmed=True, findings=[]
    )
    withdrawn = _rec_code(
        passed, verdict="pass", producerChecksConfirmed=False, remainingFindingIds=[]
    )
    write_task_doc(task_dir, withdrawn)
    for fn in (
        lambda: verify_code_pass_evidence(config, task_ref, contract),
        lambda: validate_canonical_code_pass_state(withdrawn.reviewState),
    ):
        with tc.assertRaises(PipelineIntakeError):
            fn()
    blocked = _rec_code(
        begin_task_review(base_doc),
        verdict="block",
        findings=[{"findingId": "CF-1", "description": "err"}],
    )
    corrected = _rec_code(
        blocked, verdict="pass", producerChecksConfirmed=True, remainingFindingIds=[]
    )
    assert (
        corrected.reviewState is not None
        and corrected.reviewState.recordedRounds[-1].findingsRemain
    )
    write_task_doc(task_dir, corrected)
    tc.assertEqual(verify_code_pass_evidence(config, task_ref, contract).round_number, 1)

    routed_rel = "notes/reports/code-route-r1.md"
    (task_dir / routed_rel).parent.mkdir(parents=True, exist_ok=True)
    (task_dir / routed_rel).write_text("# Routed Code Review\n\nPASS.\n", encoding="utf-8")
    route_base = TaskDocument.model_validate(
        {
            **base_doc.model_dump(mode="json", by_alias=True),
            "steps": [{"id": "S1", "title": "Leaf"}],
        }
    )
    write_task_doc(task_dir, route_base)
    op_kw: dict[str, Any] = dict(
        config=config,
        contract=contract,
        repo_id="demo-repo",
        task_root=task_dir,
        json_path=task_dir / "01_leaf.json",
    )
    rpay: dict[str, Any] = dict(
        verdict="pass",
        verdictRef=routed_rel,
        producerChecksConfirmed=True,
        routes=[{"route": "main", "verdict": "pass", "evidenceRef": routed_rel}],
    )
    with patch.dict(os.environ, {"XDG_CONFIG_HOME": (root / "code-pass-xdg").as_posix()}):
        begun = apply_review_operation("begin_review", route_base, {}, **op_kw)
        routed_ok = apply_review_operation("record_route_review", begun, rpay, **op_kw)
        routed_no = apply_review_operation(
            "record_route_review", begun, {**rpay, "producerChecksConfirmed": False}, **op_kw
        )
    assert routed_ok.routeReview is not None and routed_ok.reviewState is not None
    tc.assertNotIn("producerChecksConfirmed", routed_ok.routeReview.model_dump(mode="json"))
    tc.assertTrue(routed_ok.reviewState.recordedRounds[-1].producerChecksConfirmed)
    write_task_doc(task_dir, routed_ok)
    tc.assertEqual(verify_code_pass_evidence(config, task_ref, contract).verdict_ref, routed_rel)
    write_task_doc(task_dir, routed_no)
    with tc.assertRaises(PipelineIntakeError):
        verify_code_pass_evidence(config, task_ref, contract)


def _assert_cumulative_block_to_pass(tc: unittest.TestCase, world: tuple[Any, ...]) -> None:
    _root, config, task_dir, cur_path, cur_receipt, mem_tree, verdict_file, report_path = world
    rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
    verdict_file.write_text(verdict_file.read_text("utf-8") + "\n## Round 2\n\n**Verdict:** PASS\n")
    pass_rec = {**cur_receipt, "repairRound": 2, "status": "completed"}
    cur_path.write_text(json.dumps(pass_rec), "utf-8")
    write_mem_state(
        task_dir, make_review_state(mem_tree, rounds=2, actionable=True, final_verdict="pass")
    )
    call = RoleMessageCall(text="Memory review Round 2 PASS", agent_id="cur-1")
    pass_reply = handle_pipeline_role_message(config, call, rev_sender, cur_path, pass_rec)
    tc.assertEqual(RoleMessageResponse.model_validate(pass_reply).taken, "acknowledged-pass")
    tc.assertIn("## Memory Review PASS Acknowledged", report_path.read_text("utf-8"))

    # Real same-round memory correction (historical findingsRemain=True -> current PASS) is allowed,
    # while zero-finding BLOCK, absent verdict, and open remainingFindingIds stay refused.
    mem_root = load_contract(
        Path(cur_receipt["pipelineLaunchSpec"]["contractPath"])
    ).memory_worktree
    mem_doc = TaskDocument.model_validate(
        json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
    ).model_copy(update={"memoryReviewState": None})
    mem_base: dict[str, Any] = dict(
        reviewKind="memory",
        candidateTree=mem_tree,
        verdictRef="role-reports/reviewer/mem-r1-block.md",
    )
    mf1_dir = dict(action="edit_card", target="onboarding/src/app.py.md", reason="Fix card.")
    mem_blocked = record_task_review(
        begin_task_review(mem_doc, {"reviewKind": "memory"}),
        {
            **mem_base,
            "verdict": "block",
            "findings": [{"findingId": "MF-1", "description": "fix", "directives": [mf1_dir]}],
        },
        actual_candidate=mem_tree,
        memory_root=mem_root,
    )
    mem_corrected = record_task_review(
        mem_blocked,
        {**mem_base, "verdict": "pass", "remainingFindingIds": []},
        actual_candidate=mem_tree,
    )
    assert mem_corrected.memoryReviewState is not None
    tc.assertTrue(mem_corrected.memoryReviewState.recordedRounds[-1].findingsRemain)
    write_task_doc(task_dir, mem_corrected)
    corr_rec = {**cur_receipt, "repairRound": 1, "status": "completed"}
    corr_rec.pop("passAcknowledged", None)
    cur_path.write_text(json.dumps(corr_rec), "utf-8")
    corr_reply = handle_pipeline_role_message(config, call, rev_sender, cur_path, corr_rec)
    tc.assertEqual(RoleMessageResponse.model_validate(corr_reply).taken, "acknowledged-pass")
    mstate = mem_corrected.memoryReviewState
    no_v = mstate.model_copy(
        update={"recordedRounds": [mstate.recordedRounds[0].model_copy(update={"verdict": None})]}
    )
    for bad_mem in (
        make_review_state(mem_tree, rounds=1, actionable=False, final_verdict="block"),
        no_v,
        mstate.model_copy(update={"remainingFindingIds": ["MF-1"]}),
    ):
        write_mem_state(task_dir, bad_mem)
        cur_path.write_text(json.dumps(corr_rec), "utf-8")
        with tc.assertRaises(_Refused):
            handle_pipeline_role_message(config, call, rev_sender, cur_path, corr_rec)

    verdict_file.write_text(
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n- MF-1: fix onboarding/src/app.py.md\n"
    )


def _assert_unstructured_directives_fail_closed_before_spawn(
    tc: unittest.TestCase, world: tuple[Any, ...]
) -> None:
    config, task_dir, cur_path, cur_receipt, mem_tree, call, rev_sender = world
    for bad_directives in (None, ()):
        base_state = make_review_state(mem_tree, actionable=True)
        unstructured = base_state.model_copy(
            update={
                "baselineFindings": [
                    base_state.baselineFindings[0].model_copy(update={"directives": bad_directives})
                ]
            }
        )
        write_mem_state(task_dir, unstructured)
        cur_path.write_text(json.dumps(cur_receipt), encoding="utf-8")
        with (
            patch(
                "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution"
            ) as spawn_mock,
            tc.assertRaises(_Refused) as err,
        ):
            handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt)
        tc.assertIn(UNSTRUCTURED_REVIEW_DIRECTIVES, err.exception.detail)
        RoleMessageResponse.model_validate(err.exception.payload())
        spawn_mock.assert_not_called()
        tc.assertEqual(json.loads(cur_path.read_text(encoding="utf-8"))["status"], "completed")


def _assert_budget_and_extra_round(
    tc: unittest.TestCase, world: tuple[McpRuntimeConfig, Path, Path, dict[str, Any], str]
) -> None:
    config, task_dir, cur_path, cur_receipt, mem_tree = world
    rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
    call = RoleMessageCall(text="Memory review BLOCK MF-1", agent_id="cur-1")
    spawn_target = "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution"

    def _spawn(pid: int, ticks: int) -> Any:
        return lambda _rp, *, publish_identity, **_kw: publish_identity(
            {"pid": pid, "startTicks": ticks, "bootId": "b"}
        )

    cur_receipt_r3 = {**cur_receipt, "repairRound": 2, "repairTriggersHandled": []}
    cur_path.write_text(json.dumps(cur_receipt_r3), "utf-8")
    write_mem_state(task_dir, make_review_state(mem_tree, rounds=2))
    with patch(spawn_target, side_effect=_spawn(43, 1)):
        tc.assertTrue(
            handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt_r3)["ok"]
        )
    replaced = {
        **cur_receipt,
        "agentId": "cur-replaced",
        "repairRound": 1,
        "repairTriggersHandled": [],
    }
    cur_path.write_text(json.dumps(replaced), "utf-8")
    write_mem_state(task_dir, make_review_state(mem_tree, rounds=3))
    # cli/pipeline/repair.py does NOT enforce review-round budgets; round policy belongs to review_history.
    with patch(spawn_target, side_effect=_spawn(44, 2)):
        tc.assertTrue(
            handle_pipeline_role_message(config, call, rev_sender, cur_path, replaced)["ok"]
        )
    doc = TaskDocument.model_validate(json.loads((task_dir / "01_leaf.json").read_text("utf-8")))
    approval = dict(
        reviewKind="memory",
        approval={"by": "architect", "text": "Grant one extra memory repair round."},
        additionalRounds=1,
    )
    write_task_doc(task_dir, begin_task_review(doc, approval, limit=3))
    replaced2 = {**replaced, "agentId": "cur-replaced-2", "repairTriggersHandled": []}
    cur_path.write_text(json.dumps(replaced2), "utf-8")
    with patch(spawn_target, side_effect=_spawn(45, 3)):
        tc.assertTrue(
            handle_pipeline_role_message(config, call, rev_sender, cur_path, replaced2)["ok"]
        )


class CurationPipelineReviewRepairTests(unittest.TestCase):
    def test_post_mqc_checkpoint_roundtrip_and_live_tree_drift_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _cfg, _ref, contract, _task_dir = build_leaf_world(root)
            assert contract.memory_worktree is not None
            out_dir = root / "round-1"
            ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, out_dir)

            with self.subTest("exact restoration of stage3_rejudge inputs"):
                loaded = load_post_mqc_checkpoint(ckpt_path)
                s0, s1, s2, draft, prov, prior_ids = restore_stage_objects(loaded)
                self.assertEqual(
                    (loaded.code_tree_id, loaded.memory_tree_id), (code_tree, mem_tree)
                )
                self.assertEqual(
                    s0.file_diffs["src/app.py"], "@@ -1,2 +1,2 @@\n-    return 1\n+    return 2\n"
                )
                self.assertEqual(
                    s0.verified_test_nodeids, {"tests/test_app.py": ["tests/test_app.py::test_run"]}
                )
                self.assertIn("INV-AAA111", s2.stored_base_by_id)
                self.assertEqual(s2.invariant_outcomes["INV-AAA111"]["disposition"], "moved")
                self.assertIn("INV-AAA111", s1.post_stage1_bundle["invariantCatalog"])
                self.assertEqual(len(draft.history), 3)
                self.assertEqual(prov.baseline_dispositions["INV-AAA111"], "moved")
                self.assertEqual(prior_ids, {"call-001", "call-002"})
                self.assertEqual(
                    verify_checkpoint_live_trees(
                        loaded,
                        code_root=contract.code_worktree,
                        memory_root=contract.memory_worktree,
                        expected_memory_tree=mem_tree,
                        expected_code_tree=code_tree,
                    ),
                    (code_tree, mem_tree),
                )

            with self.subTest(
                "expectedMemoryTree, expectedCodeTree & SHA-256 tamper raise CHECKPOINT_DRIFT"
            ):
                loaded = load_post_mqc_checkpoint(ckpt_path)
                for kw in (
                    {"expected_memory_tree": "0" * 40, "expected_code_tree": code_tree},
                    {"expected_memory_tree": mem_tree, "expected_code_tree": "f" * 40},
                ):
                    with self.assertRaises(HarnessAbort) as abort:
                        verify_checkpoint_live_trees(
                            loaded,
                            code_root=contract.code_worktree,
                            memory_root=contract.memory_worktree,
                            **kw,
                        )
                    self.assertEqual(abort.exception.stop_reason, StopReason.CHECKPOINT_DRIFT)
                refs_path = out_dir / CHECKPOINT_REFS_FILENAME
                orig_refs = refs_path.read_bytes()
                refs_path.write_text('{"tampered": true}\n', encoding="utf-8")
                with self.assertRaises(HarnessAbort) as abort:
                    load_post_mqc_checkpoint(ckpt_path)
                self.assertEqual(abort.exception.stop_reason, StopReason.CHECKPOINT_DRIFT)
                refs_path.write_bytes(orig_refs)

            with self.subTest("live memory and live code drift raise CHECKPOINT_DRIFT"):
                loaded = load_post_mqc_checkpoint(ckpt_path)
                for drift_file in (
                    contract.memory_worktree / "drift.txt",
                    contract.code_worktree / "extra.py",
                ):
                    drift_file.write_text("drifted\n", encoding="utf-8")
                    with self.assertRaises(HarnessAbort) as abort:
                        verify_checkpoint_live_trees(
                            loaded,
                            code_root=contract.code_worktree,
                            memory_root=contract.memory_worktree,
                            expected_memory_tree=mem_tree,
                            expected_code_tree=code_tree,
                        )
                    self.assertEqual(abort.exception.stop_reason, StopReason.CHECKPOINT_DRIFT)
                    drift_file.unlink()

    def test_canonical_block_auth_cumulative_verdict_and_immutable_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_dir, cur_path, cur_receipt, mem_tree, verdict_file, report_path = (
                setup_block_auth_world(root)
            )
            rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
            call = RoleMessageCall(text="Memory review BLOCK MF-1", agent_id="cur-1")

            with self.subTest("rejects zero actionable findings & stale memoryTree"):
                write_mem_state(task_dir, make_review_state(mem_tree, actionable=False))
                with self.assertRaises(_Refused) as err:
                    handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt)
                self.assertIn("zero actionable", err.exception.detail)
                RoleMessageResponse.model_validate(err.exception.payload())
                write_mem_state(task_dir, make_review_state("b" * 40, actionable=True))
                with self.assertRaises(_Refused) as err:
                    handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt)
                self.assertIn("stale BLOCK", err.exception.detail)

            with self.subTest(
                "immutable verdict published only after lock; racing wake never overwrites"
            ):
                self._assert_immutable_verdict_and_replay(
                    (config, task_dir, cur_path, cur_receipt, mem_tree, call, rev_sender)
                )

            with self.subTest("canonical code PASS intake fails closed without Markdown parsing"):
                _assert_canonical_code_pass_intake(self, root)

            with self.subTest(
                "unstructured blocking memory findings fail closed before spawning repair"
            ):
                _assert_unstructured_directives_fail_closed_before_spawn(
                    self, (config, task_dir, cur_path, cur_receipt, mem_tree, call, rev_sender)
                )

            with self.subTest(
                "canonical memory Round 2 PASS acknowledges cleanly without Markdown parsing"
            ):
                _assert_cumulative_block_to_pass(
                    self,
                    (
                        root,
                        config,
                        task_dir,
                        cur_path,
                        cur_receipt,
                        mem_tree,
                        verdict_file,
                        report_path,
                    ),
                )

            with self.subTest(
                "AR budget allows Round 3, refuses at limit, admits approved extra round"
            ):
                _assert_budget_and_extra_round(
                    self, (config, task_dir, cur_path, cur_receipt, mem_tree)
                )

            with self.subTest(
                "observer provider isolation, state-root journal sanitization/torn-tail, and detached mutual exclusion"
            ):
                self._assert_observer_unit_invariants(root, cur_path)

    def _assert_immutable_verdict_and_replay(self, world: tuple[Any, ...]) -> None:
        config, task_dir, cur_path, cur_receipt, mem_tree, call, rev_sender = world
        write_mem_state(task_dir, make_review_state(mem_tree, actionable=True))
        spawned: list[Path] = []

        def _fake_spawn(
            rpath: Path,
            *,
            publish_identity: Any,
            repair_verdict_path: Path | None = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            pre = json.loads(rpath.read_text(encoding="utf-8"))
            self.assertEqual((pre["status"], pre["expectedMemoryTree"]), ("starting", mem_tree))
            assert repair_verdict_path is not None and repair_verdict_path.is_file()
            self.assertEqual(
                pre["repairVerdictSha256"],
                hashlib.sha256(repair_verdict_path.read_bytes()).hexdigest(),
            )
            identity = {"pid": 4242, "startTicks": 99, "bootId": "boot-1"}
            publish_identity(identity)
            spawned.append(repair_verdict_path)
            return identity

        with patch(
            "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
            side_effect=_fake_spawn,
        ):
            reply = handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt)
        self.assertEqual(RoleMessageResponse.model_validate(reply).taken, "started")
        first_verdict_path = spawned[0]
        first_bytes = first_verdict_path.read_bytes()
        running_rec = json.loads(cur_path.read_text(encoding="utf-8"))
        ch = running_rec["choices"]
        self.assertEqual(
            (ch["agent"]["observedValue"], ch["model"]["observedValue"]),
            ("curator-pipeline", cur_receipt["pipelineLaunchSpec"]["profileModel"]),
        )
        self.assertNotIn("observedValue", ch.get("effort", {}))
        with self.assertRaises(_Refused):
            handle_pipeline_role_message(config, call, rev_sender, cur_path, running_rec)
        self.assertEqual(first_verdict_path.read_bytes(), first_bytes)
        recompleted = {**running_rec, "status": "completed"}
        cur_path.write_text(json.dumps(recompleted), encoding="utf-8")
        with self.assertRaises(_Refused) as err:
            handle_pipeline_role_message(config, call, rev_sender, cur_path, recompleted)
        self.assertIn("replay refused", err.exception.detail)
        self.assertEqual(len(list(first_verdict_path.parent.glob("repair_verdict-*.json"))), 1)

    def _assert_observer_unit_invariants(self, root: Path, cur_path: Path) -> None:
        self.assertFalse(is_role_launch_provider_offered(CURATOR_OBSERVER_PROVIDER))
        refusal = curator_observer_role_start_refusal()
        self.assertEqual(refusal.status, "curator-observer-role-start-refused")
        self.assertNotIn("antigravity", str(refusal).lower())

        clean = sanitize_journal_event(
            {
                "kind": "call_completed",
                "callId": "call-0001",
                "promptTokens": 42,
                "prompt": "SECRET_PROMPT",
                "apiKey": "sk-secret",
                "raw_text": "SECRET_RAW",
            }
        )
        self.assertEqual(
            clean, {"kind": "call_completed", "callId": "call-0001", "promptTokens": 42}
        )

        state_home = root / "xdg-state"
        with patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}):
            jpath = pipeline_journal_path("11111111-1111-4111-8111-111111111111", "req-0001")
            writer = PipelineJournalWriter(jpath, "req-0001")
            ev1 = writer.append("observer_opening", leafId="261210-DM-L1")
            with jpath.open("ab") as fh:
                fh.write(b'{"kind":"torn"')
            ev2 = writer.append("stage_started", stage="stage0_prep")
            self.assertEqual(jpath.stat().st_mode & 0o777, 0o600)
            self.assertNotEqual(ev1, ev2)
            rows = [
                json.loads(line)
                for line in jpath.read_text(encoding="utf-8").splitlines()
                if line.strip().endswith("}")
            ]
            self.assertEqual([r["seq"] for r in rows], [1, 2])
            rb_path, bpath = (
                root / "held-uncertain-rollback.json",
                (state_home / "binding.json").as_posix(),
            )
            rb_rec: dict[str, Any] = dict(
                schema="ar-role-execution/v1",
                requestId="req-rb-1",
                role="curator",
                agentId="11111111-1111-4111-8111-111111111111",
                executionKind=GUIDED_PIPELINE_EXECUTION_KIND,
                status="starting",
                heldStoreGeneration=0,
            )
            ObserverState("create_uncertain", "att-rb-1", jpath.as_posix(), bpath).apply_to_receipt(
                rb_rec
            )
            PipelineSeatStore.create_new(rb_path, rb_rec)
            rb_cfg = McpRuntimeConfig(root / "cfg.json", root, root, root / "logs")
            with patch("agents_remember.cli.pipeline.intake.publish_receipt_role_agent"):
                _rollback_starting_to_held(SimpleNamespace(path=rb_path, config=rb_cfg), rb_rec)  # type: ignore[arg-type]
            reverted = PipelineSeatStore.read_locked(rb_path)
            assert reverted is not None
            self.assertEqual(
                (
                    reverted["status"],
                    reverted["hostAgentUncertain"],
                    reverted["hostAgentExists"],
                    ObserverState.from_receipt(reverted),
                ),
                (
                    "held",
                    True,
                    False,
                    ObserverState("create_uncertain", "att-rb-1", jpath.as_posix(), bpath),
                ),
            )

        base_rec = {
            "executionKind": "guided-curation-pipeline",
            "agentId": "11111111-1111-4111-8111-111111111111",
            "status": "completed",
        }
        self.assertTrue(
            is_live_detached_pipeline_receipt(cur_path, {**base_rec, "hostAgentExists": False})
        )
        self.assertFalse(
            is_live_detached_pipeline_receipt(cur_path, {**base_rec, "hostAgentExists": True})
        )

    def _assert_paseo_0174_anchors(self) -> None:
        contract_json = (
            Path(__file__).resolve().parents[1]
            / "src/agents_remember/package_data/paseo_host/contract.json"
        )
        raw_contract = json.loads(contract_json.read_text(encoding="utf-8"))

        with self.subTest("pin-only anchor surface detects Paseo version move off 0.17.4"):
            self.assertEqual(raw_contract["package"], "@getpaseo/cli")
            self.assertEqual(
                (
                    raw_contract["version"],
                    paseo_host_contract.PASEO_VERSION,
                    pinned_paseo_version(),
                ),
                ("0.17.4", "0.17.4", "0.17.4"),
            )
            with patch(
                "agents_remember.application.curation_pipeline.backends.preflight.PASEO_VERSION",
                "0.18.0",
            ):
                self.assertEqual(pinned_paseo_version(), "0.18.0")
                self.assertIn("0.18.0", unsupported_host_seat_reason("CloudCodex", "codex"))
            with tempfile.TemporaryDirectory() as tmp:
                prefix = Path(tmp)
                (prefix / "package-lock.json").write_text('{"version":"0.18.0"}', encoding="utf-8")
                self.assertFalse(installed_lock_matches(prefix))

        with self.subTest("exclusion-only anchor surface proves Claude-only exclusion"):
            self.assertEqual(SUPPORTED_HOST_SEAT_HARNESS, "claude")
            rule, excl_fn = (
                agent_binding.other_product_rule(),
                agent_binding.launch_server_exclusion,
            )
            claude_excl = excl_fn("claude", servers=(), denied_rules=(rule,))
            self.assertTrue(
                claude_excl is not None and agent_binding.exclusion_keeps_copy_out(claude_excl)
            )
            for unsupported in ("codex", "hermes", "gemini", "pi"):
                self.assertIsNone(excl_fn(unsupported, servers=(), denied_rules=(rule,)))
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = McpRuntimeConfig(
                    config_path=root / "cfg.json",
                    workspace_root=root,
                    coordination_root=root / "coord",
                    transcript_root=root / "logs",
                )
                codex_profile = CuratorProfileSettings(
                    kind="host_seat", harness="codex", model="gpt-5.4", max_context=200000
                )
                err = host_seat_exclusion_error("CloudCodex", codex_profile, config)
                assert err is not None and "0.17.4" in err and "claude" in err

    def test_paseo_0174_revisit_triggers_and_isolated_impact_reads(self) -> None:
        self._assert_paseo_0174_anchors()

        with (
            self.subTest(
                "isolated knowledge_read(view='impact') surfaces INV-ZKEF8F + FAM-QDEPNF on pin-only & exclusion-only"
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            root = Path(tmp)
            mem_dir, repos = build_paseo_impact_fixture(root)
            for label, changed_file in (
                ("pin-only", "mcp/src/agents_remember/package_data/paseo_host/contract.json"),
                ("exclusion-only", "mcp/src/agents_remember/application/agent_binding.py"),
            ):
                ans = knowledge_read_payload(
                    ReadToolRequest(
                        view="impact", memory_root=mem_dir.as_posix(), files=(changed_file,)
                    ),
                    workspace_root=root.as_posix(),
                    coordination_root=root.as_posix(),
                    repositories=repos,
                )
                self.assertEqual(ans["state"], "view", f"{label}: {ans}")
                payload_json = json.dumps(ans["payload"])
                self.assertIn("FAM-QDEPNF", payload_json, label)
                self.assertIn("INV-ZKEF8F", payload_json, label)

        with self.subTest("BatchModelClient._abort_failed_result maps all failure classes"):
            _assert_batch_abort_branches(self)

        with self.subTest("fail-closed canonical review state & KIC Counter multiplicity"):
            _assert_verdict_binding_and_kic_regressions(self)

        with self.subTest(
            "scoped repair rolls back live & artifacts on checkpoint failure and retries"
        ):
            _assert_scoped_repair_checkpoint_rollback_and_retry(self)

        with self.subTest("deferred SIGTERM during scoped repair preserves briefs & publication"):
            _assert_scoped_repair_deferred_sigterm_preserves_publication(self)
