"""Integration tests for durable pipeline notifications, crash recovery, and step_up routing."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curation_pipeline.lease import acquire_curation_writer_lease
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.cli.curate_execution import execute_pipeline_receipt
from agents_remember.cli.paseo_catalog import (
    LauncherCatalog,
    launcher_options,
    resolve_agent_selection,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.role_launch_defaults import host_free_role_defaults
from agents_remember.cli.role_launch_receipts import (
    _message_binding_projection_reference,
    _receipt_path,
    _replaced_agent_id,
)
from agents_remember.cli.role_launch_routes import (
    _BindingReservation,
    _reserve_message_binding_projection,
)
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_pipeline_dispatch import (
    _launch_direct_pipeline_seat,
    enrich_curator_launcher_options,
    reconcile_pipeline_leaf_occupancy,
    request_targets_pipeline,
    resolve_effective_curator_decision,
)
from agents_remember.cli.role_pipeline_intake import (
    INTAKE_REVIEWER_CHECKED,
    _spawn_opened_pipeline,
)
from agents_remember.cli.role_pipeline_notifications import (
    PURPOSE_CANDIDATE_HANDOFF,
    PURPOSE_TERMINAL_FAILURE,
    DeliveryIdentity,
    FailureIntentSpec,
    _classify_product_answer,
    attach_candidate_handoff_intent,
    attach_terminal_failure_intents,
    deterministic_delivery_id,
    drain_pipeline_delivery_intents,
    pipeline_recovery_ports,
    rebuild_pipeline_recovery_index,
    recover_pipeline_seats_tick,
    recovery_index_path,
    register_pipeline_recovery_path,
    resolve_live_manager_recipient,
    suppress_pending_deliveries_for_replacement,
)
from agents_remember.cli.role_pipeline_repair import _RepairSpawnCtx, _spawn_repair_worker
from agents_remember.cli.role_pipeline_seat import GUIDED_PIPELINE_EXECUTION_KIND
from agents_remember.cli.role_step_up_decisions import record_step_up
from agents_remember.cli.role_step_up_runtime import (
    selected_defaults,
    step_up_request,
    successor_prompt,
)
from agents_remember.controlplane.held_store_layout import HeldMessage, hold_message
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.agentic_settings import AgenticSettingsError, load_agentic_settings
from agents_remember.models.host.port import AgentReading, MessageDelivery
from agents_remember.models.role_launcher import (
    RoleAgentOverride,
    RoleDispatchRequest,
    RoleSelection,
)
from agents_remember.serving._app_lifespan import _DeliveryCollaborators, _held_delivery_tick
from agents_remember.tasks.route_review import ReviewFinding, ReviewRound, ReviewState
from agents_remember.tasks.store import read_task_doc, write_task_doc
from curation_pipeline_repair_fixtures import (
    ScriptedBackend,
    build_leaf_world,
    make_repair_receipt_fixture,
    sample_checkpoint,
    write_repair_verdict_fixture,
)
from fastapi import HTTPException


@dataclass(frozen=True, slots=True)
class _SeatSpec:
    role: str
    selection: dict[str, Any]
    agent_id: str
    status: str = "completed"
    host_exists: bool = True


@dataclass(frozen=True, slots=True)
class _Part1World:
    config: Any
    contract: Any
    root: Path
    base_sel: dict[str, Any]
    master_ref: dict[str, str]
    mgr_path: Path
    mgr_id: str
    fake_host: _FakeHostPort


def _declare_leaf_in_master(task_dir: Path) -> None:
    master_path = task_dir / "task.json"
    master_data = json.loads(master_path.read_text(encoding="utf-8"))
    master_data["subTasks"] = [
        {"number": "261210-DM-L1", "name": "Leaf 1", "file": "01_leaf.md", "status": "inProgress"}
    ]
    master_path.write_text(json.dumps(master_data, indent=2), encoding="utf-8")
    leaf_path = task_dir / "01_leaf.json"
    leaf_data = json.loads(leaf_path.read_text(encoding="utf-8"))
    leaf_data["master"] = "task.md"
    leaf_path.write_text(json.dumps(leaf_data, indent=2), encoding="utf-8")


def _write_user_settings_payload(root: Path, payload: dict[str, Any]) -> dict[str, str]:
    xdg = root / "xdg"
    settings_path = xdg / "agents-remember" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"XDG_CONFIG_HOME": xdg.as_posix()}


def _live_step_up_settings(
    *,
    curator_harness: str = CURATOR_PIPELINE_HARNESS,
    step_up: dict[str, Any] | None = None,
    spawn_harness: str | None = None,
) -> dict[str, Any]:
    curator_row: dict[str, Any] = {"harness": curator_harness}
    if curator_harness == CURATOR_PIPELINE_HARNESS:
        curator_row["model"] = "local-strata"
    if step_up is not None:
        curator_row["stepUp"] = step_up
    orch: dict[str, Any] = {
        "curatorPipeline": {
            "defaultProfile": "local-strata",
            "profiles": {
                "local-strata": {
                    "kind": "openai_compatible",
                    "baseUrl": "http://127.0.0.1:8080/v1",
                    "model": "qwen3-32b",
                    "maxContext": 131072,
                    "maxTokens": 8192,
                }
            },
        },
        "roles": {"curator": curator_row},
    }
    if spawn_harness is not None:
        orch["spawn"] = {"harness": spawn_harness}
    return {"orchestration": orch}


def _make_hosted_receipt(config: Any, root: Path, spec: _SeatSpec) -> tuple[Path, dict[str, Any]]:
    sel = RoleSelection.model_validate({**spec.selection, "role": spec.role})
    path = _receipt_path(config, sel)
    ws = root / f"ws-{spec.role}-{spec.agent_id[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": str(uuid.uuid4()),
        "role": spec.role,
        "selection": {**spec.selection, "role": spec.role},
        "agentId": spec.agent_id,
        "status": spec.status,
        "hostAgentExists": spec.host_exists,
        "heldStoreGeneration": 0,
        "execution": {"agentId": spec.agent_id} if spec.host_exists else {},
        "workspace": {"path": ws.as_posix()},
        "createdAt": "2026-12-16T20:00:00Z",
        "updatedAt": "2026-12-16T20:00:00Z",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return path, receipt


def _make_starting_receipt(
    config: Any,
    contract: Any,
    root: Path,
    base_sel: dict[str, Any],
    *,
    repair_round: int = 1,
) -> tuple[Path, dict[str, Any]]:
    rpath = _receipt_path(config, RoleSelection.model_validate({**base_sel, "role": "curator"}))
    rec = {
        "schema": "ar-role-execution/v1",
        "requestId": str(uuid.uuid4()),
        "role": "curator",
        "selection": {**base_sel, "role": "curator"},
        "agentId": str(uuid.uuid4()),
        "parentAgentId": "stale-parent-never-used",
        "status": "starting",
        "startingAt": (datetime.now(UTC) - timedelta(seconds=120))
        .isoformat()
        .replace("+00:00", "Z"),
        "heldStoreGeneration": 0,
        "repairRound": repair_round,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "pipelineProfile": "local-strata",
        "intakeMode": INTAKE_REVIEWER_CHECKED,
        "runnerStderrLog": (root / "stderr.log").as_posix(),
        "pipelineLaunchSpec": {
            "configPath": config.config_path.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "coordinationRoot": config.coordination_root.as_posix(),
            "leafId": "261210-DM-L1",
            "profileName": "local-strata",
            "profileModel": "qwen3-32b",
            "reportPath": (root / "report.md").as_posix(),
        },
        "report": {
            "path": (root / "report.md").as_posix(),
            "canonicalPath": (root / "report.md").as_posix(),
        },
        "workspace": {
            "path": contract.worktree_group.as_posix(),
            "memoryRoot": contract.memory_worktree.as_posix(),
        },
    }
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return rpath, rec


class _FakeHostPort:
    """In-memory host stub recording sends, message proofs, and archive attempts."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.archives: list[str] = []
        self.stored_ids: dict[str, set[str]] = {}

    def read_seat(self, _config: Any, _agent_id: str) -> AgentReading:
        return AgentReading(
            reachable=True, found=True, archived=False, lifecycle="idle", last_turn="replied"
        )

    def send_message(self, _config: Any, payload: Any) -> MessageDelivery:
        self.sent.append(
            {"agentId": payload.agent_id, "messageId": payload.message_id, "text": payload.text}
        )
        if payload.message_id:
            self.stored_ids.setdefault(payload.agent_id, set()).add(payload.message_id)
        return MessageDelivery(readable=True, delivered=True, taken="started")

    def seat_has_message(self, _config: Any, agent_id: str, message_id: str) -> bool:
        return message_id in self.stored_ids.get(agent_id, set())

    def seat_in_turn(self, _config: Any, _agent_id: str) -> bool:
        return False

    def owns_execution(self, reference: Any) -> bool:
        return (
            isinstance(reference, dict)
            and reference.get("kind") != GUIDED_PIPELINE_EXECUTION_KIND
            and bool(reference.get("agentId"))
        )

    def unoffered_role_providers(self) -> tuple[str, ...]:
        return ()

    def turn_ended_agents(self, _config: Any, _seen: dict[str, str]) -> list[str]:
        return []

    def archive_seat(self, _config: Any, agent_id: str) -> Any:
        self.archives.append(agent_id)
        return SimpleNamespace(ok=True, archived=True, gone=False, reachable=True, detail="ok")


def _sample_catalog() -> LauncherCatalog:
    return LauncherCatalog(
        agents=(
            {
                "id": "antigravity-acp",
                "label": "Antigravity ACP",
                "modelsKnown": True,
                "modesKnown": True,
                "models": [
                    {
                        "id": "gemini-4-neon-high",
                        "label": "Gemini 4 Neon High",
                        "efforts": ["high"],
                        "features": [
                            {
                                "key": "auto_accept",
                                "label": "Auto accept",
                                "kind": "boolean",
                                "default": False,
                                "governsPermissions": True,
                            }
                        ],
                    }
                ],
                "modes": [{"id": "auto", "label": "Auto", "isDefault": True}],
            },
            {
                "id": "codex",
                "label": "Codex",
                "modelsKnown": True,
                "modesKnown": True,
                "models": [{"id": "gpt-5", "label": "GPT-5", "efforts": ["high"], "features": []}],
                "modes": [{"id": "default", "label": "Default", "isDefault": True}],
            },
        ),
        origin="fresh",
        discovery={"source": "fresh", "readAt": "2026-12-16T22:00:00Z"},
        model_options="metadata",
        asked=True,
    )


def _patch_fake_host(fake_host: _FakeHostPort) -> Any:
    import contextlib  # noqa: PLC0415

    @contextlib.contextmanager
    def _ctx() -> Any:
        with (
            patch("agents_remember.cli.paseo_role_tools.host_port", return_value=fake_host),
            patch("agents_remember.cli.role_message_delivery.host_port", return_value=fake_host),
            patch(
                "agents_remember.cli.role_pipeline_notifications.host_port", return_value=fake_host
            ),
        ):
            yield

    return _ctx()


def _assert_spawn_failures(tc: unittest.TestCase, world: _Part1World) -> None:
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    with (
        patch(
            "agents_remember.cli.role_pipeline_dispatch.spawn_pipeline_execution",
            side_effect=RuntimeError("boom-direct"),
        ),
        _patch_fake_host(world.fake_host),
        tc.assertRaises(HTTPException),
    ):
        _launch_direct_pipeline_seat(
            rpath, rec, "local-strata", INTAKE_REVIEWER_CHECKED, lambda _p, _d: None
        )
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])

    world.fake_host.sent.clear()
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    batch_stub = SimpleNamespace(
        config=world.config, path=rpath, receipt=rec, agent_id=rec["agentId"]
    )
    with (
        patch(
            "agents_remember.cli.role_pipeline_intake.spawn_pipeline_execution",
            side_effect=RuntimeError("boom-held"),
        ),
        _patch_fake_host(world.fake_host),
    ):
        ans = _spawn_opened_pipeline(batch_stub, lambda _p, _d: None, lambda _r: False)
    assert ans is not None
    tc.assertEqual(ans["outcome"], "open-failed")
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])

    world.fake_host.sent.clear()
    rpath, rec = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel, repair_round=2
    )
    trigger = SimpleNamespace(next_repair_round=2, remaining_finding_ids=("MF-1",))
    ctx = _RepairSpawnCtx(
        config=world.config,
        recipient_path=rpath,
        expected_req=rec["requestId"],
        expected_agent=rec["agentId"],
        expected_gen=0,
        trigger=trigger,  # type: ignore[arg-type]
        verdict_json_path=world.root / "v.json",
        profile_name="local-strata",
    )
    with (
        patch(
            "agents_remember.cli.role_pipeline_repair.spawn_pipeline_execution",
            side_effect=RuntimeError("boom-repair"),
        ),
        _patch_fake_host(world.fake_host),
        tc.assertRaises(_Refused),
    ):
        _spawn_repair_worker(ctx)
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])


def _assert_lifespan_and_manager_recovery(tc: unittest.TestCase, world: _Part1World) -> None:
    world.fake_host.sent.clear()
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec["status"] = "running"
    rec["pipelineProcess"] = {"pid": 99999999, "startTicks": 123, "bootId": "dead-boot"}
    rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    tc.assertGreaterEqual(rebuild_pipeline_recovery_index(world.config), 1)
    tc.assertTrue(recovery_index_path(world.config.coordination_root).is_file())
    with (
        patch("agents_remember.cli.role_pipeline_seat.check_process_liveness", return_value="dead"),
        _patch_fake_host(world.fake_host),
    ):
        _held_delivery_tick(
            world.config,
            {},
            sweep=False,
            collaborators=_DeliveryCollaborators(
                host=world.fake_host,  # type: ignore[arg-type]
                pipeline_recovery=pipeline_recovery_ports(),
            ),
        )
    settled = json.loads(rpath.read_text(encoding="utf-8"))
    tc.assertEqual(settled["stopReason"], "process_exited_unexpectedly")
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])
    for n_entries in (2, 5):
        for idx in range(n_entries):
            register_pipeline_recovery_path(
                world.config.coordination_root, world.root / f"dummy-{n_entries}-{idx}.json", rec
            )
        tc.assertEqual(recover_pipeline_seats_tick(world.config, max_entries=2), 2)

    world.fake_host.sent.clear()
    world.mgr_path.write_text("{corrupt json", encoding="utf-8")
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec["status"] = "failed"
    rec["stopReason"] = "gate_failed"
    attach_terminal_failure_intents(rec, FailureIntentSpec(stop_reason="gate_failed"))
    rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    tc.assertEqual(resolve_live_manager_recipient(world.config, rec).state, "unreadable")
    drain_pipeline_delivery_intents(world.config, rpath)
    tc.assertEqual(
        json.loads(rpath.read_text(encoding="utf-8"))["pipelineOutcome"]["deliveryState"], "pending"
    )
    tc.assertEqual(world.fake_host.sent, [])
    new_mgr_id = str(uuid.uuid4())
    _make_hosted_receipt(
        world.config,
        world.root,
        _SeatSpec("manager", {"masterDocumentRef": world.master_ref}, new_mgr_id),
    )
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath)
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [new_mgr_id])


def _assert_uncertain_resend_and_classify(tc: unittest.TestCase, world: _Part1World) -> None:
    world.fake_host.sent.clear()
    fresh_rev_id = str(uuid.uuid4())
    _make_hosted_receipt(
        world.config, world.root, _SeatSpec("reviewer", world.base_sel, fresh_rev_id)
    )
    rpath3, rec3 = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel, repair_round=1
    )
    rec3["status"] = "failed"
    attach_terminal_failure_intents(rec3, FailureIntentSpec(stop_reason="gate_failed"))
    unc_did = deterministic_delivery_id(
        DeliveryIdentity(
            agent_id=rec3["agentId"],
            request_id=rec3["requestId"],
            repair_round=1,
            purpose=PURPOSE_TERMINAL_FAILURE,
            recipient_role="reviewer",
            recipient_id=fresh_rev_id,
        )
    )
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    for intent in rec3["pipelineDeliveries"]:
        if intent["recipientRole"] == "reviewer":
            intent.update(
                state="uncertain",
                deliveryId=unc_did,
                recipientAgentId=fresh_rev_id,
                attemptPid=99999999,
                attemptStartedAt=now_iso,
            )
    rpath3.write_text(json.dumps(rec3, indent=2), encoding="utf-8")
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath3)
    resent = [m for m in world.fake_host.sent if m["agentId"] == fresh_rev_id]
    tc.assertEqual([m["messageId"] for m in resent], [unc_did])
    tc.assertEqual(
        _classify_product_answer(
            {"status": "held", "heldMessageId": "h1"}, recipient_role="manager"
        )[0],
        "held",
    )
    tc.assertEqual(
        _classify_product_answer(
            {"status": "refused", "refusal": "recipient-archived"}, recipient_role="manager"
        )[0],
        "pending",
    )
    tc.assertEqual(
        _classify_product_answer(
            {"status": "refused", "refusal": "recipient-archived"}, recipient_role="reviewer"
        )[0],
        "settled",
    )
    tc.assertEqual(
        _classify_product_answer(
            {"status": "refused", "refusal": "host-unreachable"}, recipient_role="manager"
        )[0],
        "pending",
    )
    tc.assertEqual(
        _classify_product_answer(
            {"status": "refused", "refusal": "other"}, recipient_role="manager"
        )[0],
        "refused",
    )


def _assert_handoff_crash_and_no_resend(tc: unittest.TestCase, world: _Part1World) -> None:
    world.fake_host.sent.clear()
    open_rev_id = str(uuid.uuid4())
    _rev_path, rev_rec = _make_hosted_receipt(
        world.config, world.root, _SeatSpec("reviewer", world.base_sel, open_rev_id)
    )
    rpath, rec = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel, repair_round=1
    )
    rec["status"] = "completed"
    rec["stopReason"] = "completed"
    attach_candidate_handoff_intent(
        rec,
        code_tree="a" * 40,
        memory_tree="b" * 40,
        report_path=(world.root / "report.md").as_posix(),
    )
    expected_did = deterministic_delivery_id(
        DeliveryIdentity(
            agent_id=rec["agentId"],
            request_id=rec["requestId"],
            repair_round=1,
            purpose=PURPOSE_CANDIDATE_HANDOFF,
            recipient_role="reviewer",
            recipient_id=open_rev_id,
        )
    )
    world.fake_host.stored_ids.setdefault(open_rev_id, set()).add(expected_did)
    rec["pipelineDeliveries"][0].update(
        state="uncertain", deliveryId=expected_did, recipientAgentId=open_rev_id
    )
    rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath)
    recovered = json.loads(rpath.read_text(encoding="utf-8"))
    tc.assertEqual(world.fake_host.sent, [])
    tc.assertTrue(recovered["pipelineOutcome"]["handoffDelivered"])
    tc.assertEqual(recovered["pipelineOutcome"]["deliveryState"], "delivered")

    rpath2, rec2 = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel, repair_round=1
    )
    rec2["status"] = "failed"
    attach_terminal_failure_intents(rec2, FailureIntentSpec(stop_reason="gate_failed"))
    perm_did = deterministic_delivery_id(
        DeliveryIdentity(
            agent_id=rec2["agentId"],
            request_id=rec2["requestId"],
            repair_round=1,
            purpose=PURPOSE_TERMINAL_FAILURE,
            recipient_role="reviewer",
            recipient_id=open_rev_id,
        )
    )
    hold_message(
        rev_rec["workspace"]["path"],
        open_rev_id,
        HeldMessage(
            sender_line="From Agents Remember (product)",
            sender_agent_id="agents-remember",
            text="prior notice",
            reason="permission-pending",
            attempted_message_id=perm_did,
        ),
    )
    for intent in rec2["pipelineDeliveries"]:
        if intent["recipientRole"] == "reviewer":
            intent.update(state="uncertain", deliveryId=perm_did, recipientAgentId=open_rev_id)
    rpath2.write_text(json.dumps(rec2, indent=2), encoding="utf-8")
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath2)
    after_perm = json.loads(rpath2.read_text(encoding="utf-8"))
    rev_intent = next(
        i for i in after_perm["pipelineDeliveries"] if i["recipientRole"] == "reviewer"
    )
    tc.assertEqual(rev_intent["state"], "permission-pending")
    tc.assertNotIn(open_rev_id, [m["agentId"] for m in world.fake_host.sent])

    recovered["repairRound"] = 2
    attach_terminal_failure_intents(recovered, FailureIntentSpec(stop_reason="gate_failed"))
    suppress_pending_deliveries_for_replacement(recovered)
    r1_handoff = next(i for i in recovered["pipelineDeliveries"] if i["repairRound"] == 1)
    r2_intents = [i for i in recovered["pipelineDeliveries"] if i["repairRound"] == 2]
    tc.assertEqual(r1_handoff["state"], "accepted")
    tc.assertTrue(all(i["state"] == "superseded" for i in r2_intents))
    _assert_uncertain_resend_and_classify(tc, world)


def _assert_detached_predecessor_step_up(
    tc: unittest.TestCase,
    config: Any,
    contract: Any,
    root: Path,
    sel_dict: dict[str, Any],
) -> None:
    from agents_remember.cli.role_launch_admission import (  # noqa: PLC0415
        Admission,
        prepare_first_run_for,
    )

    fake_host = _FakeHostPort()
    rpath = _receipt_path(config, RoleSelection.model_validate(sel_dict))
    pipe_req_id = str(uuid.uuid4())
    pipe_agent_id = str(uuid.uuid4())
    pipe_rec: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": pipe_req_id,
        "role": "curator",
        "selection": sel_dict,
        "agentId": pipe_agent_id,
        "parentAgentId": "mgr-1",
        "status": "running",
        "heldStoreGeneration": 0,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "hostAgentExists": False,
        "pipelineProfile": "local-strata",
        "pipelineLaunchSpec": {
            "profileName": "local-strata",
            "profileKind": "openai_compatible",
            "profileModel": "qwen3-32b",
        },
        "choices": {
            "agent": {
                "value": CURATOR_PIPELINE_HARNESS,
                "observedValue": CURATOR_PIPELINE_HARNESS,
            },
            "model": {"value": "local-strata", "observedValue": "qwen3-32b"},
        },
        "report": {
            "path": (root / "pipe-report.md").as_posix(),
            "canonicalPath": (root / "pipe-report.md").as_posix(),
        },
        "workspace": {
            "path": contract.worktree_group.as_posix(),
            "memoryRoot": contract.memory_worktree.as_posix(),
        },
        "execution": {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": pipe_agent_id},
        "pipelineProcess": {"pid": os.getpid(), "startTicks": 1, "bootId": "b"},
    }
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(json.dumps(pipe_rec, indent=2), encoding="utf-8")

    replay_req = RoleDispatchRequest.model_validate(
        {**sel_dict, "requestId": pipe_req_id, "action": "start"}
    )
    with patch(
        "agents_remember.cli.role_launch_routes._require_paseo_runtime",
        side_effect=AssertionError("must not require Paseo on pipeline replay"),
    ):
        prepare_first_run_for(config, replay_req, Admission(receipt_path=rpath, existing=True))

    step_req = RoleDispatchRequest.model_validate(
        {**sel_dict, "requestId": str(uuid.uuid4()), "action": "start", "stepUp": "Escalate."}
    )
    tc.assertIsNone(
        step_up_request(
            step_req, {"stepUp": {"source": "step-up requested: Escalate."}}, pipe_rec
        ).replaces_agent_id
    )
    explicit_req = step_req.model_copy(
        update={"replaces_agent_id": pipe_agent_id, "replaces_interrupt_turn": True}
    )
    preserved = step_up_request(
        explicit_req, {"stepUp": {"source": "step-up requested: Escalate."}}, pipe_rec
    )
    tc.assertEqual(preserved.replaces_agent_id, pipe_agent_id)
    tc.assertTrue(preserved.replaces_interrupt_turn)

    failed_pipe = {**pipe_rec, "status": "failed", "stopReason": "gate_failed"}
    failed_pipe.pop("pipelineProcess", None)
    rpath.write_text(json.dumps(failed_pipe, indent=2), encoding="utf-8")
    lease = acquire_curation_writer_lease(contract.coordination_root, contract.memory_worktree)
    assert lease is not None
    try:
        with tc.assertRaises(HTTPException) as err_ctx:
            reconcile_pipeline_leaf_occupancy(
                config,
                rpath,
                failed_pipe,
                SimpleNamespace(
                    started_by=StartingAgent("mgr-1", "manager", "261210-DM"),
                    replaces_agent_id=pipe_agent_id,
                    interrupt_turn=False,
                    request_id=str(uuid.uuid4()),
                    step_up=True,
                ),
            )
        tc.assertIn("writer lease", str(err_ctx.exception.detail))
    finally:
        lease.close()

    tc.assertIsNone(_replaced_agent_id(failed_pipe))
    step_req_failed = step_up_request(
        step_req,
        {"stepUp": {"source": "step-up requested: Escalate.", "from": {"agent": None}}},
        failed_pipe,
    )
    tc.assertEqual(step_req_failed.replaces_agent_id, pipe_agent_id)
    binding = {"requestId": str(step_req_failed.request_id), "role": "curator"}
    binding_ref = _message_binding_projection_reference(config, step_req_failed.request_id, binding)
    prepared: dict[str, Any] = {
        "role": "curator",
        "requestId": str(step_req_failed.request_id),
        "selection": sel_dict,
        "taskReportPath": (root / "new-report.md").as_posix(),
        "stepUp": {"source": "step-up requested: Escalate.", "from": {"agent": None}},
        "messageBindingProjection": {
            "requestId": str(step_req_failed.request_id),
            "binding": binding,
            "path": binding_ref["path"],
            "sha256": binding_ref["sha256"],
        },
    }
    with (
        patch("agents_remember.cli.role_launch_receipts.host_port", return_value=fake_host),
        patch("agents_remember.cli.role_pipeline_seat.host_port", return_value=fake_host),
    ):
        _ref, host_replaces, _created, prior = _reserve_message_binding_projection(
            config,
            _BindingReservation(
                rpath,
                step_req_failed,
                "dig-new",
                prepared,
                StartingAgent("mgr-1", "manager", "261210-DM"),
            ),
        )
    tc.assertIsNone(prior)
    tc.assertIsNone(host_replaces)
    tc.assertEqual(fake_host.archives, [])
    tc.assertEqual(
        (
            prepared["stepUp"]["from"]["agent"],
            prepared["stepUp"]["from"]["model"],
            prepared["stepUp"]["from"]["observedModel"],
            prepared["predecessorReports"]["agentId"],
            prepared["predecessorReports"]["report"]["path"],
        ),
        (
            CURATOR_PIPELINE_HARNESS,
            "local-strata",
            "qwen3-32b",
            pipe_agent_id,
            (root / "pipe-report.md").as_posix(),
        ),
    )
    ctx_s = resolve_role_launch_context(config, step_req_failed)
    fake_start = SimpleNamespace(
        replaces_agent_id=None,
        context=ctx_s,
        role_handover=SimpleNamespace(
            handover=prepared,
            session_options={"stepUp": prepared["stepUp"]},
            workspace={
                "codeRoot": contract.code_worktree.as_posix(),
                "memoryRoot": contract.memory_worktree.as_posix(),
            },
        ),
    )
    prompt_text = successor_prompt(fake_start, "Base prompt.")  # type: ignore[arg-type]
    tc.assertIn(pipe_agent_id, prompt_text)
    tc.assertIn("pipe-report.md", prompt_text)
    tc.assertIn("local-strata", prompt_text)


def _assert_part1_exec_failures(
    tc: unittest.TestCase,
    env: tuple[Any, Any, Path, dict[str, Any], Path, Any],
    ids: tuple[str, str],
    fake_host: _FakeHostPort,
) -> None:
    config, contract, rec_path, base_rec, verdict_json, settings_stub = env
    mgr_id, rev_id = ids
    rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
    failed_res = SimpleNamespace(
        ok=False,
        state="stopped",
        stop_reason="gate_failed",
        detail="Round 2 failed schema validation.",
        computation_ok=False,
        evidence_flushed=True,
        inner_seats_archived=True,
        checkpoint_path="",
        out_dir=(rec_path.parent / "round-2").as_posix(),
        counts={"repairRound": 2},
        phases={"stage3_review_repair": {}, "stop": {"reason": "repair_exhausted"}},
    )
    with (
        patch(
            "agents_remember.cli.curate_execution.load_agentic_settings",
            return_value=settings_stub,
        ),
        patch(
            "agents_remember.cli.curate_execution.build_backend",
            return_value=ScriptedBackend([]),
        ),
        patch(
            "agents_remember.cli.curate_execution.run_scoped_review_repair",
            return_value=failed_res,
        ),
        _patch_fake_host(fake_host),
    ):
        rc = execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json)
    tc.assertEqual(rc, 1)
    by_recipient = {m["agentId"]: m for m in fake_host.sent}
    tc.assertEqual(set(by_recipient), {mgr_id, rev_id})
    tc.assertIn("step_up", by_recipient[mgr_id]["text"])
    tc.assertIn("repair_exhausted", by_recipient[mgr_id]["text"])
    tc.assertIn("No candidate produced — stop waiting.", by_recipient[rev_id]["text"])
    with _patch_fake_host(fake_host):
        drain_pipeline_delivery_intents(config, rec_path)
    tc.assertEqual(len(fake_host.sent), 2)

    fake_host.sent.clear()
    rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
    assert contract.memory_worktree is not None
    held_lease = acquire_curation_writer_lease(contract.coordination_root, contract.memory_worktree)
    assert held_lease is not None
    try:
        with (
            patch(
                "agents_remember.cli.curate_execution._atomic_write_text",
                side_effect=OSError("disk full"),
            ),
            _patch_fake_host(fake_host),
        ):
            rc = execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json)
    finally:
        held_lease.close()
    tc.assertEqual(rc, 1)
    saved = json.loads(rec_path.read_text(encoding="utf-8"))
    tc.assertEqual(saved["stopReason"], "memory_writer_busy")
    tc.assertEqual({m["agentId"] for m in fake_host.sent}, {mgr_id, rev_id})


def _assert_part2_step_up_seams(
    tc: unittest.TestCase,
    config: Any,
    root: Path,
    sel_dict: dict[str, Any],
    catalog: LauncherCatalog,
) -> None:
    req_base = RoleDispatchRequest.model_validate(
        {**sel_dict, "requestId": str(uuid.uuid4()), "action": "start"}
    )
    req_step = RoleDispatchRequest.model_validate(
        {
            **sel_dict,
            "requestId": str(uuid.uuid4()),
            "action": "start",
            "stepUp": "Pipeline failed round 2.",
        }
    )
    tc.assertTrue(request_targets_pipeline(config, req_base))
    tc.assertFalse(request_targets_pipeline(config, req_step))
    ctx = resolve_role_launch_context(config, req_step)
    bd, ho = host_free_role_defaults(config, ctx)
    stepped = selected_defaults(config, ctx, bd, req_step.step_up)
    ag, opts = resolve_agent_selection(config, stepped, ho, None, catalog=catalog)
    tc.assertEqual(
        (ag, opts["model"], opts["mode"], opts["featureValues"]),
        ("antigravity-acp", "gemini-4-neon-high", "auto", {"auto_accept": True}),
    )
    ov = RoleAgentOverride(agentId="codex", modelId="gpt-5")
    dec = resolve_effective_curator_decision(
        config, ctx, step_up=req_step.step_up, agent_override=ov
    )
    tc.assertEqual((dec.effective_agent, dec.targets_pipeline), ("codex", False))
    ov_ag, ov_opts = resolve_agent_selection(config, stepped, ho, ov, catalog=catalog)
    tc.assertEqual((ov_ag, ov_opts["model"]), ("codex", "gpt-5"))

    bad_env = _write_user_settings_payload(
        root / "bad",
        _live_step_up_settings(
            step_up={"harness": CURATOR_PIPELINE_HARNESS, "model": "local-strata"}
        ),
    )
    with patch.dict(os.environ, bad_env), tc.assertRaises(AgenticSettingsError):
        load_agentic_settings(config.coordination_root)
    none_env = _write_user_settings_payload(root / "none", _live_step_up_settings(step_up=None))
    req_miss = RoleDispatchRequest.model_validate(
        {**sel_dict, "requestId": str(uuid.uuid4()), "action": "start", "stepUp": "No row."}
    )
    with patch.dict(os.environ, none_env), tc.assertRaises(AgentsRememberError):
        request_targets_pipeline(config, req_miss)
    omit_env = _write_user_settings_payload(
        root / "omit",
        _live_step_up_settings(
            spawn_harness="codex",
            step_up={"model": "gpt-5", "mode": "default"},
        ),
    )
    with patch.dict(os.environ, omit_env):
        req_omit = RoleDispatchRequest.model_validate(
            {
                **sel_dict,
                "requestId": str(uuid.uuid4()),
                "action": "start",
                "stepUp": "Omitted harness.",
            }
        )
        tc.assertFalse(request_targets_pipeline(config, req_omit))
        ctx_o = resolve_role_launch_context(config, req_omit)
        bd_o, ho_o = host_free_role_defaults(config, ctx_o)
        sel_o = selected_defaults(config, ctx_o, bd_o, req_omit.step_up)
        ag_o, opt_o = resolve_agent_selection(config, sel_o, ho_o, None, catalog=catalog)
        tc.assertEqual((ag_o, opt_o["model"]), ("codex", "gpt-5"))


def _assert_part2_after_tries_and_persisted(
    tc: unittest.TestCase,
    config: Any,
    task_dir: Path,
    sel_dict: dict[str, Any],
    catalog: LauncherCatalog,
) -> None:
    leaf_doc_path = task_dir / "01_leaf.json"
    doc = read_task_doc(leaf_doc_path)
    doc.memoryReviewState = ReviewState(
        round=2,
        baselineFindings=[ReviewFinding(findingId="MF-1", description="Fix finding")],
        remainingFindingIds=["MF-1"],
        recordedRounds=[
            ReviewRound(
                round=1, kind="memory", verdict="block", verdictRef="r1.md", findingsRemain=True
            ),
            ReviewRound(
                round=2, kind="memory", verdict="block", verdictRef="r2.md", findingsRemain=True
            ),
        ],
    )
    write_task_doc(task_dir, doc)
    req_auto = RoleDispatchRequest.model_validate(
        {**sel_dict, "requestId": str(uuid.uuid4()), "action": "start"}
    )
    tc.assertFalse(request_targets_pipeline(config, req_auto))
    ctx_a = resolve_role_launch_context(config, req_auto)
    bd_a, ho_a = host_free_role_defaults(config, ctx_a)
    opts_resp = launcher_options(
        config, selected_defaults(config, ctx_a, bd_a, None), ho_a, catalog=catalog
    )
    enriched = enrich_curator_launcher_options(config, ctx_a, opts_resp)
    assert enriched is not None
    tc.assertEqual(enriched["roleDefaults"]["agent"], "antigravity-acp")
    down = enrich_curator_launcher_options(config, ctx_a, None, paseo_error="refused")
    assert down is not None
    tc.assertFalse(down["roleDefaults"]["available"])
    doc.memoryReviewState = None
    write_task_doc(task_dir, doc)
    record_step_up(
        config,
        {
            "role": "curator",
            "requestId": str(uuid.uuid4()),
            "createdAt": "2026-12-16T22:00:00Z",
            "selection": sel_dict,
            "agent": {"id": "antigravity-acp"},
            "sessionOptions": {"model": "gemini-4-neon-high", "mode": "auto"},
            "choices": {},
            "stepUp": {
                "source": "step-up requested: prior",
                "from": {"agent": CURATOR_PIPELINE_HARNESS, "model": "local-strata"},
            },
        },
    )
    tc.assertFalse(request_targets_pipeline(config, req_auto))


@pytest.mark.integration
class CuratorPipelineR100IntegrationTests(unittest.TestCase):
    """End-to-end integration proofs for durable notifications, recovery, and step_up routing."""

    def test_part1_terminal_failure_notifications_and_delivery_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_ref, contract, task_dir = build_leaf_world(root)
            _declare_leaf_in_master(task_dir)
            ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "round-1")
            verdict_json, verdict_sha = write_repair_verdict_fixture(
                root, ckpt_path, code_tree, mem_tree, task_dir
            )
            rec_path, _report_path, base_rec, settings_stub = make_repair_receipt_fixture(
                root, (config, task_ref, contract), (verdict_json, verdict_sha), mem_tree
            )
            master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
            base_sel = {
                "masterDocumentRef": master_ref,
                "taskDocumentRef": task_ref.model_dump(mode="json"),
            }
            base_rec["selection"] = {**base_sel, "role": "curator"}
            base_rec["parentAgentId"] = "mgr-old-stale-parent"
            mgr_id, rev_id = str(uuid.uuid4()), str(uuid.uuid4())
            _make_hosted_receipt(
                config, root, _SeatSpec("manager", {"masterDocumentRef": master_ref}, mgr_id)
            )
            _make_hosted_receipt(config, root, _SeatSpec("reviewer", base_sel, rev_id))
            fake_host = _FakeHostPort()

            with self.subTest("overall_ok=False, writer_busy, and report-write failure"):
                _assert_part1_exec_failures(
                    self,
                    (config, contract, rec_path, base_rec, verdict_json, settings_stub),
                    (mgr_id, rev_id),
                    fake_host,
                )

            with self.subTest("retired/closing and authority_mismatch send zero child notices"):
                fake_host.sent.clear()
                retired_rec = {
                    **base_rec,
                    "retiredBy": {"caller": "manager", "at": "2026-12-16T21:00:00Z"},
                }
                rec_path.write_text(json.dumps(retired_rec), encoding="utf-8")
                with _patch_fake_host(fake_host):
                    self.assertEqual(
                        execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json), 1
                    )
                self.assertEqual(fake_host.sent, [])
                bad_auth = json.loads(json.dumps(base_rec))
                bad_auth["pipelineLaunchSpec"]["coordinationRoot"] = (root / "wrong").as_posix()
                rec_path.write_text(json.dumps(bad_auth), encoding="utf-8")
                with _patch_fake_host(fake_host):
                    self.assertEqual(
                        execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json), 1
                    )
                self.assertEqual(fake_host.sent, [])

            with self.subTest(
                "standalone seat without master records deliveryState=not-applicable"
            ):
                standalone = json.loads(json.dumps(base_rec))
                standalone["selection"] = {
                    "role": "curator",
                    "taskDocumentRef": task_ref.model_dump(mode="json"),
                }
                standalone["intakeMode"] = "standalone-dashboard"
                standalone["repairRound"] = 1
                attach_terminal_failure_intents(
                    standalone, FailureIntentSpec(stop_reason="gate_failed", detail="standalone")
                )
                self.assertEqual(standalone["pipelineOutcome"]["deliveryState"], "not-applicable")
                self.assertIsNone(standalone.get("pendingDelivery"))

    def test_part1_spawn_failures_dead_pid_lifespan_recovery_and_handoff_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_ref, contract, task_dir = build_leaf_world(root)
            _declare_leaf_in_master(task_dir)
            master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
            base_sel = {
                "masterDocumentRef": master_ref,
                "taskDocumentRef": task_ref.model_dump(mode="json"),
            }
            mgr_id, rev_id = str(uuid.uuid4()), str(uuid.uuid4())
            mgr_path, _mgr_rec = _make_hosted_receipt(
                config, root, _SeatSpec("manager", {"masterDocumentRef": master_ref}, mgr_id)
            )
            _make_hosted_receipt(
                config,
                root,
                _SeatSpec("reviewer", base_sel, rev_id, status="held", host_exists=False),
            )
            world = _Part1World(
                config, contract, root, base_sel, master_ref, mgr_path, mgr_id, _FakeHostPort()
            )
            with self.subTest("pre-PID spawn_failed across direct, held-open, and repair paths"):
                _assert_spawn_failures(self, world)
            with self.subTest("dead-PID lifespan recovery, scaling, and unreadable Manager debt"):
                _assert_lifespan_and_manager_recovery(self, world)
            with self.subTest("candidate-handoff crash proof, held no-resend, late R1 suppression"):
                _assert_handoff_crash_and_no_resend(self, world)

    def test_part2_row832_step_up_routing_across_all_four_seams_and_predecessor_binding(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_ref, contract, task_dir = build_leaf_world(root)
            _declare_leaf_in_master(task_dir)
            master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
            sel_dict = {
                "role": "curator",
                "masterDocumentRef": master_ref,
                "taskDocumentRef": task_ref.model_dump(mode="json"),
            }
            step_up_cfg = {
                "harness": "antigravity-acp",
                "model": "gemini-4-neon-high",
                "mode": "auto",
                "featureValues": {"auto_accept": True},
                "afterTries": 2,
            }
            env = _write_user_settings_payload(root, _live_step_up_settings(step_up=step_up_cfg))
            catalog = _sample_catalog()

            with (
                self.subTest("step_up routing, precedence, INV-BNB5P1, omitted harness"),
                patch.dict(os.environ, env),
            ):
                _assert_part2_step_up_seams(self, config, root, sel_dict, catalog)
            with (
                self.subTest("automatic afterTries, persisted decision, options"),
                patch.dict(os.environ, env),
            ):
                _assert_part2_after_tries_and_persisted(self, config, task_dir, sel_dict, catalog)
            with (
                self.subTest("detached predecessor binding, lease check, exact replay"),
                patch.dict(os.environ, env),
            ):
                _assert_detached_predecessor_step_up(self, config, contract, root, sel_dict)
