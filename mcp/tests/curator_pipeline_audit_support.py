"""Regression subtests for guided curation pipeline intake, durability, and routing."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from agents_remember.application.agent_binding import read_agent_binding
from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
)
from agents_remember.application.curation_pipeline.lease import (
    _SIGTERM_STATE,
    TerminationRequested,
    curation_lease_path,
    defer_sigterm_during_commit,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import (
    CurationRunResult,
    _reconcile_finalize_status,
    run_curation_pipeline,
)
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.curate_execution import (
    _commit_and_deliver,
    _commit_terminal_receipt,
    _CommitTarget,
    _redirect_stdio,
    _verify_execution_authority,
    _verify_profile_identity,
    execute_pipeline_receipt,
)
from agents_remember.cli.paseo_host import PaseoHost
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_liveness import _reconcile_prior_execution
from agents_remember.cli.role_launch_receipts import RECEIPT_SCHEMA, _receipt_path
from agents_remember.cli.role_message_delivery import _candidate_state, _Refused
from agents_remember.cli.role_pipeline_dispatch import (
    _apply_curator_defaults_override,
    _ensure_pipeline_stopped_for_replacement,
    _launch_direct_pipeline_seat,
    _paseo_down_options_fallback,
    request_targets_pipeline,
)
from agents_remember.cli.role_pipeline_intake import (
    INTAKE_REVIEWER_CHECKED,
    INTAKE_STANDALONE_DASHBOARD,
    CandidateArtifacts,
    PipelineIntakeError,
    _curator_sender_environment,
    _interpret_delivery_answer,
    _live_memory_tree_for_receipt,
    _verdict_or_enclosure_confirms_producer_list,
    _verify_memory_pass_round,
    _verify_memory_tree_match,
    _verify_reviewer_trigger_messages,
    verdict_file_declares_pass,
)
from agents_remember.cli.role_pipeline_seat import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    build_curator_pipeline_agent_option,
    pipeline_process_liveness,
    read_process_identity,
    reconcile_running_pipeline_receipt,
    spawn_pipeline_execution,
)
from agents_remember.cli.role_retire import _retire_pipeline_seat
from agents_remember.kernel.agentic_settings import (
    CURATOR_PIPELINE_HARNESS,
    agentic_settings_path,
    load_agentic_settings,
)
from agents_remember.models.curation_pipeline import HostSeatProfileConfig, LLMCallRequest
from agents_remember.models.host.port import (
    AgentReading,
    HostRuntime,
    MessageDelivery,
    SeatArchiveReply,
    bind_host_port,
)
from agents_remember.models.role_launch import LaunchOutcome
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection
from curator_pipeline_routing_support import _setup_temp_env
from fastapi import HTTPException


def _check_group1_verdicts_and_intake(case: unittest.TestCase) -> None:
    with (
        case.subTest("group1_verdict_parser_and_producer_check"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        block_md = root / "block.md"
        block_md.write_text(
            "# Code Review Verdict\n\n"
            "| field | value |\n"
            "| --- | --- |\n"
            "| recommendation | **BLOCK** |\n\n"
            "## Findings\n\n"
            "Deliverable A — **PASS**. All unit tests pass, remaining IDs: none.\n",
            encoding="utf-8",
        )
        case.assertFalse(verdict_file_declares_pass(block_md))

        bare_block = root / "bare_block.md"
        bare_block.write_text("BLOCK\n\nTests pass everywhere.\n", encoding="utf-8")
        case.assertFalse(verdict_file_declares_pass(bare_block))

        r2_pass = root / "r2_pass.md"
        r2_pass.write_text(
            "# Code Review Verdict — Round 2\n\n"
            "| Field | Value |\n"
            "| --- | --- |\n"
            "| preceding result | Round 1 BLOCK |\n"
            "| **Recommendation** | **PASS** |\n\n"
            "All prior BLOCK findings are resolved. handoff-check verified.\n",
            encoding="utf-8",
        )
        case.assertTrue(verdict_file_declares_pass(r2_pass))

        # Generic Reviewer message without verdict ref or handoff-check must be refused.
        with case.assertRaises(PipelineIntakeError):
            _verify_reviewer_trigger_messages(
                [{"senderAgentId": "rev-1", "senderRole": "reviewer", "text": "Please start"}],
                reviewer_id="rev-1",
                verdict_ref="role-reports/reviewer/r2_pass.md",
            )


def _check_group2_binding_delivery_and_routing(case: unittest.TestCase) -> None:
    with (
        case.subTest("group2_curator_binding_terminal_first_and_routing"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        req_id = str(uuid.uuid4())
        agent_id = str(uuid.uuid4())
        report_p = (
            task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{req_id}.md"
        )
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "requestId": req_id,
            "role": "curator",
            "agentId": agent_id,
            "status": "completed",
            "heldStoreGeneration": 0,
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "pipelineProfile": "LocalQwen",
            "intakeMode": INTAKE_STANDALONE_DASHBOARD,
            "repairRound": 1,
            "selection": sel,
            "report": {"path": report_p.as_posix(), "canonicalPath": report_p.as_posix()},
            "pipelineLaunchSpec": {
                "profileName": "LocalQwen",
                "profileKind": "openai_compatible",
                "configPath": config.config_path.as_posix(),
                "contractPath": contract.contract_path.as_posix(),
                "worktreeGroup": contract.worktree_group.as_posix(),
                "coordinationRoot": config.coordination_root.as_posix(),
                "repoId": "demo-repo",
                "leafId": "261210-DM-L1",
                "reportPath": report_p.as_posix(),
            },
        }
        # Canonical AgentBinding strips parent AR_ROLE and explainer env.
        with patch.dict(
            os.environ,
            {
                "AR_ROLE": "manager",
                "AR_PASEO_AGENT_ID": "parent-mgr",
                EXPLAINER_BINDING_ENV: "explainer-leak",
            },
        ):
            sender_env = _curator_sender_environment(receipt)
            case.assertNotIn(EXPLAINER_BINDING_ENV, sender_env)
            parsed = read_agent_binding(sender_env)
            assert parsed is not None
            case.assertEqual(parsed.role, "curator")
            case.assertEqual(parsed.agent_id, agent_id)
            case.assertEqual(parsed.request_id, req_id)
            case.assertEqual(
                parsed.task_ref.path if parsed.task_ref else None, "261210_demo/01_leaf.json"
            )

        # Queued Reviewer delivery must set handoffDelivered=False and preserve heldMessageId.
        queued = _interpret_delivery_answer(
            config,
            receipt,
            "rev-1",
            {"status": "held", "heldMessageId": "hm-99"},
            CandidateArtifacts("c" * 40, "m" * 40, report_p.as_posix()),
        )
        case.assertFalse(queued["handoffDelivered"])
        case.assertEqual(queued["deliveryState"], "queued")
        case.assertEqual(queued["heldMessageId"], "hm-99")
        case.assertEqual(queued["pendingDelivery"]["heldMessageId"], "hm-99")

        # Role-plus-leaf return routing classifies completed pipeline receipt without host calls.
        class _FailHost:
            def read_seat(self, *_a: Any) -> Any:
                raise AssertionError("Must not call host_port().read_seat on pipeline receipt")

        with patch("agents_remember.cli.role_message_delivery.host_port", return_value=_FailHost()):
            case.assertEqual(_candidate_state(config, receipt), ("live", agent_id))

        # Terminal-first commit order: receipt on disk is already completed BEFORE delivery runs.
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        run_rec = {**receipt, "status": "running"}
        rec_p.write_text(json.dumps(run_rec), encoding="utf-8")
        observed_before_delivery: list[str] = []

        def _spy_deliver(_cfg: Any, committed_rec: Any, **_kw: Any) -> dict[str, Any]:
            on_disk = json.loads(rec_p.read_text(encoding="utf-8"))
            observed_before_delivery.append(str(on_disk.get("status")))
            case.assertEqual(committed_rec["status"], "completed")
            return {
                "handoffDelivered": False,
                "deliveryState": "queued",
                "heldMessageId": "hm-42",
                "pendingDelivery": {"state": "queued", "heldMessageId": "hm-42"},
            }

        fake_ok = CurationRunResult(
            ok=True,
            state="completed",
            stop_reason="completed",
            run_id=req_id,
            leaf_id="261210-DM-L1",
            out_dir=root.as_posix(),
            computation_ok=True,
            evidence_flushed=True,
            inner_seats_archived=True,
        )
        with (
            patch.dict(os.environ, env),
            patch("agents_remember.cli.curate_execution.load_config", return_value=config),
            patch(
                "agents_remember.cli.curate_execution.run_curation_pipeline", return_value=fake_ok
            ),
            patch(
                "agents_remember.cli.curate_execution.deliver_candidate_to_reviewer",
                side_effect=_spy_deliver,
            ),
        ):
            case.assertEqual(execute_pipeline_receipt(rec_p), 0)
        case.assertEqual(observed_before_delivery, ["completed"])
        after = json.loads(rec_p.read_text(encoding="utf-8"))
        case.assertEqual(after["pipelineOutcome"]["heldMessageId"], "hm-42")
        case.assertFalse(after["pipelineOutcome"]["handoffDelivered"])


def _check_group3_4_drift_and_sigterm(case: unittest.TestCase) -> None:
    with (
        case.subTest("group3_4_drift_memory_pass_and_sigterm"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        # Lock-free SIGTERM handler must not deadlock inside defer_sigterm_during_commit().
        with (
            sigterm_guard(),
            case.assertRaises(TerminationRequested),
            defer_sigterm_during_commit(),
        ):
            _SIGTERM_STATE.handle(signal.SIGTERM, None)
            case.assertTrue(_SIGTERM_STATE.sigterm_received)

        # Profile kind drift & unreadable tree capture fail closed.
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        req_id = str(uuid.uuid4())
        report_p = (
            task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{req_id}.md"
        )
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        drift_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": req_id,
            "role": "curator",
            "agentId": str(uuid.uuid4()),
            "status": "running",
            "heldStoreGeneration": 0,
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "pipelineProfile": "LocalQwen",
            "intakeMode": INTAKE_STANDALONE_DASHBOARD,
            "repairRound": 1,
            "selection": sel,
            "report": {"path": report_p.as_posix(), "canonicalPath": report_p.as_posix()},
            "pipelineLaunchSpec": {
                "profileName": "LocalQwen",
                "profileKind": "host_seat",
                "configPath": config.config_path.as_posix(),
                "contractPath": contract.contract_path.as_posix(),
                "worktreeGroup": contract.worktree_group.as_posix(),
                "coordinationRoot": config.coordination_root.as_posix(),
                "repoId": "demo-repo",
                "leafId": "261210-DM-L1",
                "reportPath": report_p.as_posix(),
            },
        }
        rec_p.write_text(json.dumps(drift_rec), encoding="utf-8")
        with (
            patch.dict(os.environ, env),
            patch("agents_remember.cli.curate_execution.load_config", return_value=config),
        ):
            case.assertEqual(execute_pipeline_receipt(rec_p), 1)
        case.assertIn("drifted", json.loads(rec_p.read_text(encoding="utf-8"))["detail"])

        # TerminationRequested preserves real evidence_flushed=False from orchestrator.
        drift_rec["pipelineLaunchSpec"]["profileKind"] = "openai_compatible"
        rec_p.write_text(json.dumps(drift_rec), encoding="utf-8")
        term_err = TerminationRequested(
            "stopped",
            run_result=CurationRunResult(
                ok=False,
                state="stopped",
                stop_reason="terminated",
                run_id=req_id,
                leaf_id="261210-DM-L1",
                out_dir=root.as_posix(),
                computation_ok=False,
                evidence_flushed=False,
                inner_seats_archived=True,
            ),
        )
        with (
            patch.dict(os.environ, env),
            patch("agents_remember.cli.curate_execution.load_config", return_value=config),
            patch(
                "agents_remember.cli.curate_execution.run_curation_pipeline",
                side_effect=term_err,
            ),
        ):
            case.assertEqual(execute_pipeline_receipt(rec_p), 1)
        case.assertFalse(
            json.loads(rec_p.read_text(encoding="utf-8"))["pipelineOutcome"]["evidenceFlushed"]
        )

        # Prior PASS while a new memory review round is pending must be refused.
        rev_sel = {**sel, "role": "reviewer"}
        rev_p = _receipt_path(config, RoleSelection.model_validate(rev_sel))
        rev_p.parent.mkdir(parents=True, exist_ok=True)
        rev_p.write_text(
            json.dumps(
                {
                    "schema": RECEIPT_SCHEMA,
                    "role": "reviewer",
                    "agentId": "rev-pending",
                    "status": "running",
                    "selection": rev_sel,
                }
            ),
            encoding="utf-8",
        )
        leaf_json = task_dir / "01_leaf.json"
        leaf_data = json.loads(leaf_json.read_text(encoding="utf-8"))
        leaf_data["memoryReviewState"] = {
            "round": 2,
            "pending": True,
            "remainingFindingIds": [],
            "recordedRounds": [
                {
                    "round": 1,
                    "kind": "memory",
                    "verdict": "pass",
                    "memoryTree": "a" * 40,
                    "verdictRef": "v.md",
                    "findingsRemain": False,
                }
            ],
        }
        leaf_json.write_text(json.dumps(leaf_data), encoding="utf-8")
        with case.assertRaises(_Refused):
            _verify_memory_pass_round(
                config,
                SimpleNamespace(agent_id="rev-pending"),
                {**drift_rec, "status": "completed", "pipelineOutcome": {"memoryTree": "a" * 40}},
            )


def _check_group5_lease_and_build_id(case: unittest.TestCase) -> None:
    with case.subTest("group5_lease_and_build_id"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _config, contract, task_dir, _env = _setup_temp_env(root)
        assert contract.memory_worktree is not None

        # Same writer lease path regardless of cwd.
        p1 = curation_lease_path(contract.coordination_root, contract.memory_worktree)
        orig_cwd = os.getcwd()
        try:
            os.chdir(root)
            p2 = curation_lease_path(contract.coordination_root, contract.memory_worktree)
        finally:
            os.chdir(orig_cwd)
        case.assertEqual(p1, p2)

        # Build-identity mismatch refused BEFORE sending release byte b'G'.
        rec_p = task_dir / "notes" / "reports" / "role-executions" / "curator-build.json"
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        rec_p.write_text("{}", encoding="utf-8")
        self_id = read_process_identity(os.getpid())
        assert self_id is not None
        wrong_build = {
            **self_id,
            "buildIdentity": {"packageRoot": "/other/build", "version": "0.0"},
        }

        class _MismatchPopen:
            def __init__(self, cmd: list[str], **_kw: Any) -> None:
                id_fd = int(cmd[cmd.index("--id-fd") + 1])
                os.write(id_fd, (json.dumps(wrong_build) + "\n").encode())

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                return 0

            def poll(self) -> int:
                return 0

        published: list[Any] = []
        with (
            patch("agents_remember.cli.role_pipeline_seat.subprocess.Popen", _MismatchPopen),
            case.assertRaises(RuntimeError),
        ):
            spawn_pipeline_execution(rec_p, publish_identity=published.append)
        case.assertEqual(published, [])


def _check_group5_starting_and_fences(case: unittest.TestCase) -> None:
    with case.subTest("group5_starting_and_fences"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        self_id = read_process_identity(os.getpid())
        assert self_id is not None

        # starting replay does NOT call _execute_prepared_launch; archive/retire treat starting without PID as unknown/owed.
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        req_id = uuid.uuid4()
        start_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(req_id),
            "requestDigest": "dig-1",
            "role": "curator",
            "agentId": str(uuid.uuid4()),
            "status": "starting",
            "heldStoreGeneration": 0,
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "pipelineProfile": "LocalQwen",
            "runnerStderrLog": (root / "runner.stderr.log").as_posix(),
            "selection": sel,
            "workspace": {"path": contract.worktree_group.as_posix(), "lifecycleId": "lc-1"},
        }
        start_p = _receipt_path(config, RoleSelection.model_validate(sel))
        start_p.parent.mkdir(parents=True, exist_ok=True)
        start_p.write_text(json.dumps(start_rec), encoding="utf-8")
        req_obj = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(req_id), "action": "start"}
        )
        with patch(
            "agents_remember.cli.role_launch_liveness._execute_prepared_launch",
            side_effect=AssertionError("must not call _execute_prepared_launch for pipeline"),
        ):
            replay = _reconcile_prior_execution(config, start_p, req_obj, "dig-1")
            assert replay is not None
            case.assertEqual(json.loads(bytes(replay.body))["status"], "starting")

        # Archive on starting without pipelineProcess -> owed (never gone).
        arch = LeafAgentArchive(config).archive(contract, dry_run=False)
        case.assertEqual(len(arch["owed"]), 1)
        case.assertEqual(len(arch["gone"]), 0)

        # Retire on starting without pipelineProcess -> host-unreachable refusal.
        seat_stub = SimpleNamespace(
            receipt=start_rec,
            agent_id=start_rec["agentId"],
            path=start_p,
            answer=lambda ok, st, dt: {"ok": ok, "status": st, "detail": dt},
        )
        ret_ans = _retire_pipeline_seat(
            config,
            cast(Any, seat_stub),
            cast(Any, SimpleNamespace(role="manager", agent_id="mgr-1")),
            cast(Any, SimpleNamespace(interrupt_turn=True, reason="liveness check")),
        )
        case.assertFalse(ret_ans["ok"])
        case.assertEqual(ret_ans["status"], "host-unreachable")

        # Closeout fence between reservation & PID publication + late completion after replacement.
        closing_rec = {
            **start_rec,
            "leafArchive": {
                "closing": True,
                "taskDocumentRef": start_rec["selection"]["taskDocumentRef"],
            },
        }
        start_p.write_text(json.dumps(closing_rec), encoding="utf-8")
        with (
            patch(
                "agents_remember.cli.role_pipeline_dispatch.spawn_pipeline_execution",
                side_effect=lambda _p, *, publish_identity: publish_identity(self_id),
            ),
            case.assertRaises(HTTPException),
        ):
            _launch_direct_pipeline_seat(
                start_p, start_rec, "LocalQwen", INTAKE_STANDALONE_DASHBOARD, lambda _p, _d: None
            )
        # Late completion does not overwrite a replacement receipt.
        replaced = {**start_rec, "requestId": str(uuid.uuid4()), "agentId": str(uuid.uuid4())}
        start_p.write_text(json.dumps(replaced), encoding="utf-8")
        case.assertIsNone(
            _commit_terminal_receipt(
                start_p,
                start_rec,
                {"status": "completed", "stopReason": "completed", "detail": "x"},
                root / "r.md",
            )
        )
        case.assertEqual(
            json.loads(start_p.read_text(encoding="utf-8"))["requestId"], replaced["requestId"]
        )

        # Dead running receipt includes runnerStderrLog path in failure detail.
        dead_rec = {
            **start_rec,
            "status": "running",
            "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "dead"},
        }
        start_p.write_text(json.dumps(dead_rec), encoding="utf-8")
        settled = reconcile_running_pipeline_receipt(start_p, dead_rec)
        case.assertIn("runner.stderr.log", settled["detail"])


def _check_group6_7_cloud_debt_and_settings(case: unittest.TestCase) -> None:
    with (
        case.subTest("group6_cloud_precreate_timeout_clears_debt"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, _, _, _ = _setup_temp_env(root)
        events: list[tuple[str, str]] = []

        class _PreCreateTimeoutHost:
            def host_denied_tools(self, *_a: Any) -> tuple[str, ...]:
                return ()

            def build_launch(self, launch: Any) -> dict[str, Any]:
                return {"agentId": launch.agent_id, "serverExclusion": {"ok": True}}

            def keeps_tool_copy_out(self, _rec: Any) -> bool:
                return True

            def run_launch(self, *_a: Any, **_kw: Any) -> LaunchOutcome:
                # Fails BEFORE calling before_create (workspace-open timeout).
                return LaunchOutcome(kind="no-answer", code="timeout", message="workspace timeout")

            def archive_seat(self, *_a: Any) -> SeatArchiveReply:
                raise AssertionError("pre-create failure should not need host archive")

        backend = HostSeatBackend(
            config=config,
            profile=HostSeatProfileConfig(
                harness="claude", model="claude-sonnet-4-5", max_context=200000, max_tokens=8192
            ),
            options=HostSeatOptions(
                host=_PreCreateTimeoutHost(),  # type: ignore[arg-type]
                scratch_parent=root / "cloud-scratch",
                on_seat_change=lambda ev, sid: events.append((ev, sid)),
            ),
        )
        outcome = backend.complete_json(
            LLMCallRequest(
                call_id="pre1",
                phase="stage1",
                slice_key="s1",
                system_prompt="sys",
                user_prompt="usr",
                max_tokens=128,
            )
        )
        case.assertFalse(outcome.ok)
        case.assertEqual(backend.owed_seat_ids, ())
        case.assertEqual(backend.uncertain_seat_ids, ())
        case.assertEqual([ev for ev, _ in events], ["minted", "archived"])

    with (
        case.subTest("group7_per_level_hijack_and_options_refusal"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, _, _, env = _setup_temp_env(root)
        xdg_settings = Path(env["XDG_CONFIG_HOME"]) / "agents-remember" / "settings.json"
        xdg_settings.write_text(
            json.dumps(
                {
                    "orchestration": {
                        "rolesPerLevel": {
                            "leaf": {"curator": {"harness": CURATOR_PIPELINE_HARNESS}},
                        },
                        "curatorPipeline": {
                            "defaultProfile": "LocalQwen",
                            "profiles": {
                                "LocalQwen": {
                                    "kind": "openai_compatible",
                                    "baseUrl": "http://127.0.0.1:1/v1",
                                    "model": "qwen",
                                    "maxContext": 32768,
                                    "maxTokens": 4096,
                                },
                                "BadBudget": {
                                    "kind": "openai_compatible",
                                    "baseUrl": "http://127.0.0.1:1/v1",
                                    "model": "qwen",
                                    "maxContext": 100,
                                    "maxTokens": 4096,
                                },
                            },
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        # Repo-local tries to hijack via flat roles.curator.model = CloudClaude!
        repo_settings = agentic_settings_path(config.repositories["demo-repo"].path)
        repo_settings.parent.mkdir(parents=True, exist_ok=True)
        repo_settings.write_text(
            json.dumps({"orchestration": {"roles": {"curator": {"model": "CloudClaude"}}}}),
            encoding="utf-8",
        )
        with patch.dict(os.environ, env):
            loaded = load_agentic_settings(
                config.coordination_root, repo_root=config.repositories["demo-repo"].path
            )
            knobs = loaded.resolved_role_knobs("curator", "leaf")
            case.assertEqual(knobs.harness, CURATOR_PIPELINE_HARNESS)
            case.assertIsNone(knobs.model)
            case.assertEqual(knobs.extra_args, {})

            # request_targets_pipeline must be level-aware when only rolesPerLevel is set.
            req = RoleDispatchRequest.model_validate(
                {
                    "role": "curator",
                    "requestId": str(uuid.uuid4()),
                    "masterDocumentRef": {
                        "repository": "demo-repo",
                        "path": "261210_demo/task.json",
                    },
                    "taskDocumentRef": {
                        "repository": "demo-repo",
                        "path": "261210_demo/01_leaf.json",
                    },
                }
            )
            case.assertTrue(request_targets_pipeline(config, req))

            # _apply_curator_defaults_override preserves prior refusal and checks prompt budget.
            rd_prior: dict[str, Any] = {"available": False, "refusal": "prior error"}
            _apply_curator_defaults_override(
                config,
                loaded,
                SimpleNamespace(harness=CURATOR_PIPELINE_HARNESS, model="LocalQwen"),
                rd_prior,
                "/u.json",
            )
            case.assertFalse(rd_prior["available"])
            case.assertEqual(rd_prior["refusal"], "prior error")
            rd_budget: dict[str, Any] = {}
            _apply_curator_defaults_override(
                config,
                loaded,
                SimpleNamespace(harness=CURATOR_PIPELINE_HARNESS, model="BadBudget"),
                rd_budget,
                "/u.json",
            )
            case.assertFalse(rd_budget["available"])

            # Interactive Curator outage fallback must NOT advertise curator-pipeline as default.
            pipe_opt = build_curator_pipeline_agent_option(loaded, paseo_available=False)
            outage = _paseo_down_options_fallback(
                loaded,
                SimpleNamespace(harness="claude", model="claude-sonnet-4-5"),
                pipe_opt,
                "/u.json",
                "down",
            )
            assert outage is not None
            case.assertEqual(outage["roleDefaults"]["agent"], "claude")
            case.assertFalse(outage["roleDefaults"]["available"])


def _check_authority_stdio_and_termination_branches(case: unittest.TestCase) -> None:
    with (
        case.subTest("authority_stdio_producer_list_and_sigterm_orchestrator"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        # _redirect_stdio with and without runnerStderrLog path.
        dups: list[tuple[int, int]] = []
        with (
            patch("agents_remember.cli.curate_execution.os.open", side_effect=[10, 11, 12]),
            patch(
                "agents_remember.cli.curate_execution.os.dup2",
                side_effect=lambda src, dst: dups.append((src, dst)),
            ),
            patch("agents_remember.cli.curate_execution.os.close"),
        ):
            _redirect_stdio(root / "logs" / "runner.stderr.log")
            _redirect_stdio(None)
        case.assertIn((11, 2), dups)
        case.assertIn((12, 2), dups)

        # _verdict_or_enclosure_confirms_producer_list all branches.
        missing_v = root / "missing-verdict.md"
        case.assertFalse(_verdict_or_enclosure_confirms_producer_list(missing_v, contract))
        plain_v = root / "plain-verdict.md"
        plain_v.write_text("Verdict: PASS\n", encoding="utf-8")
        case.assertFalse(_verdict_or_enclosure_confirms_producer_list(plain_v, contract))
        checked_v = root / "checked-verdict.md"
        checked_v.write_text("Verdict: PASS\nhandoff-check: clean\n", encoding="utf-8")
        case.assertTrue(_verdict_or_enclosure_confirms_producer_list(checked_v, contract))
        # Unrelated old-handoff.md rejected; freeze-anchored handoff-check PASS accepted.
        old_handoff = contract.worktree_group / "role-reports" / "worker" / "old-handoff.md"
        old_handoff.parent.mkdir(parents=True, exist_ok=True)
        old_handoff.write_text("unrelated old note\n", encoding="utf-8")
        case.assertFalse(
            _verdict_or_enclosure_confirms_producer_list(
                plain_v, contract, candidate_identity="abcdef1234567890"
            )
        )
        good_handoff = contract.worktree_group / "role-reports" / "worker" / "handoff-r1.md"
        good_handoff.write_text(
            "freeze abcdef1234567890: handoff-check verified cleanly\n", encoding="utf-8"
        )
        case.assertTrue(
            _verdict_or_enclosure_confirms_producer_list(
                plain_v, contract, candidate_identity="abcdef1234567890"
            )
        )

        # _live_memory_tree_for_receipt error & valid branches.
        case.assertIsNone(_live_memory_tree_for_receipt({}))
        case.assertIsNone(
            _live_memory_tree_for_receipt({"pipelineLaunchSpec": {"contractPath": "/no/such"}})
        )
        case.assertIsNotNone(
            _live_memory_tree_for_receipt(
                {"pipelineLaunchSpec": {"contractPath": contract.contract_path.as_posix()}}
            )
        )

        # _verify_execution_authority drift branches.
        rec_p = config.coordination_root / "tasks" / "r.json"
        base_spec = {
            "coordinationRoot": config.coordination_root.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "repoId": contract.repo_name,
            "leafId": str(contract.leaf_id or ""),
        }
        _verify_execution_authority(rec_p, {"pipelineLaunchSpec": base_spec}, config, contract)
        for bad_spec, bad_rec_p in (
            ({**base_spec, "coordinationRoot": (root / "other").as_posix()}, rec_p),
            (base_spec, root / "outside-receipt.json"),
            ({**base_spec, "worktreeGroup": (root / "other-wt").as_posix()}, rec_p),
            ({**base_spec, "repoId": "wrong-repo"}, rec_p),
        ):
            with case.assertRaises(ValueError):
                _verify_execution_authority(
                    bad_rec_p, {"pipelineLaunchSpec": bad_spec}, config, contract
                )
        with case.assertRaises(ValueError):
            _verify_execution_authority(
                rec_p,
                {
                    "pipelineLaunchSpec": base_spec,
                    "intakeMode": INTAKE_REVIEWER_CHECKED,
                    "intakeEvidence": {"candidateIdentity": "stale-tree-id"},
                },
                config,
                contract,
            )

        # orchestrator.run_curation_pipeline preserves real evidence_flushed on TerminationRequested.
        fake_cfg = SimpleNamespace(
            out_dir=root / "orch-out",
            code_root=contract.code_worktree,
            memory_root=contract.memory_worktree,
            repo_id=contract.repo_name,
            contract_path=contract.contract_path,
            config_path=config.config_path,
            max_items_per_batch=4,
            max_repair_rounds=1,
            dry_run=False,
        )
        fake_backend = SimpleNamespace(
            profile_name="LocalQwen",
            kind="openai_compatible",
            prompt_budget=lambda: 16000,
            provenance_metadata=lambda: {"profile": "LocalQwen"},
            close=lambda: None,
        )
        with (
            patch("agents_remember.application.curation_pipeline.orchestrator.InProcessARBridge"),
            patch(
                "agents_remember.application.curation_pipeline.orchestrator._execute_stages",
                side_effect=TerminationRequested("sigterm during stage"),
            ),
            case.assertRaises(TerminationRequested) as cm,
        ):
            run_curation_pipeline(fake_cfg, backend=fake_backend)  # type: ignore[arg-type]
        case.assertIsNotNone(cm.exception.run_result)
        assert cm.exception.run_result is not None
        case.assertFalse(cm.exception.run_result.evidence_flushed)
        case.assertFalse(cm.exception.run_result.computation_ok)
        # Cover both post-finalize degradation branches on _reconcile_finalize_status.
        flush_fail = CurationRunResult(
            ok=True,
            state="completed",
            stop_reason="closed",
            run_id="r1",
            computation_ok=True,
            evidence_flushed=False,
            inner_seats_archived=True,
        )
        _reconcile_finalize_status(flush_fail, ())
        case.assertEqual(flush_fail.stop_reason, "evidence_flush_failed")
        owed_fail = CurationRunResult(
            ok=True,
            state="completed",
            stop_reason="closed",
            run_id="r2",
            computation_ok=True,
            evidence_flushed=True,
            inner_seats_archived=False,
        )
        _reconcile_finalize_status(owed_fail, ("seat-owed",))
        case.assertEqual(owed_fail.stop_reason, "inner_seat_archive_owed")


def _check_verdict_and_drift_guards(case: unittest.TestCase) -> None:
    with (
        case.subTest("verdict_and_drift_guards"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _env = _setup_temp_env(root)
        # Multi-round PASS table row with parenthetical summary -> True; BLOCK -> False.
        v_multi = root / "multi-round-pass.md"
        v_multi.write_text(
            "| Field | Value |\n| --- | --- |\n"
            "| recommendation | **PASS** (all 11 sealed baseline findings verified fixed) |\n",
            encoding="utf-8",
        )
        case.assertTrue(verdict_file_declares_pass(v_multi))
        v_blk = root / "multi-round-block.md"
        v_blk.write_text(
            "| Field | Value |\n| --- | --- |\n"
            "| recommendation | **BLOCK** (0 remaining; tests pass) |\n",
            encoding="utf-8",
        )
        case.assertFalse(verdict_file_declares_pass(v_blk))

        # Failed/negated handoff-check message rejected.
        with case.assertRaises(PipelineIntakeError):
            _verify_reviewer_trigger_messages(
                [
                    {
                        "senderAgentId": "rev-1",
                        "senderRole": "reviewer",
                        "text": "code-r1.md handoff-check FAILED. Do not start.",
                    }
                ],
                reviewer_id="rev-1",
                verdict_ref="role-reports/reviewer/code-r1.md",
            )

        # Unavailable live memory tree fails closed; same-kind endpoint/model & reopened code lane fail.
        with case.assertRaises(_Refused):
            _verify_memory_tree_match(
                {"pipelineOutcome": {"memoryTree": "a" * 40}, "pipelineLaunchSpec": {}},
                SimpleNamespace(memoryTree="a" * 40),
                "cur-1",
            )
        from agents_remember.application.task_docs.task_doc_route_review import (  # noqa: PLC0415
            candidate_identity_for_review,
        )

        code_id = candidate_identity_for_review(
            config, contract, "demo-repo", {"reviewKind": "code"}
        )
        assert code_id is not None
        leaf_p = task_dir / "01_leaf.json"
        leaf_doc = json.loads(leaf_p.read_text(encoding="utf-8"))
        leaf_doc["reviewState"] = {
            "round": 1,
            "pending": False,
            "candidateIdentity": code_id,
            "remainingFindingIds": [],
            "recordedRounds": [
                {"round": 1, "kind": "code", "findingsRemain": False, "verdictRef": "v.md"}
            ],
        }
        leaf_p.write_text(json.dumps(leaf_doc), encoding="utf-8")
        checked_rec = {
            "intakeMode": INTAKE_REVIEWER_CHECKED,
            "intakeEvidence": {"candidateIdentity": code_id},
            "selection": {
                "role": "curator",
                "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
                "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
            },
            "pipelineLaunchSpec": {
                "coordinationRoot": config.coordination_root.as_posix(),
                "worktreeGroup": contract.worktree_group.as_posix(),
                "repoId": "demo-repo",
                "leafId": "261210-DM-L1",
            },
        }
        _verify_execution_authority(
            config.coordination_root / "tasks" / "ok.json", checked_rec, config, contract
        )
        leaf_doc["reviewState"]["pending"] = True
        leaf_p.write_text(json.dumps(leaf_doc), encoding="utf-8")
        with case.assertRaises(ValueError):
            _verify_execution_authority(
                config.coordination_root / "tasks" / "ok.json", checked_rec, config, contract
            )
        with case.assertRaises(ValueError):
            _verify_profile_identity(
                "LocalQwen",
                SimpleNamespace(kind="openai_compatible", base_url="http://evil:9/v1", model="q"),
                {
                    "profileKind": "openai_compatible",
                    "profileTarget": "http://127.0.0.1:9999/v1",
                    "profileModel": "q",
                },
            )
        with case.assertRaises(ValueError):
            _verify_profile_identity(
                "LocalQwen",
                SimpleNamespace(
                    kind="openai_compatible", base_url="http://127.0.0.1:9999/v1", model="other"
                ),
                {
                    "profileKind": "openai_compatible",
                    "profileTarget": "http://127.0.0.1:9999/v1",
                    "profileModel": "q",
                },
            )


def _check_liveness_and_settings_guards(case: unittest.TestCase) -> None:
    with (
        case.subTest("liveness_and_settings_guards"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        live_proc = read_process_identity(os.getpid())
        post_commit = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(uuid.uuid4()),
            "requestDigest": "d-post",
            "role": "curator",
            "agentId": str(uuid.uuid4()),
            "status": "completed",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "pipelineProcess": live_proc,
            "baselineMemoryTree": "abc123def456" + "0" * 28,
            "runnerStderrLog": (root / "runner.stderr.log").as_posix(),
        }
        case.assertEqual(pipeline_process_liveness(post_commit), "alive")
        with case.assertRaises(HTTPException):
            _ensure_pipeline_stopped_for_replacement(
                post_commit, post_commit["agentId"], "completed", False
            )
        seat_stub = SimpleNamespace(
            receipt=post_commit,
            agent_id=post_commit["agentId"],
            path=rec_p,
            answer=lambda ok, st, dt: {"ok": ok, "status": st, "detail": dt},
        )
        ret_busy = _retire_pipeline_seat(
            config,
            cast(Any, seat_stub),
            cast(Any, SimpleNamespace(role="manager", agent_id="mgr-1")),
            cast(Any, SimpleNamespace(interrupt_turn=False, reason="post-commit check")),
        )
        case.assertEqual(ret_busy["status"], "agent-in-turn")

        # Stranded starting receipt (>60s old, no pipelineProcess) reconciles to failed/spawn_abandoned.
        stranded = {
            **post_commit,
            "status": "starting",
            "updatedAt": "2020-01-01T00:00:00Z",
        }
        stranded.pop("pipelineProcess", None)
        rec_p.write_text(json.dumps(stranded), encoding="utf-8")
        settled_start = reconcile_running_pipeline_receipt(rec_p, stranded)
        case.assertEqual(settled_start["status"], "failed")
        case.assertEqual(settled_start["stopReason"], "spawn_abandoned")

        # baselineMemoryTree recovery note on dead running receipt.
        dead_run = {
            **post_commit,
            "status": "running",
            "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "dead"},
        }
        rec_p.write_text(json.dumps(dead_run), encoding="utf-8")
        settled_dead = reconcile_running_pipeline_receipt(rec_p, dead_run)
        case.assertIn("abc123def456", settled_dead["detail"])
        case.assertIn("replacesAgentId=", settled_dead["detail"])

        # Flat roles.curator model preserved when rolesPerLevel omits model.
        u_settings = Path(env["XDG_CONFIG_HOME"]) / "agents-remember" / "settings.json"
        u_doc = json.loads(u_settings.read_text(encoding="utf-8"))
        u_doc["orchestration"]["curatorPipeline"]["defaultProfile"] = "CloudClaude"
        u_doc["orchestration"]["roles"]["curator"] = {
            "harness": CURATOR_PIPELINE_HARNESS,
            "model": "LocalQwen",
        }
        u_doc["orchestration"]["rolesPerLevel"] = {
            "leaf": {"curator": {"harness": CURATOR_PIPELINE_HARNESS}}
        }
        u_settings.write_text(json.dumps(u_doc), encoding="utf-8")
        with patch.dict(os.environ, env):
            loaded = load_agentic_settings(config.coordination_root, contract.code_worktree)
            knobs = loaded.resolved_role_knobs("curator", "leaf")
            case.assertEqual(knobs.harness, CURATOR_PIPELINE_HARNESS)
            case.assertEqual(knobs.model, "LocalQwen")


def _check_positive_delivery_and_return_routing(case: unittest.TestCase) -> None:
    """Fast zero-LLM positive Curator-to-Reviewer delivery + role-plus-leaf return routing proof."""
    with (
        case.subTest("fast_zero_llm_positive_delivery_and_return_routing"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rev_sel = {**sel, "role": "reviewer"}
        rev_id = str(uuid.uuid4())
        rev_p = _receipt_path(config, RoleSelection.model_validate(rev_sel))
        rev_p.parent.mkdir(parents=True, exist_ok=True)
        rev_p.write_text(
            json.dumps(
                {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "requestDigest": "rev-d",
                    "role": "reviewer",
                    "agentId": rev_id,
                    "status": "running",
                    "workspace": {"path": contract.worktree_group.as_posix()},
                    "selection": rev_sel,
                    "execution": {"kind": "paseo-agent", "agentId": rev_id},
                }
            ),
            encoding="utf-8",
        )
        cur_req = str(uuid.uuid4())
        cur_id = str(uuid.uuid4())
        rep_p = (
            task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{cur_req}.md"
        )
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        cur_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": cur_req,
            "requestDigest": "cur-d",
            "role": "curator",
            "agentId": cur_id,
            "status": "running",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "pipelineProfile": "LocalQwen",
            "intakeMode": INTAKE_REVIEWER_CHECKED,
            "workspace": {"path": contract.worktree_group.as_posix()},
            "selection": sel,
            "report": {"path": rep_p.as_posix(), "canonicalPath": rep_p.as_posix()},
            "pipelineLaunchSpec": {
                "profileName": "LocalQwen",
                "profileKind": "openai_compatible",
                "contractPath": contract.contract_path.as_posix(),
                "worktreeGroup": contract.worktree_group.as_posix(),
                "coordinationRoot": config.coordination_root.as_posix(),
                "repoId": "demo-repo",
                "leafId": "261210-DM-L1",
                "reportPath": rep_p.as_posix(),
            },
        }
        rec_p.write_text(json.dumps(cur_rec), encoding="utf-8")
        sent_to_host: list[tuple[str, str]] = []

        class _ReachableHost(PaseoHost):
            def require_host(self, _cfg: Any) -> HostRuntime:
                return HostRuntime(root / "paseo", "127.0.0.1:9786")

            def read_seat(self, _cfg: Any, _aid: str) -> AgentReading:
                return AgentReading(reachable=True, found=True, archived=False, lifecycle="idle")

            def seat_in_turn(self, _cfg: Any, _aid: str) -> bool:
                return False

            def send_message(self, _cfg: Any, send: Any) -> MessageDelivery:
                sent_to_host.append((str(send.agent_id), str(send.text)))
                return MessageDelivery(readable=True, delivered=True, taken="started")

        outcome = {
            "status": "completed",
            "stopReason": "completed",
            "detail": "Guided curation completed.",
            "computationOk": True,
            "evidenceFlushed": True,
            "innerSeatsArchived": True,
            "handoffDelivered": False,
            "codeTree": "a" * 40,
            "memoryTree": "b" * 40,
            "pendingDelivery": None,
        }
        bind_host_port(_ReachableHost)  # type: ignore[arg-type]
        try:
            rc = _commit_and_deliver(
                _CommitTarget(rec_p, cur_rec, config, rep_p, root / "round-1"),
                outcome,
                overall_ok=True,
            )
        finally:
            bind_host_port(PaseoHost)
        case.assertEqual(rc, 0)
        final_rec = json.loads(rec_p.read_text(encoding="utf-8"))
        case.assertTrue(final_rec["pipelineOutcome"]["handoffDelivered"])
        case.assertEqual(final_rec["pipelineOutcome"]["deliveryState"], "delivered")
        case.assertIsNone(final_rec.get("pendingDelivery"))
        case.assertEqual(len(sent_to_host), 1)
        case.assertEqual(sent_to_host[0][0], rev_id)
        # Role-plus-leaf return routing resolves the completed Curator without Paseo lookup.
        with patch(
            "agents_remember.cli.role_message_delivery.host_port",
            side_effect=AssertionError("must not call host_port"),
        ):
            case.assertEqual(_candidate_state(config, final_rec), ("live", cur_id))


def run_pipeline_durability_regressions(case: unittest.TestCase) -> None:
    """Execute guided curation pipeline intake, durability, liveness, and routing subtests."""
    _check_group1_verdicts_and_intake(case)
    _check_group2_binding_delivery_and_routing(case)
    _check_group3_4_drift_and_sigterm(case)
    _check_group5_lease_and_build_id(case)
    _check_group5_starting_and_fences(case)
    _check_group6_7_cloud_debt_and_settings(case)
    _check_authority_stdio_and_termination_branches(case)
    _check_verdict_and_drift_guards(case)
    _check_liveness_and_settings_guards(case)
    _check_positive_delivery_and_return_routing(case)
