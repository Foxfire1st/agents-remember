"""Deterministic subtest-packed tests for post-MQC checkpoint, BLOCK auth, cumulative verdicts & Paseo revisit."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.application import agent_binding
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
    CHECKPOINT_REFS_FILENAME,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    verify_checkpoint_live_trees,
)
from agents_remember.application.curation_pipeline.stage3_repair_scope import (
    RepairVerdictSpec,
    SealedFindingSpec,
    derive_repair_target_scope,
)
from agents_remember.application.curation_pipeline.stage3_review_repair import (
    _kic_report_identities,
    run_scoped_review_repair,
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
from agents_remember.worktrees.review_history import begin_task_review
from curation_pipeline_repair_fixtures import (
    ScriptedBackend,
    build_leaf_world,
    build_paseo_impact_fixture,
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


def _assert_batch_abort_branches(tc: unittest.TestCase) -> None:
    client = BatchModelClient(backend=ScriptedBackend([]), system_prompt="sys")
    cases = [
        (
            SimpleNamespace(
                error="permission_refused", tool_calls_detected=False, json_error_detail=""
            ),
            StopReason.PERMISSION_REFUSED,
        ),
        (
            SimpleNamespace(error="", tool_calls_detected=True, json_error_detail=""),
            StopReason.PERMISSION_REFUSED,
        ),
        (
            SimpleNamespace(
                error="slice_overflow:too_big", tool_calls_detected=False, json_error_detail=""
            ),
            StopReason.SLICE_OVERFLOW,
        ),
        (
            SimpleNamespace(
                error="json_invalid", tool_calls_detected=False, json_error_detail="bad"
            ),
            StopReason.LLM_SCHEMA_INVALID,
        ),
        (
            SimpleNamespace(error="timeout", tool_calls_detected=False, json_error_detail=""),
            StopReason.BACKEND_ERROR,
        ),
    ]
    for result, expected_reason in cases:
        with tc.assertRaises(HarnessAbort) as ctx:
            client._abort_failed_result("p", "s", result)
        tc.assertEqual(ctx.exception.stop_reason, expected_reason)


def _assert_cumulative_block_to_pass(tc: unittest.TestCase, world: tuple[Any, ...]) -> None:
    root, config, task_dir, cur_path, cur_receipt, mem_tree, verdict_file, report_path = world
    rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
    clash_file = root / "same-round-clash.md"
    clash_file.write_text(
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n**Verdict:** PASS\n",
        encoding="utf-8",
    )
    tc.assertFalse(verdict_file_declares_pass(clash_file))
    verdict_file.write_text(
        verdict_file.read_text(encoding="utf-8") + "\n## Round 2\n\n**Verdict:** PASS\n",
        encoding="utf-8",
    )
    tc.assertTrue(verdict_file_declares_pass(verdict_file))
    pass_rec = {**cur_receipt, "repairRound": 2, "status": "completed"}
    cur_path.write_text(json.dumps(pass_rec), encoding="utf-8")
    write_mem_state(
        task_dir, make_review_state(mem_tree, rounds=2, actionable=True, final_verdict="pass")
    )
    pass_reply = handle_pipeline_role_message(
        config,
        RoleMessageCall(text="Memory review Round 2 PASS", agent_id="cur-1"),
        rev_sender,
        cur_path,
        pass_rec,
    )
    tc.assertEqual(RoleMessageResponse.model_validate(pass_reply).taken, "acknowledged-pass")
    tc.assertIn("## Memory Review PASS Acknowledged", report_path.read_text(encoding="utf-8"))
    verdict_file.write_text(
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n- MF-1: fix onboarding/src/app.py.md\n",
        encoding="utf-8",
    )


def _assert_budget_and_extra_round(
    tc: unittest.TestCase,
    world: tuple[McpRuntimeConfig, Path, Path, dict[str, Any], str],
) -> None:
    config, task_dir, cur_path, cur_receipt, mem_tree = world
    rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
    call = RoleMessageCall(text="Memory review BLOCK MF-1", agent_id="cur-1")
    cur_receipt_r3 = {**cur_receipt, "repairRound": 2, "repairTriggersHandled": []}
    cur_path.write_text(json.dumps(cur_receipt_r3), encoding="utf-8")
    write_mem_state(task_dir, make_review_state(mem_tree, rounds=2))
    with patch(
        "agents_remember.cli.role_pipeline_repair.spawn_pipeline_execution",
        side_effect=lambda rp, *, publish_identity, **_kw: publish_identity(
            {"pid": 43, "startTicks": 1, "bootId": "b"}
        ),
    ):
        r3_reply = handle_pipeline_role_message(config, call, rev_sender, cur_path, cur_receipt_r3)
    tc.assertTrue(r3_reply["ok"])

    replaced_receipt = {
        **cur_receipt,
        "agentId": "cur-replaced",
        "repairRound": 1,
        "repairTriggersHandled": [],
    }
    cur_path.write_text(json.dumps(replaced_receipt), encoding="utf-8")
    write_mem_state(task_dir, make_review_state(mem_tree, rounds=3))
    with tc.assertRaises(_Refused) as err:
        handle_pipeline_role_message(config, call, rev_sender, cur_path, replaced_receipt)
    tc.assertIn("review-budget-exhausted", err.exception.detail)

    doc = TaskDocument.model_validate(
        json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
    )
    approved_doc = begin_task_review(
        doc,
        {
            "reviewKind": "memory",
            "approval": {"by": "architect", "text": "Grant one extra memory repair round."},
            "additionalRounds": 1,
        },
        limit=3,
    )
    write_task_doc(task_dir, approved_doc)
    with patch(
        "agents_remember.cli.role_pipeline_repair.spawn_pipeline_execution",
        side_effect=lambda rp, *, publish_identity, **_kw: publish_identity(
            {"pid": 44, "startTicks": 2, "bootId": "b"}
        ),
    ):
        extra_reply = handle_pipeline_role_message(
            config, call, rev_sender, cur_path, replaced_receipt
        )
    tc.assertTrue(extra_reply["ok"])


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

    def test_paseo_0174_revisit_triggers_and_isolated_impact_reads(self) -> None:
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
