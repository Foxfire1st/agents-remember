"""Lifecycle, route, race, and durability regression subtests for guided curation pipeline."""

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

from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
)
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.lease import (
    _SIGTERM_STATE,
    TerminationRequested,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import (
    CurationRunResult,
    OutputPaths,
    _finalize_run,
)
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.cli.paseo_role_caller import StartingAgent
from agents_remember.cli.paseo_role_tools import (
    _answer_finished_hold,
    _maybe_handle_pipeline_message,
)
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.curate_outcome import _commit_and_deliver, _CommitTarget
from agents_remember.cli.pipeline.dispatch import (
    PipelineStartContext,
    start_pipeline_curator_execution,
)
from agents_remember.cli.pipeline.intake import (
    INTAKE_REVIEWER_CHECKED,
    PipelineIntakeError,
    handle_pipeline_role_message,
    open_held_pipeline_seat,
    preflight_held_pipeline_intake,
    verify_code_pass_evidence,
)
from agents_remember.cli.pipeline.process_control import read_process_identity
from agents_remember.cli.pipeline.seat_store import GUIDED_PIPELINE_EXECUTION_KIND
from agents_remember.cli.role_held_messages import _DrainBatch
from agents_remember.cli.role_held_store import held_seat_ref
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_receipts import (
    RECEIPT_SCHEMA,
    _receipt_path,
    selection_binding,
)
from agents_remember.cli.role_launch_routes import (
    _revive_execution,
    _role_launch_options_endpoint,
    _role_launch_result_endpoint,
)
from agents_remember.cli.role_message_delivery import _Recipient, _Refused
from agents_remember.cli.role_retire import _retire_pipeline_seat
from agents_remember.cli.role_start_answer import started_answer
from agents_remember.errors import HostCallFailure
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.models.curation_pipeline.profiles import HostSeatProfileConfig
from agents_remember.models.role_agents import RoleMessageCall, RoleMessageResponse
from agents_remember.models.role_launcher import (
    RoleDispatchRequest,
    RoleLauncherOptionsRequest,
    RoleResultRequest,
    RoleSelection,
)
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.tasks.route_review import ReviewRound, ReviewState
from agents_remember.tasks.store import write_task_doc
from curator_pipeline_identity_support import run_pipeline_identity_regressions
from curator_pipeline_routing_support import _setup_temp_env
from fastapi import HTTPException


def _check_role_message_models_and_freeze_anchors(case: unittest.TestCase) -> None:
    with (
        case.subTest("role_message_response_models_and_freeze_anchors"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        held_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(uuid.uuid4()),
            "agentId": str(uuid.uuid4()),
            "role": "curator",
            "status": "held",
            "heldSeat": True,
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "contractPath": contract.contract_path.as_posix(),
            "pipelineLaunchSpec": {
                "profileName": "LocalQwen",
                "profileKind": "openai_compatible",
                "model": "qwen3-32b",
            },
        }
        sender = StartingAgent("worker", "261210-DEMO-L1", "wrk-1")
        refusal = preflight_held_pipeline_intake(config, sender, held_rec, "missing verdict")
        parsed_refusal = RoleMessageResponse.model_validate(refusal)
        case.assertFalse(parsed_refusal.ok)
        case.assertEqual(parsed_refusal.refusal, "scope-check-failed")
        case.assertTrue(bool(parsed_refusal.nextAction))

        # Memory-review PASS acknowledgement validates under RoleMessageResponse.
        rec_path = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        mem_verdict = contract.worktree_group / "role-reports" / "reviewer" / "mem-r1.md"
        mem_verdict.parent.mkdir(parents=True, exist_ok=True)
        mem_verdict.write_text("# Memory review verdict\n", encoding="utf-8")
        live_rec = {
            **held_rec,
            "status": "completed",
            "heldSeat": False,
            "pipelineOutcome": {"memoryTree": "a" * 40},
        }
        rec_path.write_text(json.dumps(live_rec), encoding="utf-8")
        rev_sender = StartingAgent("reviewer", "261210-DEMO-L1", "rev-1")
        call = RoleMessageCall(
            text="Memory review PASS: mem-r1.md",
            agent_id=live_rec["agentId"],
            attach=[mem_verdict.as_posix()],
        )
        with patch(
            "agents_remember.cli.pipeline.memory_pass.verify_memory_pass_round",
            return_value=(
                live_rec["agentId"],
                "rev-1",
                SimpleNamespace(round=1, memoryTree="a" * 40, verdictRef=mem_verdict.as_posix()),
                "pass",
            ),
        ):
            ack = handle_pipeline_role_message(config, call, rev_sender, rec_path, live_rec)
        parsed_ack = RoleMessageResponse.model_validate(ack)
        case.assertTrue(parsed_ack.ok)
        case.assertEqual(parsed_ack.taken, "acknowledged-pass")

        # Canonical code-PASS intake enforces live candidateIdentity & producerChecksConfirmed.
        code_verdict = contract.worktree_group / "role-reports" / "reviewer" / "code-r2.md"
        code_verdict.write_text("arbitrary non-markdown content\n", encoding="utf-8")
        leaf_ref = TaskDocumentRef.model_validate(sel["taskDocumentRef"])
        resolved_leaf = TaskDocumentTopology(config.coordination_root).resolve(leaf_ref)
        live_cand = f"candidate-v1:{'2' * 64}"
        old_cand = f"candidate-v1:{'1' * 64}"
        for bad_cand, bad_confirmed in ((old_cand, True), (live_cand, False)):
            bad_doc = resolved_leaf.document.model_copy(
                update={
                    "reviewState": ReviewState(
                        round=2,
                        pending=False,
                        candidateIdentity=bad_cand,
                        remainingFindingIds=[],
                        recordedRounds=[
                            ReviewRound(
                                round=2,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=bad_confirmed,
                                verdictRef="role-reports/reviewer/code-r2.md",
                            )
                        ],
                    )
                }
            )
            write_task_doc(resolved_leaf.path.parent, bad_doc)
            with (
                patch(
                    "agents_remember.cli.pipeline.intake.candidate_identity_for_review",
                    return_value=live_cand,
                ),
                case.assertRaises(PipelineIntakeError),
            ):
                verify_code_pass_evidence(config, leaf_ref, contract)
        good_doc = resolved_leaf.document.model_copy(
            update={
                "reviewState": ReviewState(
                    round=2,
                    pending=False,
                    candidateIdentity=live_cand,
                    remainingFindingIds=[],
                    recordedRounds=[
                        ReviewRound(
                            round=2,
                            kind="code",
                            verdict="pass",
                            findingsRemain=False,
                            producerChecksConfirmed=True,
                            verdictRef="role-reports/reviewer/code-r2.md",
                        )
                    ],
                )
            }
        )
        write_task_doc(resolved_leaf.path.parent, good_doc)
        with patch(
            "agents_remember.cli.pipeline.intake.candidate_identity_for_review",
            return_value=live_cand,
        ):
            ev = verify_code_pass_evidence(config, leaf_ref, contract)
        case.assertEqual(ev.candidate_identity, live_cand)
        case.assertTrue(ev.producer_list_checked)


def _check_real_sigterm_commit_and_delivery_survival(case: unittest.TestCase) -> None:
    with (
        case.subTest("real_sigterm_handler_during_commit_and_delivery"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_p = task_dir / "notes" / "reports" / "role-executions" / "curator.json"
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        report_p = root / "report.md"
        round_dir = root / "round-1"
        round_dir.mkdir(parents=True, exist_ok=True)
        rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(uuid.uuid4()),
            "agentId": str(uuid.uuid4()),
            "role": "curator",
            "status": "running",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "intakeMode": INTAKE_REVIEWER_CHECKED,
            "reportPath": report_p.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "pipelineProfile": "LocalQwen",
            "pipelineProcess": read_process_identity(os.getpid()),
        }
        rec_p.write_text(json.dumps(rec), encoding="utf-8")
        target = _CommitTarget(
            receipt_path=rec_p,
            receipt=rec,
            runtime=config,
            report_path=report_p,
            round_dir=round_dir,
        )
        outcome = {
            "status": "completed",
            "stopReason": "completed",
            "detail": "Guided curation completed.",
            "computationOk": True,
            "evidenceFlushed": True,
            "innerSeatsArchived": True,
            "handoffDelivered": False,
            "codeTree": "b" * 40,
            "memoryTree": "a" * 40,
            "pendingDelivery": None,
            "counts": {},
        }
        with (
            sigterm_guard(),
            patch(
                "agents_remember.cli.pipeline.curate_outcome.deliver_candidate_to_reviewer",
                side_effect=TerminationRequested("late sigterm during delivery"),
            ),
        ):
            with case.assertRaises(TerminationRequested):
                _SIGTERM_STATE.handle(signal.SIGTERM, None)
            code = _commit_and_deliver(target, outcome, overall_ok=True)
        case.assertEqual(code, 0)
        saved = json.loads(rec_p.read_text(encoding="utf-8"))
        case.assertEqual(saved["status"], "completed")
        case.assertFalse(saved["pipelineOutcome"]["handoffDelivered"])


def _check_route_endpoints_and_mode2_payload(case: unittest.TestCase) -> None:
    with (
        case.subTest("route_level_options_result_and_revive"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, _contract, _task_dir, env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        with patch.dict(os.environ, env):
            req_m2 = RoleLauncherOptionsRequest.model_validate(
                {**sel, "agentId": CURATOR_PIPELINE_HARNESS, "modelId": "LocalQwen"}
            )
            with patch(
                "agents_remember.cli.role_launch_routes.host_port",
                side_effect=AssertionError("Mode 2 pipeline options must not call host_port"),
            ):
                resp_m2 = _role_launch_options_endpoint(config, req_m2)
            body_m2 = json.loads(bytes(resp_m2.body))["modelOptions"]
            case.assertEqual(body_m2["agentId"], CURATOR_PIPELINE_HARNESS)
            case.assertEqual(body_m2["modelId"], "LocalQwen")
            case.assertEqual(body_m2["discovery"]["features"], {"source": "fresh", "readAt": None})
            case.assertEqual(
                body_m2["discovery"]["serviceTiers"], {"source": "fresh", "readAt": None}
            )

            req_m1 = RoleLauncherOptionsRequest.model_validate(sel)
            with patch(
                "agents_remember.cli.role_launch_routes._launcher_catalog",
                side_effect=HostCallFailure("unreachable", "paseo down"),
            ):
                resp_down = _role_launch_options_endpoint(config, req_m1)
            body_down = json.loads(bytes(resp_down.body))
            case.assertIsNone(body_down["catalogDiscovery"]["readAt"])
            case.assertIn("warning", body_down["catalogDiscovery"])
            case.assertEqual(body_down["agents"][0]["id"], CURATOR_PIPELINE_HARNESS)

            sel_obj = RoleSelection.model_validate(sel)
            rec_path = _receipt_path(config, sel_obj)
            rec_path.parent.mkdir(parents=True, exist_ok=True)
            req_id = str(uuid.uuid4())
            rec_path.write_text(
                json.dumps(
                    {
                        "schema": RECEIPT_SCHEMA,
                        "requestId": req_id,
                        "agentId": str(uuid.uuid4()),
                        "role": "curator",
                        "status": "completed",
                        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                        "selection": selection_binding(sel_obj),
                        "pipelineProfile": "LocalQwen",
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "agents_remember.cli.role_launch_routes.host_port",
                side_effect=AssertionError("pipeline result must not require host"),
            ):
                res_resp = _role_launch_result_endpoint(
                    config, RoleResultRequest.model_validate({**sel, "requestId": req_id})
                )
            case.assertEqual(json.loads(bytes(res_resp.body))["status"], "completed")

            with case.assertRaises(HTTPException) as rev_ctx:
                _revive_execution(
                    config,
                    RoleDispatchRequest.model_validate(
                        {**sel, "requestId": req_id, "action": "revive"}
                    ),
                )
            case.assertEqual(rev_ctx.exception.status_code, 409)


def _check_cross_mode_replace_and_archive_liveness(case: unittest.TestCase) -> None:
    with (
        case.subTest("cross_mode_paseo_replace_and_archive_liveness"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_path = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        old_req_id = str(uuid.uuid4())
        old_agent_id = str(uuid.uuid4())
        paseo_incumbent = {
            "schema": RECEIPT_SCHEMA,
            "requestId": old_req_id,
            "requestDigest": "old-digest",
            "agentId": old_agent_id,
            "role": "curator",
            "status": "completed",
            "hostAgentExists": True,
            "selection": sel,
            "execution": {"kind": "paseo", "agentId": old_agent_id},
        }
        rec_path.write_text(json.dumps(paseo_incumbent), encoding="utf-8")

        req_new = RoleDispatchRequest.model_validate(
            {
                **sel,
                "requestId": str(uuid.uuid4()),
                "action": "start",
                "replacesAgentId": old_agent_id,
                "agentOverride": {"agentId": CURATOR_PIPELINE_HARNESS, "modelId": "LocalQwen"},
            }
        )
        context = resolve_role_launch_context(config, req_new)
        with patch.dict(os.environ, env):
            with (
                patch(
                    "agents_remember.cli.pipeline.dispatch._resolve_workspace",
                    return_value={
                        "contractPath": contract.contract_path.as_posix(),
                        "codeRoot": contract.code_worktree.as_posix(),
                        "memoryRoot": "",
                    },
                ),
                patch(
                    "agents_remember.cli.pipeline.dispatch.load_contract",
                    return_value=SimpleNamespace(
                        memory_worktree=None, code_worktree=contract.code_worktree
                    ),
                ),
                case.assertRaises(HTTPException) as bad_ctx,
            ):
                start_pipeline_curator_execution(
                    config,
                    context,
                    req_new,
                    PipelineStartContext(None, False, rec_path, "new-digest"),
                )
            case.assertEqual(bad_ctx.exception.status_code, 409)
            case.assertEqual(
                json.loads(rec_path.read_text(encoding="utf-8"))["agentId"], old_agent_id
            )

            fake_unconfirmed = SimpleNamespace(
                archive_seat=lambda _cfg, _aid: SimpleNamespace(found=True, archived=False),
                owns_execution=lambda ref: isinstance(ref, dict) and ref.get("kind") == "paseo",
                running_subagents=lambda _cfg, _aid: 0,
                read_seat=lambda _cfg, _aid: SimpleNamespace(
                    reachable=True,
                    found=True,
                    archived=False,
                    busy=False,
                    turn_active=False,
                    lifecycle="idle",
                    live=True,
                    in_turn=False,
                    status="idle",
                    unreachable_reason=None,
                ),
            )
            ws_dict = {
                "contractPath": contract.contract_path.as_posix(),
                "codeRoot": contract.code_worktree.as_posix(),
                "memoryRoot": contract.memory_worktree.as_posix()
                if contract.memory_worktree
                else "",
            }
            with (
                patch(
                    "agents_remember.cli.pipeline.dispatch._resolve_workspace",
                    return_value=ws_dict,
                ),
                patch(
                    "agents_remember.cli.pipeline.dispatch.host_port",
                    return_value=fake_unconfirmed,
                ),
                patch("agents_remember.models.host.port.host_port", return_value=fake_unconfirmed),
                patch(
                    "agents_remember.cli.role_launch_liveness.host_port",
                    return_value=fake_unconfirmed,
                ),
                case.assertRaises(HTTPException) as arch_ctx,
            ):
                start_pipeline_curator_execution(
                    config,
                    context,
                    req_new,
                    PipelineStartContext(None, True, rec_path, "new-digest"),
                )
            case.assertEqual(arch_ctx.exception.status_code, 409)

            archived_ids: list[str] = []
            fake_confirmed = SimpleNamespace(
                archive_seat=lambda _cfg, aid: (
                    archived_ids.append(aid) or SimpleNamespace(found=True, archived=True)
                ),
                owns_execution=fake_unconfirmed.owns_execution,
                running_subagents=fake_unconfirmed.running_subagents,
                read_seat=fake_unconfirmed.read_seat,
            )
            rec_path.write_text(json.dumps(paseo_incumbent), encoding="utf-8")
            with (
                patch(
                    "agents_remember.cli.pipeline.dispatch._resolve_workspace",
                    return_value=ws_dict,
                ),
                patch(
                    "agents_remember.cli.pipeline.dispatch.host_port",
                    return_value=fake_confirmed,
                ),
                patch("agents_remember.models.host.port.host_port", return_value=fake_confirmed),
                patch(
                    "agents_remember.cli.role_launch_liveness.host_port",
                    return_value=fake_confirmed,
                ),
            ):
                ok_resp = start_pipeline_curator_execution(
                    config,
                    context,
                    req_new,
                    PipelineStartContext(None, True, rec_path, "new-digest"),
                )
            case.assertIsNotNone(ok_resp)
            case.assertEqual(archived_ids, [old_agent_id])

        # Dry-run archive preview detects live post-commit pipelineProcess as owed.
        archive_host = SimpleNamespace(
            probe_seat=lambda _cfg, _aid, _timeout: SimpleNamespace(
                reachable=True,
                found=True,
                archived=True,
                unreachable_reason=None,
            ),
            archive_seat=lambda _cfg, _aid, **_kw: SimpleNamespace(
                found=True, archived=True, already_archived=True
            ),
        )
        live_proc = read_process_identity(os.getpid())
        assert live_proc is not None
        post_commit_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(uuid.uuid4()),
            "agentId": str(uuid.uuid4()),
            "role": "curator",
            "status": "completed",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "pipelineProcess": live_proc,
        }
        rec_path.write_text(json.dumps(post_commit_rec), encoding="utf-8")
        with patch("agents_remember.cli.role_launch_archive.host_port", return_value=archive_host):
            dry_preview = LeafAgentArchive(config).archive(contract, dry_run=True)
        case.assertEqual(len(dry_preview["owed"]), 1)

        # Stranded starting receipt with leafArchive.closing=True settles cleanly to gone.
        stranded_closing = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(uuid.uuid4()),
            "agentId": str(uuid.uuid4()),
            "role": "curator",
            "status": "starting",
            "startingAt": "2020-01-01T00:00:00Z",
            "updatedAt": "2020-01-01T00:00:00Z",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "leafArchive": {
                "closing": True,
                "taskDocumentRef": sel["taskDocumentRef"],
            },
        }
        rec_path.write_text(json.dumps(stranded_closing), encoding="utf-8")
        with patch("agents_remember.cli.role_launch_archive.host_port", return_value=archive_host):
            arch_res = LeafAgentArchive(config).archive(contract, dry_run=False)
        case.assertEqual(len(arch_res["owed"]), 0)
        case.assertEqual(len(arch_res["gone"]), 1)
        final_stranded = json.loads(rec_path.read_text(encoding="utf-8"))
        case.assertEqual(final_stranded["stopReason"], "spawn_abandoned")
        case.assertIn(final_stranded["status"], {"failed", "stopped"})


def _assert_retired_replay_and_retire_race(
    case: unittest.TestCase,
    config: Any,
    rec_path: Path,
    held_rec: dict[str, Any],
    opened_rec: dict[str, Any],
) -> None:
    sel = opened_rec["selection"]
    agent_id = str(opened_rec["agentId"])
    req_id = str(opened_rec["requestId"])
    retired_rec = {
        **opened_rec,
        "status": "stopped",
        "retiredBy": {"caller": "manager", "reason": "done"},
    }
    with case.assertRaises(_Refused) as arch_msg_ctx:
        _maybe_handle_pipeline_message(
            config,
            RoleMessageCall(text="hello", agent_id=agent_id),
            StartingAgent("manager", "261210-DEMO", "mgr-1"),
            _Recipient(agent_id=agent_id, receipt=retired_rec),
        )
    case.assertEqual(arch_msg_ctx.exception.refusal, "recipient-archived")

    rec_path.write_text(json.dumps(retired_rec), encoding="utf-8")
    with case.assertRaises(Exception) as replay_ctx:
        started_answer(
            config,
            RoleDispatchRequest.model_validate({**sel, "requestId": req_id, "action": "start"}),
        )
    case.assertIn("retired", str(replay_ctx.exception).lower())

    rec_path.write_text(json.dumps(opened_rec), encoding="utf-8")
    stale_seat_stub = SimpleNamespace(
        receipt={**held_rec, "status": "held"},
        agent_id=agent_id,
        path=rec_path,
        answer=lambda ok, st, dt: {"ok": ok, "status": st, "detail": dt},
    )
    race_ans = _retire_pipeline_seat(
        config,
        cast(Any, stale_seat_stub),
        cast(Any, SimpleNamespace(role="manager", agent_id="mgr-1")),
        cast(Any, SimpleNamespace(interrupt_turn=False, reason="race check")),
    )
    case.assertFalse(race_ans["ok"])
    case.assertEqual(race_ans["status"], "agent-in-turn")
    case.assertNotIn("retireIntent", json.loads(rec_path.read_text(encoding="utf-8")))


def _check_held_open_retired_replay_and_races(case: unittest.TestCase) -> None:
    with (
        case.subTest("held_open_spawn_failure_retired_replay_and_retire_race"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_path = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        agent_id = str(uuid.uuid4())
        req_id = str(uuid.uuid4())
        held_rec = {
            "schema": RECEIPT_SCHEMA,
            "requestId": req_id,
            "agentId": agent_id,
            "role": "curator",
            "status": "held",
            "heldSeat": True,
            "workspace": {"path": contract.worktree_group.as_posix()},
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "selection": sel,
            "contractPath": contract.contract_path.as_posix(),
            "pipelineLaunchSpec": {"profileName": "LocalQwen"},
        }
        rec_path.write_text(json.dumps(held_rec), encoding="utf-8")
        ref = held_seat_ref(rec_path, held_rec)
        assert ref is not None
        store_path = ref.store_path
        assert store_path is not None
        store_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.write_text(
            json.dumps(
                {
                    "schema": "ar-held-messages/v1",
                    "agentId": agent_id,
                    "deliveryClaim": "claim-1",
                    "messages": [
                        {
                            "id": "m-1",
                            "senderRole": "reviewer",
                            "senderAgentId": "rev-1",
                            "text": "code PASS",
                            "claim": "claim-1",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        batch = _DrainBatch(
            config=config,
            path=rec_path,
            receipt=held_rec,
            folder=contract.worktree_group.as_posix(),
            agent_id=agent_id,
            messages=[
                {
                    "id": "m-1",
                    "senderRole": "reviewer",
                    "senderAgentId": "rev-1",
                    "text": "code PASS",
                    "claim": "claim-1",
                }
            ],
            claim="claim-1",
        )

        # Spawn failure leaves held message intact and _answer_finished_hold raises _Refused.
        with (
            patch(
                "agents_remember.cli.pipeline.intake._verify_held_pipeline_batch",
                return_value=(
                    SimpleNamespace(
                        round_number=1,
                        reviewer_agent_id="rev-1",
                        to_dict=lambda: {"mode": INTAKE_REVIEWER_CHECKED},
                    ),
                    None,
                ),
            ),
            patch(
                "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
                side_effect=RuntimeError("spawn boom"),
            ),
        ):
            failed_open = open_held_pipeline_seat(batch)
        case.assertEqual(failed_open["outcome"], "open-failed")
        case.assertEqual(len(json.loads(store_path.read_text(encoding="utf-8"))["messages"]), 1)
        with case.assertRaises(_Refused) as open_fail_ctx:
            _answer_finished_hold(
                cast(Any, SimpleNamespace(recipient=SimpleNamespace(agent_id=agent_id))),
                {},
                failed_open,
                ref,
            )
        case.assertEqual(open_fail_ctx.exception.refusal, "host-unreachable")

        # Successful spawn clears heldSeat=False and sets execution={kind, agentId}.
        live_proc = read_process_identity(os.getpid())
        assert live_proc is not None

        def _ok_spawn(_p: Path, *, publish_identity: Any, **_kw: Any) -> dict[str, Any]:
            publish_identity(live_proc)
            return live_proc

        rec_path.write_text(json.dumps(held_rec), encoding="utf-8")
        store_doc = json.loads(store_path.read_text(encoding="utf-8"))
        store_doc["deliveryClaim"] = "claim-2"
        store_doc["messages"][0]["claim"] = "claim-2"
        store_path.write_text(json.dumps(store_doc), encoding="utf-8")
        batch = _DrainBatch(
            config=config,
            path=rec_path,
            receipt=held_rec,
            folder=contract.worktree_group.as_posix(),
            agent_id=agent_id,
            messages=[{**batch.messages[0], "claim": "claim-2"}],
            claim="claim-2",
        )
        with (
            patch(
                "agents_remember.cli.pipeline.intake._verify_held_pipeline_batch",
                return_value=(
                    SimpleNamespace(
                        round_number=1,
                        reviewer_agent_id="rev-1",
                        to_dict=lambda: {"mode": INTAKE_REVIEWER_CHECKED},
                    ),
                    None,
                ),
            ),
            patch(
                "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
                side_effect=_ok_spawn,
            ),
        ):
            ok_open = open_held_pipeline_seat(batch)
        case.assertEqual(ok_open["outcome"], "opened")
        opened_rec = json.loads(rec_path.read_text(encoding="utf-8"))
        case.assertFalse(opened_rec["heldSeat"])
        case.assertEqual(
            opened_rec["execution"],
            {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": agent_id},
        )
        _assert_retired_replay_and_retire_race(case, config, rec_path, held_rec, opened_rec)


def _check_provenance_owed_retry_and_lease_order(case: unittest.TestCase) -> None:
    with (
        case.subTest("provenance_reconcile_owed_retry_and_lease_order"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        out_dir = root / "ev"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = OutputPaths(directory=out_dir)
        run_res = CurationRunResult(
            run_id="r-prov",
            state="completed",
            ok=True,
            stop_reason="completed",
        )
        fake_env = SimpleNamespace(
            cfg=SimpleNamespace(
                contract_path=contract.contract_path,
                memory_root=root / "mem",
                code_root=root / "code",
            ),
            backend=SimpleNamespace(
                profile_fingerprint=lambda: {"kind": "openai_compatible"},
                owed_seat_ids=(),
            ),
            client=SimpleNamespace(
                close=lambda: None,
                calls=[],
                backend=SimpleNamespace(),
                telemetry=SimpleNamespace(
                    item_reasks=0,
                    slice_overflows=0,
                    quote_downgrades=0,
                    unexplained_attach_downgrades=0,
                ),
            ),
            draft=SimpleNamespace(entries=["entry-1"], records=[], history=[]),
            provenance=SimpleNamespace(
                started_at="2026-12-12T00:00:00Z",
                items=[],
                deterministic_alignments=[],
                disposition_flips=[],
            ),
            bridge=SimpleNamespace(stats=SimpleNamespace(summary=lambda: {})),
            result=run_res,
        )
        with patch(
            "agents_remember.application.curation_pipeline.orchestrator.write_strict_handoff",
            side_effect=HarnessAbort(StopReason.BACKEND_ERROR, "disk full"),
        ):
            _finalize_run(cast(Any, fake_env), out)
        prov = json.loads(out.provenance.read_text(encoding="utf-8"))
        case.assertFalse(prov["ok"])
        case.assertEqual(prov["state"], "error")
        case.assertEqual(prov["stopReason"], "evidence_flush_failed")
        case.assertIn("disk full", prov["phases"]["flushError"])

        # HostSeatBackend.close() performs one bounded retry pass for owed seats.
        retried: list[str] = []

        class _RetryHost:
            def archive_seat(self, _cfg: Any, aid: str) -> Any:
                retried.append(aid)
                return SimpleNamespace(found=True, archived=True)

        backend = HostSeatBackend(
            config=config,
            profile=HostSeatProfileConfig(
                harness="claude",
                model="claude-sonnet-4-6",
                max_context=200000,
                max_tokens=8192,
            ),
            options=HostSeatOptions(
                host=cast(Any, _RetryHost()),
                scratch_parent=root / "host-scratch",
            ),
        )
        backend._owed_seats.add("owed-1")
        backend.close()
        case.assertEqual(retried, ["owed-1"])
        case.assertEqual(backend.owed_seat_ids, ())

        # _record_baseline_memory_tree is not called when writer lease acquisition returns None.
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_path = task_dir / "notes" / "reports" / "role-executions" / "curator-lease.json"
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "agentId": str(uuid.uuid4()),
                    "role": "curator",
                    "status": "running",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "selection": sel,
                    "contractPath": contract.contract_path.as_posix(),
                    "report": {"canonicalPath": (root / "lease-report.md").as_posix()},
                    "pipelineProfile": "LocalQwen",
                    "pipelineLaunchSpec": {
                        "profileName": "LocalQwen",
                        "configPath": config.config_path.as_posix(),
                        "contractPath": contract.contract_path.as_posix(),
                        "coordinationRoot": config.coordination_root.as_posix(),
                    },
                }
            ),
            encoding="utf-8",
        )
        with (
            patch.dict(os.environ, env),
            patch(
                "agents_remember.cli.pipeline.curate_execution.load_config",
                return_value=config,
            ),
            patch(
                "agents_remember.cli.pipeline.curate_execution.acquire_curation_writer_lease",
                return_value=None,
            ),
            patch(
                "agents_remember.cli.pipeline.curate_execution._record_baseline_memory_tree",
                side_effect=AssertionError("must not record baseline before lease"),
            ),
        ):
            code = execute_pipeline_receipt(rec_path)
        case.assertEqual(code, 1)
        case.assertEqual(
            json.loads(rec_path.read_text(encoding="utf-8"))["stopReason"],
            "memory_writer_busy",
        )


def run_pipeline_lifecycle_regressions(case: unittest.TestCase) -> None:
    """Execute route, contract, race, SIGTERM, and provenance regression subtests."""
    _check_role_message_models_and_freeze_anchors(case)
    _check_real_sigterm_commit_and_delivery_survival(case)
    _check_route_endpoints_and_mode2_payload(case)
    _check_cross_mode_replace_and_archive_liveness(case)
    _check_held_open_retired_replay_and_races(case)
    _check_provenance_owed_retry_and_lease_order(case)
    run_pipeline_identity_regressions(case)
