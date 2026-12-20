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
    non_claude_host_seat_reason,
    pinned_paseo_version,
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
from agents_remember.application.curation_pipeline.stage3.repair_scope import (
    RepairVerdictSpec,
    SealedFindingSpec,
    derive_repair_target_scope,
)
from agents_remember.application.curation_pipeline.stage3.review_repair import (
    _check_scoped_record_errors,
    _format_scoped_record_errors,
    _kic_report_identities,
    run_scoped_review_repair,
)
from agents_remember.application.file_briefs.folder import WriteReport as BriefWriteReport
from agents_remember.application.knowledge_writer.handoff import read_handoff_shapes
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
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_pipeline_chat import (
    PipelineJournalWriter,
    pipeline_journal_path,
    sanitize_journal_event,
)
from agents_remember.cli.role_pipeline_intake import (
    handle_pipeline_role_message,
    verdict_file_declares_pass,
)
from agents_remember.cli.role_registry_recovery import is_live_detached_pipeline_receipt
from agents_remember.kernel.agentic_settings import CuratorProfileSettings
from agents_remember.kernel.primitives import paseo_host_contract
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools.knowledge import knowledge_read_payload
from agents_remember.mcp.tools.knowledge_views.read_request import ReadToolRequest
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
from agents_remember.worktrees.review_history import begin_task_review
from agents_remember.worktrees.services import reset_worktree_services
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
        # 1. Mutated verdict Markdown with UNCHANGED repair_verdict.json wrapper -> CHECKPOINT_DRIFT
        verdict_md = root / "block-v.md"
        orig_md = verdict_md.read_text(encoding="utf-8")
        verdict_md.write_text(orig_md + "\n- MF-1: sneaky INV-BBB222 injection\n", encoding="utf-8")
        res_md = run_scoped_review_repair(
            cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=ScriptedBackend([]),
        )
        tc.assertEqual(res_md.stop_reason, "checkpoint_drift")
        verdict_md.write_text(orig_md, encoding="utf-8")
        # 2. Stale verdictRef in canonical memoryReviewState -> CHECKPOINT_DRIFT
        leaf_path = config.coordination_root / "tasks" / "demo-repo" / _ref.path
        orig_doc = json.loads(leaf_path.read_text(encoding="utf-8"))
        stale_doc = json.loads(json.dumps(orig_doc))
        stale_doc["memoryReviewState"]["recordedRounds"][-1]["verdictRef"] = "other-verdict.md"
        leaf_path.write_text(json.dumps(stale_doc), encoding="utf-8")
        res_ref = run_scoped_review_repair(
            cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=ScriptedBackend([]),
        )
        tc.assertEqual(res_ref.stop_reason, "checkpoint_drift")
        # 3. Missing memoryReviewState -> fail CLOSED with CHECKPOINT_DRIFT
        no_mem = {**orig_doc, "memoryReviewState": None}
        leaf_path.write_text(json.dumps(no_mem), encoding="utf-8")
        res_missing = run_scoped_review_repair(
            cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=ScriptedBackend([]),
        )
        tc.assertEqual(res_missing.stop_reason, "checkpoint_drift")
        # 4. Multi-segment finding table + cumulative latest-round delimiting regression
        verdict_table_md = root / "memory-review-r1-verdict.md"
        verdict_table_text = (
            "# Memory Review — Round 1\n- L4-M1-F01: old prior-round note mentioning INV-PRIOR9\n\n"
            "## Round 2\n**Verdict:** BLOCK\n"
            "| ID | Locations | Required Repair |\n| --- | --- | --- |\n"
            "| **`L4-M1-F01`** | `DPD-B540GW`, `DPD-1DXK6Q` | Defer both. |\n"
            "| **`L4-M1-F02`** | `INV-H744ZT`, `INV-4C4TPB` | Fix property name. |\n"
            "| **`L4-M1-F03`** | `INV-RTQCXN`, `INV-4E130M` | Clarify exclusions. |\n"
        )
        verdict_table_md.write_text(verdict_table_text, encoding="utf-8")
        table_scope = derive_repair_target_scope(
            contract.memory_worktree,
            RepairVerdictSpec(
                review_round=2,
                repair_round=3,
                expected_memory_tree=mem_tree,
                expected_code_tree=code_tree,
                checkpoint_path=ckpt_path,
                verdict_ref=verdict_table_md.name,
                verdict_file_path=verdict_table_md,
                remaining_finding_ids=("L4-M1-F01",),
                all_sealed_finding_ids=("L4-M1-F01", "L4-M1-F02", "L4-M1-F03"),
                sealed_findings=(SealedFindingSpec("L4-M1-F01", "Defer DPD-B540GW"),),
                verdict_file_sha256=hashlib.sha256(verdict_table_text.encode("utf-8")).hexdigest(),
                verdict_file_text=verdict_table_text,
            ),
        )
        tc.assertIn("DPD-B540GW", table_scope.allowed_record_ids)
        tc.assertIn("DPD-1DXK6Q", table_scope.allowed_record_ids)
        for forbidden in ("INV-H744ZT", "INV-4C4TPB", "INV-RTQCXN", "INV-4E130M", "INV-PRIOR9"):
            tc.assertNotIn(forbidden, table_scope.allowed_record_ids)
        # 5. KIC Counter multiplicity & field differentiation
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
        pre_c = _kic_report_identities({"violations": [v_a]})
        tc.assertEqual(
            sum((_kic_report_identities({"violations": [v_a, v_a]}) - pre_c).values()), 1
        )
        tc.assertEqual(
            sum((_kic_report_identities({"violations": [v_a, v_b]}) - pre_c).values()), 1
        )


def _assert_owning_row_and_summary_regressions(tc: unittest.TestCase) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _config, _ref, contract, _task_dir = build_leaf_world(root)
        assert contract.memory_worktree is not None
        ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "r1")
        verdict_md = root / "memory-review-r1-verdict.md"

        def _scope_for(md_text: str) -> Any:
            verdict_md.write_text(md_text, encoding="utf-8")
            return derive_repair_target_scope(
                contract.memory_worktree,
                RepairVerdictSpec(
                    review_round=2,
                    repair_round=3,
                    expected_memory_tree=mem_tree,
                    expected_code_tree=code_tree,
                    checkpoint_path=ckpt_path,
                    verdict_ref=verdict_md.name,
                    verdict_file_path=verdict_md,
                    remaining_finding_ids=("L4-M1-F01",),
                    all_sealed_finding_ids=("L4-M1-F01", "L4-M1-F02", "L4-M1-F03"),
                    sealed_findings=(SealedFindingSpec("L4-M1-F01", "Defer DPD-B540GW"),),
                    verdict_file_sha256=hashlib.sha256(md_text.encode("utf-8")).hexdigest(),
                    verdict_file_text=md_text,
                ),
            )

        with tc.subTest("closed sibling row cross-referencing remaining finding stays excluded"):
            xref_text = (
                "## Round 2\n**Verdict:** BLOCK\n"
                "| ID | Locations | Required Repair |\n| --- | --- | --- |\n"
                "| **`L4-M1-F01`** | `DPD-B540GW`, `DPD-1DXK6Q` | Defer both. |\n"
                "| **`L4-M1-F02`** | `INV-H744ZT`, `INV-4C4TPB` | Resolved alongside L4-M1-F01. |\n"
            )
            scope = _scope_for(xref_text)
            tc.assertIn("DPD-B540GW", scope.allowed_record_ids)
            tc.assertIn("DPD-1DXK6Q", scope.allowed_record_ids)
            for forbidden in ("INV-H744ZT", "INV-4C4TPB"):
                tc.assertNotIn(forbidden, scope.allowed_record_ids)
                tc.assertNotIn(forbidden, scope.allowed_rejudgment_subjects)

        with tc.subTest("summary scope prose cannot grant INV-ZKEF8F/FAM-QDEPNF rejudgment"):
            summary_text = (
                "## Round 2\n**Verdict:** BLOCK\n"
                "- **Scope:** Repair all **7 sealed Memory Review Round 1 findings** "
                "(L4-M1-F01 .. L4-M1-F07) on `memoryRoot` without touching `codeRoot`, "
                "`INV-ZKEF8F`, or `FAM-QDEPNF`.\n"
                "- L4-M1-F01 .. L4-M1-F07 range header mentioning `INV-ZKEF8F`.\n\n"
                "| ID | Locations | Required Repair |\n| --- | --- | --- |\n"
                "| **`L4-M1-F01`** | `DPD-B540GW`, `DPD-1DXK6Q` | Defer both. |\n"
            )
            scope = _scope_for(summary_text)
            tc.assertIn("DPD-B540GW", scope.allowed_record_ids)
            tc.assertIn("DPD-1DXK6Q", scope.allowed_record_ids)
            for forbidden in ("INV-ZKEF8F", "FAM-QDEPNF"):
                tc.assertNotIn(forbidden, scope.allowed_record_ids)
                tc.assertNotIn(forbidden, scope.allowed_rejudgment_subjects)


_RR_MOD = "agents_remember.application.curation_pipeline.stage3.review_repair"
_WT_MOD = "agents_remember.application.curation_pipeline.worktree_tx"
_CITE_OK = {"ok": True, "refused": [], "unresolvedTargets": [], "unreadableSidecars": []}
_MQC_OK = {
    "ok": True,
    "blockingCount": 0,
    "qualityChecklistStatus": "ready-for-closeout",
    "knowledgeGateSummary": {"state": "pass", "openItemCount": 0, "violationCount": 0},
}
_KIC_OK = {"ok": True, "state": "reported", "refusalCount": 0, "reportCount": 0, "violations": []}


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
            hist.write_text(hp.read_text(encoding="utf-8"), encoding="utf-8")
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


def _sample_semantic_entry(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "ENT-1",
        "statement": "One invariant.",
        "kind": "clause",
        "disposition": "satisfied",
        "evidence": "proof",
        "found_at": [],
        **overrides,
    }


def _assert_semantic_refusal_formatting(tc: unittest.TestCase) -> None:
    no_rationale = _sample_semantic_entry(
        target=[{"path": "src/app.py", "locator": {"kind": "file"}}]
    )
    _, probs = read_handoff_shapes({"entries": [no_rationale]})
    tc.assertEqual(
        (len(probs), probs[0].code, probs[0].where_field),
        (1, "realization_rationale_absent", "target"),
    )
    patch_obj = {"upsert_entries": [no_rationale]}
    formatted = _format_scoped_record_errors(_check_scoped_record_errors(patch_obj), patch_obj)
    for tok in (
        "upsert_entries[1] (ENT-1)",
        "[realization_rationale_absent]",
        "Author why each place carries the obligation",
    ):
        tc.assertIn(tok, formatted)
    for bad in ("'target' must be a JSON array", "Received an array"):
        tc.assertNotIn(bad, formatted)
    role_tgt = [
        dict(path="src/app.py", locator={"kind": "file"}, rationale="r", role="RAW_ROLE_MARKER")
    ]
    role_patch = {"upsert_entries": [_sample_semantic_entry(target=role_tgt)]}
    role_msg = _format_scoped_record_errors(_check_scoped_record_errors(role_patch), role_patch)
    for bad in ("RAW_ROLE_MARKER", "'target' must be a JSON array"):
        tc.assertNotIn(bad, role_msg)
    for tok in (
        "upsert_entries[1] (ENT-1)",
        "[realization_role_unknown]",
        "primary-authority",
        "realization_role",
    ):
        tc.assertIn(tok, role_msg)
    _assert_semantic_refusal_variants(tc, role_patch)


def _assert_semantic_refusal_variants(tc: unittest.TestCase, role_patch: dict[str, Any]) -> None:
    base_tgt = {"path": "src/app.py", "locator": {"kind": "file"}}
    cases = (
        ("realization_value_not_text", [{**base_tgt, "rationale": 123}]),
        (
            "realization_governing_route_absent_literal",
            [{**base_tgt, "rationale": "r", "governing_route": "absent"}],
        ),
        ("realization_rationale_too_long", [{**base_tgt, "rationale": "x" * 20005}]),
    )
    for code, target_val in cases:
        p = {"upsert_entries": [_sample_semantic_entry(target=target_val)]}
        msg = _format_scoped_record_errors(_check_scoped_record_errors(p), p)
        tc.assertIn(f"[{code}]", msg)
        tc.assertNotIn("'target' must be a JSON array", msg)
    uncat = [
        dict(
            code="uncataloged_semantic_err",
            where="entries[1] (ENT-1)",
            message="[uncataloged_semantic_err] 'role' is 'RAW_ROLE_MARKER'; got 'RAW_EXTRA'",
        )
    ]
    uncat_msg = _format_scoped_record_errors(uncat, role_patch)
    for expected in ("[uncataloged_semantic_err]", "upsert_entries[1] (ENT-1)"):
        tc.assertIn(expected, uncat_msg)
    for forbidden in ("RAW_ROLE_MARKER", "RAW_EXTRA"):
        tc.assertNotIn(forbidden, uncat_msg)
    non_list_p = {"upsert_entries": [_sample_semantic_entry(target={"path": "src/app.py"})]}
    non_list_msg = _format_scoped_record_errors(_check_scoped_record_errors(non_list_p), non_list_p)
    tc.assertIn("'target' must be a JSON array", non_list_msg)
    tc.assertIn("Received an object.", non_list_msg)


def _assert_semantic_commit_refusal_terminal(
    tc: unittest.TestCase, root: Path, cfg: PipelineConfig, vj: Path, vs: str
) -> None:
    tgt = [{"path": "src/app.py", "locator": {"kind": "file"}, "rationale": "Owns."}]
    valid_patch = {
        "upsert_entries": [_sample_semantic_entry(invariant_id="INV-AAA111", target=tgt)],
        "upsert_records": [],
        "upsert_history": [],
    }
    prob = dict(
        code="realization_role_unknown",
        where_section="entries",
        where_index=1,
        where_field="target",
        target_id="ENT-1",
        where="entries[1] (ENT-1)",
        message="[realization_role_unknown] 'role' is 'RAW_ROLE_MARKER'",
    )
    raw_refusal = {"ok": False, "state": "refused", "validationProblems": [prob]}
    with _patch_repair_bridge(root / "coh-term.json", lambda *_a, **_kw: raw_refusal):
        res_term = run_scoped_review_repair(
            cfg,
            repair_verdict_path=vj,
            expected_verdict_sha256=vs,
            backend=ScriptedBackend([{"items": []}, valid_patch]),
        )
    tc.assertEqual(
        (res_term.stop_reason, res_term.phases["stop"]["reason"]),
        ("gate_failed", "repair_exhausted"),
    )
    tc.assertNotIn("RAW_ROLE_MARKER", res_term.detail)
    for tok in ("[realization_role_unknown]", "upsert_entries[1] (ENT-1)", "primary-authority"):
        tc.assertIn(tok, res_term.detail)


def _assert_semantic_refusal_reask_and_terminal(tc: unittest.TestCase) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, contract, task_dir = build_leaf_world(root)
        ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "r1-sem")
        vj, vs = write_repair_verdict_fixture(root, ckpt_path, code_tree, mem_tree, task_dir)
        cfg = make_leaf_cfg(contract, config.config_path, config.coordination_root, root / "r2-sem")
        loc = {"kind": "file"}
        bad_t = dict(path="src/app.py", locator=loc, rationale="r", role="RAW_ROLE_MARKER")
        bad_patch = {
            "upsert_entries": [_sample_semantic_entry(invariant_id="INV-AAA111", target=[bad_t])],
            "upsert_records": [],
            "upsert_history": [],
        }
        be = ScriptedBackend([{"items": []}, bad_patch, bad_patch])
        res = run_scoped_review_repair(
            cfg, repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be
        )
        tc.assertEqual(
            (res.stop_reason, res.phases["stop"]["reason"]),
            ("gate_failed", "repair_exhausted"),
            res.detail,
        )
        toks = (
            "upsert_entries[1] (ENT-1)",
            "[realization_role_unknown]",
            "primary-authority",
            "realization_role",
        )
        for surface in (be.calls[-1].user_prompt, res.detail):
            tc.assertNotIn("RAW_ROLE_MARKER", surface)
            for tok in toks:
                tc.assertIn(tok, surface)
        no_rat = _sample_semantic_entry(
            invariant_id="INV-AAA111", target=[{"path": "src/app.py", "locator": loc}]
        )
        no_rat_patch = {"upsert_entries": [no_rat], "upsert_records": [], "upsert_history": []}
        be_rat = ScriptedBackend([{"items": []}, no_rat_patch, no_rat_patch])
        res_rat = run_scoped_review_repair(
            cfg, repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be_rat
        )
        for surface in (be_rat.calls[-1].user_prompt, res_rat.detail):
            tc.assertIn("[realization_rationale_absent]", surface)
            tc.assertIn("Author why each place carries the obligation", surface)
        _assert_semantic_commit_refusal_terminal(tc, root, cfg, vj, vs)
        _assert_proof_test_ref_refusal_no_echo(tc, cfg, vj, vs)


def _assert_proof_test_ref_refusal_no_echo(
    tc: unittest.TestCase, cfg: PipelineConfig, vj: Path, vs: str
) -> None:
    bad_proof = _sample_semantic_entry(
        invariant_id="INV-AAA111",
        target=[{"path": "src/app.py", "locator": {"kind": "file"}, "rationale": "r"}],
        proofs=[{"test": {"path": "tests/RAW_TEST_NAME.py"}, "facet": "coverage"}],
    )
    bad_patch = {"upsert_entries": [bad_proof], "upsert_records": [], "upsert_history": []}
    fmt = _format_scoped_record_errors(_check_scoped_record_errors(bad_patch), bad_patch)
    fb_msg = _format_scoped_record_errors(
        [{"where": "entries[1] (ENT-1).proofs[1]", "message": "bad test tests/RAW_TEST_NAME.py"}],
        bad_patch,
    )
    tc.assertIn("<redacted>", fb_msg)
    be = ScriptedBackend([{"items": []}, bad_patch, bad_patch])
    res = run_scoped_review_repair(
        cfg, repair_verdict_path=vj, expected_verdict_sha256=vs, backend=be
    )
    tc.assertEqual(
        (res.stop_reason, res.phases["stop"]["reason"]), ("gate_failed", "repair_exhausted")
    )
    for surface in (fmt, fb_msg, be.calls[-1].user_prompt, res.detail):
        tc.assertNotIn("RAW_TEST_NAME", surface)
        tc.assertNotIn("tests/RAW_TEST_NAME.py", surface)
        tc.assertIn("upsert_entries[1] (ENT-1).proofs[1]", surface)
    toks = ("Invalid test reference; write '<path>::<name>'", "{path, symbol}", "line_range")
    for surface in (fmt, be.calls[-1].user_prompt, res.detail):
        for tok in toks:
            tc.assertIn(tok, surface)


_R2_APP_CARD = dict(
    id="onboarding/src/app.py.md",
    action="edit",
    full_markdown="# app.py\n\n## Role\n\nRuns app returning 2 and extra (r2).\n",
)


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
        sealedFindings=[{"findingId": "MF-1", "description": "Fix onboarding/src/app.py.md"}],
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
            patch(f"{_RR_MOD}.write_post_mqc_checkpoint", side_effect=_fail_ckpt),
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


def _assert_cumulative_block_to_pass(tc: unittest.TestCase, world: tuple[Any, ...]) -> None:
    root, config, task_dir, cur_path, cur_receipt, mem_tree, verdict_file, report_path = world
    rev_sender, clash_file = StartingAgent("rev-1", "reviewer", "261210-DM-L1"), root / "clash.md"
    clash_file.write_text("# Memory Review — Round 1\n\n**Verdict:** BLOCK\n**Verdict:** PASS\n")
    tc.assertFalse(verdict_file_declares_pass(clash_file))
    verdict_file.write_text(verdict_file.read_text("utf-8") + "\n## Round 2\n\n**Verdict:** PASS\n")
    tc.assertTrue(verdict_file_declares_pass(verdict_file))
    pass_rec = {**cur_receipt, "repairRound": 2, "status": "completed"}
    cur_path.write_text(json.dumps(pass_rec), "utf-8")
    write_mem_state(
        task_dir, make_review_state(mem_tree, rounds=2, actionable=True, final_verdict="pass")
    )
    call = RoleMessageCall(text="Memory review Round 2 PASS", agent_id="cur-1")
    pass_reply = handle_pipeline_role_message(config, call, rev_sender, cur_path, pass_rec)
    tc.assertEqual(RoleMessageResponse.model_validate(pass_reply).taken, "acknowledged-pass")
    tc.assertIn("## Memory Review PASS Acknowledged", report_path.read_text("utf-8"))
    verdict_file.write_text(
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n- MF-1: fix onboarding/src/app.py.md\n"
    )


def _assert_budget_and_extra_round(
    tc: unittest.TestCase, world: tuple[McpRuntimeConfig, Path, Path, dict[str, Any], str]
) -> None:
    config, task_dir, cur_path, cur_receipt, mem_tree = world
    rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
    call = RoleMessageCall(text="Memory review BLOCK MF-1", agent_id="cur-1")
    spawn_target = "agents_remember.cli.role_pipeline_repair.spawn_pipeline_execution"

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
    with tc.assertRaises(_Refused) as err:
        handle_pipeline_role_message(config, call, rev_sender, cur_path, replaced)
    tc.assertIn("review-budget-exhausted", err.exception.detail)
    doc = TaskDocument.model_validate(
        json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
    )
    approval = {
        "reviewKind": "memory",
        "approval": {"by": "architect", "text": "Grant one extra memory repair round."},
        "additionalRounds": 1,
    }
    write_task_doc(task_dir, begin_task_review(doc, approval, limit=3))
    with patch(spawn_target, side_effect=_spawn(44, 2)):
        tc.assertTrue(
            handle_pipeline_role_message(config, call, rev_sender, cur_path, replaced)["ok"]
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

            with self.subTest(
                "cumulative single-file BLOCK -> appended Round 2 PASS succeeds; same-round clash fails"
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
            "agents_remember.cli.role_pipeline_repair.spawn_pipeline_execution",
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
                self.assertIn("0.18.0", non_claude_host_seat_reason("CloudCodex", "codex"))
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

        with self.subTest(
            "immutable verdict MD binding, fail-closed canonical check, multi-segment finding table & KIC Counter"
        ):
            _assert_verdict_binding_and_kic_regressions(self)

        _assert_owning_row_and_summary_regressions(self)

        with self.subTest("semantic realization refusal formatting redacts rejected values"):
            _assert_semantic_refusal_formatting(self)

        with self.subTest("semantic realization refusal safe on reask and terminal paths"):
            _assert_semantic_refusal_reask_and_terminal(self)

        with self.subTest(
            "scoped repair rolls back live & artifacts on checkpoint failure and retries"
        ):
            _assert_scoped_repair_checkpoint_rollback_and_retry(self)

        with self.subTest("deferred SIGTERM during scoped repair preserves briefs & publication"):
            _assert_scoped_repair_deferred_sigterm_preserves_publication(self)
