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
from agents_remember.cli import paseo_role_tools
from agents_remember.cli.paseo_catalog import (
    LauncherCatalog,
    launcher_options,
    resolve_agent_selection,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.delivery_handoff import (
    ResolvedRecipient,
    resolve_live_manager_recipient,
)
from agents_remember.cli.pipeline.delivery_handoff import (
    classify_product_answer as _classify_product_answer,
)
from agents_remember.cli.pipeline.delivery_intents import (
    drain_pipeline_delivery_intents,
    reconcile_authority_mismatch_receipt,
)
from agents_remember.cli.pipeline.delivery_ledger import (
    PURPOSE_CANDIDATE_HANDOFF,
    PURPOSE_TERMINAL_FAILURE,
    DeliveryIdentity,
    FailureIntentSpec,
    attach_candidate_handoff_intent,
    attach_terminal_failure_intents,
    deterministic_delivery_id,
    suppress_pending_deliveries_for_replacement,
)
from agents_remember.cli.pipeline.intake import INTAKE_REVIEWER_CHECKED
from agents_remember.cli.pipeline.options import (
    enrich_curator_launcher_options,
    request_targets_pipeline,
    resolve_effective_curator_decision,
)
from agents_remember.cli.pipeline.process_control import (
    PipelineSpawnOptions,
    spawn_pipeline_worker,
)
from agents_remember.cli.pipeline.recovery_index import (
    pipeline_recovery_ports,
    rebuild_pipeline_recovery_index,
    recover_pipeline_seats_tick,
    recovery_index_path,
    register_pipeline_recovery_path,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineSeatStore,
)
from agents_remember.cli.pipeline.worker_lifecycle import reconcile_pipeline_leaf_occupancy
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
    for fname, key, val in (
        (
            "task.json",
            "subTasks",
            [dict(number="261210-DM-L1", name="Leaf 1", file="01_leaf.md", status="inProgress")],
        ),
        ("01_leaf.json", "master", "task.md"),
    ):
        p = task_dir / fname
        data = json.loads(p.read_text(encoding="utf-8"))
        data[key] = val
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")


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
    path, ws = _receipt_path(config, sel), root / f"ws-{spec.role}-{spec.agent_id[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = dict(
        schema="ar-role-execution/v1",
        requestId=str(uuid.uuid4()),
        role=spec.role,
        selection={**spec.selection, "role": spec.role},
        agentId=spec.agent_id,
        status=spec.status,
        hostAgentExists=spec.host_exists,
        heldStoreGeneration=0,
        execution={"agentId": spec.agent_id} if spec.host_exists else {},
        workspace={"path": ws.as_posix()},
        createdAt="2026-12-16T20:00:00Z",
        updatedAt="2026-12-16T20:00:00Z",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return path, receipt


def _make_starting_receipt(
    config: Any, contract: Any, root: Path, base_sel: dict[str, Any], *, repair_round: int = 1
) -> tuple[Path, dict[str, Any]]:
    rpath = _receipt_path(config, RoleSelection.model_validate({**base_sel, "role": "curator"}))
    rep = (root / "report.md").as_posix()
    started = (datetime.now(UTC) - timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
    rec: dict[str, Any] = dict(
        schema="ar-role-execution/v1",
        requestId=str(uuid.uuid4()),
        role="curator",
        selection={**base_sel, "role": "curator"},
        agentId=str(uuid.uuid4()),
        parentAgentId="stale-parent-never-used",
        status="starting",
        startingAt=started,
        heldStoreGeneration=0,
        repairRound=repair_round,
        executionKind=GUIDED_PIPELINE_EXECUTION_KIND,
        pipelineProfile="local-strata",
        intakeMode=INTAKE_REVIEWER_CHECKED,
        runnerStderrLog=(root / "stderr.log").as_posix(),
        pipelineLaunchSpec=dict(
            configPath=config.config_path.as_posix(),
            contractPath=contract.contract_path.as_posix(),
            coordinationRoot=config.coordination_root.as_posix(),
            leafId="261210-DM-L1",
            profileName="local-strata",
            profileModel="qwen3-32b",
            reportPath=rep,
        ),
        report=dict(path=rep, canonicalPath=rep),
        workspace=dict(
            path=contract.worktree_group.as_posix(), memoryRoot=contract.memory_worktree.as_posix()
        ),
    )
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
    feat = dict(
        key="auto_accept",
        label="Auto accept",
        kind="boolean",
        default=False,
        governsPermissions=True,
    )
    ag_models = [
        dict(id="gemini-4-neon-high", label="Gemini 4 Neon High", efforts=["high"], features=[feat])
    ]
    cx_models = [dict(id="gpt-5", label="GPT-5", efforts=["high"], features=[])]
    agents = (
        dict(
            id="antigravity-acp",
            label="Antigravity ACP",
            modelsKnown=True,
            modesKnown=True,
            models=ag_models,
            modes=[dict(id="auto", label="Auto", isDefault=True)],
        ),
        dict(
            id="codex",
            label="Codex",
            modelsKnown=True,
            modesKnown=True,
            models=cx_models,
            modes=[dict(id="default", label="Default", isDefault=True)],
        ),
    )
    return LauncherCatalog(
        agents=agents,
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
                "agents_remember.cli.pipeline.delivery_intents.host_port", return_value=fake_host
            ),
        ):
            yield

    return _ctx()


def _assert_spawn_failures(tc: unittest.TestCase, world: _Part1World) -> None:
    for mode, repair_round, verdict_path in (
        ("initial", 1, None),
        ("opened_held", 1, None),
        ("repair", 2, world.root / "v.json"),
    ):
        world.fake_host.sent.clear()
        rpath, rec = _make_starting_receipt(
            world.config, world.contract, world.root, world.base_sel, repair_round=repair_round
        )
        opts = PipelineSpawnOptions(mode=mode, repair_verdict_path=verdict_path)  # type: ignore[arg-type]
        with (
            patch(
                "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
                side_effect=RuntimeError(f"boom-{mode}"),
            ),
            _patch_fake_host(world.fake_host),
        ):
            res = spawn_pipeline_worker(world.config, rpath, rec, opts)
        tc.assertFalse(res.ok)
        tc.assertEqual(json.loads(rpath.read_text(encoding="utf-8"))["stopReason"], "spawn_failed")
        tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])


def _assert_lifespan_and_manager_recovery(tc: unittest.TestCase, world: _Part1World) -> None:
    world.fake_host.sent.clear()
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec.update(
        status="running",
        pipelineProcess={"pid": 99999999, "startTicks": 123, "bootId": "dead-boot"},
    )
    rpath.write_text(json.dumps(rec), encoding="utf-8")
    tc.assertGreaterEqual(rebuild_pipeline_recovery_index(world.config), 1)
    tc.assertTrue(recovery_index_path(world.config.coordination_root).is_file())
    with (
        patch(
            "agents_remember.cli.pipeline.worker_lifecycle.check_process_liveness",
            return_value="dead",
        ),
        _patch_fake_host(world.fake_host),
    ):
        host_arg: Any = world.fake_host
        collabs = _DeliveryCollaborators(host=host_arg, pipeline_recovery=pipeline_recovery_ports())
        _held_delivery_tick(world.config, {}, sweep=False, collaborators=collabs)
    tc.assertEqual(
        json.loads(rpath.read_text("utf-8"))["stopReason"], "process_exited_unexpectedly"
    )
    tc.assertEqual([m["agentId"] for m in world.fake_host.sent], [world.mgr_id])
    for n_entries in (2, 5):
        for idx in range(n_entries):
            dp = world.root / f"dummy-{n_entries}-{idx}.json"
            drec = {**rec, "requestId": str(uuid.uuid4()), "agentId": str(uuid.uuid4())}
            dp.write_text(json.dumps(drec), encoding="utf-8")
            register_pipeline_recovery_path(world.config.coordination_root, dp, drec)
        tc.assertEqual(recover_pipeline_seats_tick(world.config, max_entries=2), 2)

    world.fake_host.sent.clear()
    world.mgr_path.write_text("{corrupt json", encoding="utf-8")
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec.update(status="failed", stopReason="gate_failed")
    attach_terminal_failure_intents(rec, FailureIntentSpec(stop_reason="gate_failed"))
    rpath.write_text(json.dumps(rec), encoding="utf-8")
    tc.assertEqual(resolve_live_manager_recipient(world.config, rec).state, "unreadable")
    drain_pipeline_delivery_intents(world.config, rpath)
    tc.assertEqual(
        (
            json.loads(rpath.read_text("utf-8"))["pipelineOutcome"]["deliveryState"],
            world.fake_host.sent,
        ),
        ("pending", []),
    )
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
    rpath3, rec3 = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec3["status"] = "failed"
    attach_terminal_failure_intents(rec3, FailureIntentSpec(stop_reason="gate_failed"))
    unc_did = deterministic_delivery_id(
        DeliveryIdentity(
            rec3["agentId"],
            rec3["requestId"],
            1,
            PURPOSE_TERMINAL_FAILURE,
            "reviewer",
            fresh_rev_id,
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
    rpath3.write_text(json.dumps(rec3), encoding="utf-8")
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath3)
    resent = [m for m in world.fake_host.sent if m["agentId"] == fresh_rev_id]
    tc.assertEqual([m["messageId"] for m in resent], [unc_did])
    for expected, ans, role in (
        ("held", {"status": "held", "heldMessageId": "h1"}, "manager"),
        ("pending", {"status": "refused", "refusal": "recipient-archived"}, "manager"),
        ("settled", {"status": "refused", "refusal": "recipient-archived"}, "reviewer"),
        ("pending", {"status": "refused", "refusal": "host-unreachable"}, "manager"),
        ("refused", {"status": "refused", "refusal": "other"}, "manager"),
    ):
        tc.assertEqual(_classify_product_answer(ans, recipient_role=role)[0], expected)


def _assert_handoff_crash_and_no_resend(tc: unittest.TestCase, world: _Part1World) -> None:
    world.fake_host.sent.clear()
    open_rev_id = str(uuid.uuid4())
    _, rev_rec = _make_hosted_receipt(
        world.config, world.root, _SeatSpec("reviewer", world.base_sel, open_rev_id)
    )
    rpath, rec = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec.update(status="completed", stopReason="completed")
    attach_candidate_handoff_intent(
        rec,
        code_tree="a" * 40,
        memory_tree="b" * 40,
        report_path=(world.root / "report.md").as_posix(),
    )
    expected_did = deterministic_delivery_id(
        DeliveryIdentity(
            rec["agentId"], rec["requestId"], 1, PURPOSE_CANDIDATE_HANDOFF, "reviewer", open_rev_id
        )
    )
    world.fake_host.stored_ids.setdefault(open_rev_id, set()).add(expected_did)
    rec["pipelineDeliveries"][0].update(
        state="uncertain", deliveryId=expected_did, recipientAgentId=open_rev_id
    )
    rpath.write_text(json.dumps(rec), encoding="utf-8")
    with _patch_fake_host(world.fake_host):
        drain_pipeline_delivery_intents(world.config, rpath)
    recovered = json.loads(rpath.read_text(encoding="utf-8"))
    tc.assertEqual(
        (
            world.fake_host.sent,
            recovered["pipelineOutcome"]["handoffDelivered"],
            recovered["pipelineOutcome"]["deliveryState"],
        ),
        ([], True, "delivered"),
    )

    rpath2, rec2 = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec2["status"] = "failed"
    attach_terminal_failure_intents(rec2, FailureIntentSpec(stop_reason="gate_failed"))
    perm_did = deterministic_delivery_id(
        DeliveryIdentity(
            rec2["agentId"], rec2["requestId"], 1, PURPOSE_TERMINAL_FAILURE, "reviewer", open_rev_id
        )
    )
    hold_message(
        rev_rec["workspace"]["path"],
        open_rev_id,
        HeldMessage(
            "From Agents Remember (product)",
            "agents-remember",
            "prior notice",
            reason="permission-pending",
            attempted_message_id=perm_did,
        ),
    )
    for intent in rec2["pipelineDeliveries"]:
        if intent["recipientRole"] == "reviewer":
            intent.update(state="uncertain", deliveryId=perm_did, recipientAgentId=open_rev_id)
    rpath2.write_text(json.dumps(rec2), encoding="utf-8")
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
    su_meta = {"stepUp": {"source": "step-up requested: Escalate."}}
    tc.assertIsNone(step_up_request(step_req, su_meta, pipe_rec).replaces_agent_id)
    explicit_req = step_req.model_copy(
        update={"replaces_agent_id": pipe_agent_id, "replaces_interrupt_turn": True}
    )
    preserved = step_up_request(explicit_req, su_meta, pipe_rec)
    tc.assertEqual(
        (preserved.replaces_agent_id, preserved.replaces_interrupt_turn), (pipe_agent_id, True)
    )

    failed_pipe = {**pipe_rec, "status": "failed", "stopReason": "gate_failed"}
    failed_pipe.pop("pipelineProcess", None)
    rpath.write_text(json.dumps(failed_pipe, indent=2), encoding="utf-8")
    lease = acquire_curation_writer_lease(contract.coordination_root, contract.memory_worktree)
    assert lease is not None
    try:
        mgr_starter = StartingAgent("mgr-1", "manager", "261210-DM")
        rep_ctx = SimpleNamespace(
            started_by=mgr_starter,
            replaces_agent_id=pipe_agent_id,
            interrupt_turn=False,
            request_id=str(uuid.uuid4()),
            step_up=True,
        )
        with tc.assertRaises(HTTPException) as err_ctx:
            reconcile_pipeline_leaf_occupancy(config, rpath, failed_pipe, rep_ctx)
        tc.assertIn("writer lease", err_ctx.exception.detail)
    finally:
        lease.close()

    tc.assertIsNone(_replaced_agent_id(failed_pipe))
    su_from = {"source": "step-up requested: Escalate.", "from": {"agent": None}}
    step_req_failed = step_up_request(step_req, {"stepUp": su_from}, failed_pipe)
    tc.assertEqual(step_req_failed.replaces_agent_id, pipe_agent_id)
    binding = {"requestId": str(step_req_failed.request_id), "role": "curator"}
    bref = _message_binding_projection_reference(config, step_req_failed.request_id, binding)
    prepared: dict[str, Any] = dict(
        role="curator",
        requestId=str(step_req_failed.request_id),
        selection=sel_dict,
        taskReportPath=(root / "new-report.md").as_posix(),
        stepUp=su_from,
        messageBindingProjection=dict(
            requestId=str(step_req_failed.request_id),
            binding=binding,
            path=bref["path"],
            sha256=bref["sha256"],
        ),
    )
    with (
        patch("agents_remember.cli.role_launch_receipts.host_port", return_value=fake_host),
        patch("agents_remember.cli.pipeline.worker_lifecycle.host_port", return_value=fake_host),
        patch("agents_remember.cli.pipeline.observer_settlement.host_port", return_value=fake_host),
    ):
        _ref, host_replaces, _created, prior = _reserve_message_binding_projection(
            config, _BindingReservation(rpath, step_req_failed, "dig-new", prepared, mgr_starter)
        )
    tc.assertEqual((prior, host_replaces, fake_host.archives), (None, None, []))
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
    ws_map = {
        "codeRoot": contract.code_worktree.as_posix(),
        "memoryRoot": contract.memory_worktree.as_posix(),
    }
    fake_start = SimpleNamespace(
        replaces_agent_id=None,
        context=ctx_s,
        role_handover=SimpleNamespace(
            handover=prepared, session_options={"stepUp": prepared["stepUp"]}, workspace=ws_map
        ),
    )
    prompt_text = successor_prompt(fake_start, "Base prompt.")  # type: ignore[arg-type]
    tc.assertTrue(
        all(tok in prompt_text for tok in (pipe_agent_id, "pipe-report.md", "local-strata"))
    )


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
        phases={"stage3_review_repair": {}, "stop": {"reason": "gate_failed"}},
    )
    with (
        patch(
            "agents_remember.cli.pipeline.curate_execution.load_agentic_settings",
            return_value=settings_stub,
        ),
        patch(
            "agents_remember.cli.pipeline.curate_execution.build_backend",
            return_value=ScriptedBackend([]),
        ),
        patch(
            "agents_remember.cli.pipeline.curate_execution.run_scoped_review_repair",
            return_value=failed_res,
        ),
        _patch_fake_host(fake_host),
    ):
        rc = execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json)
    tc.assertEqual(rc, 1)
    by_recipient = {m["agentId"]: m for m in fake_host.sent}
    tc.assertEqual(set(by_recipient), {mgr_id, rev_id})
    tc.assertIn("step_up", by_recipient[mgr_id]["text"])
    tc.assertIn("gate_failed", by_recipient[mgr_id]["text"])
    tc.assertIn("stage3_review_repair", by_recipient[rev_id]["text"])
    tc.assertNotIn("No candidate produced — stop waiting.", by_recipient[rev_id]["text"])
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
                "agents_remember.cli.pipeline.curate_outcome.atomic_write_text",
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
    def _req(step_up: str | None = None) -> RoleDispatchRequest:
        data: dict[str, Any] = {**sel_dict, "requestId": str(uuid.uuid4()), "action": "start"}
        if step_up is not None:
            data["stepUp"] = step_up
        return RoleDispatchRequest.model_validate(data)

    req_base, req_step = _req(), _req("Pipeline failed round 2.")
    tc.assertEqual(
        (request_targets_pipeline(config, req_base), request_targets_pipeline(config, req_step)),
        (True, False),
    )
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
    with patch.dict(os.environ, none_env), tc.assertRaises(AgentsRememberError):
        request_targets_pipeline(config, _req("No row."))
    omit_env = _write_user_settings_payload(
        root / "omit",
        _live_step_up_settings(
            spawn_harness="codex", step_up={"model": "gpt-5", "mode": "default"}
        ),
    )
    with patch.dict(os.environ, omit_env):
        req_omit = _req("Omitted harness.")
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
    doc = read_task_doc(task_dir / "01_leaf.json")
    r1 = ReviewRound(
        round=1, kind="memory", verdict="block", verdictRef="r1.md", findingsRemain=True
    )
    r2 = ReviewRound(
        round=2, kind="memory", verdict="block", verdictRef="r2.md", findingsRemain=True
    )
    doc.memoryReviewState = ReviewState(
        round=2,
        baselineFindings=[ReviewFinding(findingId="MF-1", description="Fix finding")],
        remainingFindingIds=["MF-1"],
        recordedRounds=[r1, r2],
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
    assert enriched is not None and enriched["roleDefaults"]["agent"] == "antigravity-acp"
    down = enrich_curator_launcher_options(config, ctx_a, None, paseo_error="refused")
    assert down is not None and not down["roleDefaults"]["available"]
    doc.memoryReviewState = None
    write_task_doc(task_dir, doc)
    rec_su = {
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
    }
    record_step_up(config, rec_su)
    tc.assertFalse(request_targets_pipeline(config, req_auto))


def _assert_r2_single_writer_and_supervisor(tc: unittest.TestCase, world: _Part1World) -> None:
    di = "agents_remember.cli.pipeline.delivery_intents"
    dh = "agents_remember.cli.pipeline.delivery_handoff"
    env_p = "agents_remember.cli.pipeline.process_control.pipeline_receipt_environment"
    p_pin, rec_pin = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel
    )
    rec_pin["status"] = "completed"
    attach_candidate_handoff_intent(
        rec_pin, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    p_pin.write_text(json.dumps(rec_pin), encoding="utf-8")
    rev_a, rev_b = str(uuid.uuid4()), str(uuid.uuid4())
    with (
        patch(
            f"{di}.resolve_live_reviewer_recipient", return_value=ResolvedRecipient("live", rev_a)
        ),
        patch(
            f"{dh}.live_leaf_seat_receipt", return_value=(world.root / "rev", {"agentId": rev_b})
        ),
        patch.object(
            paseo_role_tools,
            "send_role_message",
            return_value={"status": "held", "heldMessageId": "h1"},
        ) as send_m,
        patch(env_p, return_value={}),
    ):
        drained = drain_pipeline_delivery_intents(world.config, p_pin)
    assert drained is not None
    row = drained["pipelineDeliveries"][0]
    tc.assertEqual(
        (send_m.call_args.args[1].agent_id, row["recipientAgentId"], row["state"]),
        (rev_a, rev_a, "held"),
    )
    with patch.object(paseo_role_tools, "collect_execution_reports", return_value={}):
        binding: Any = SimpleNamespace(agent_id=rec_pin["agentId"])
        paseo_role_tools._collect_own_reports(world.config, binding, p_pin, rec_pin)
    after_collect = PipelineSeatStore.read_locked(p_pin)
    assert after_collect is not None and after_collect["pipelineDeliveries"][0]["state"] == "held"

    p_sup, rec_sup = _make_starting_receipt(
        world.config, world.contract, world.root, world.base_sel
    )
    rec_sup.update(
        status="failed",
        stopReason="authority_mismatch",
        supervisorReconcilePending=True,
        retireIntent={"caller": "manager", "reason": "retire"},
    )
    p_sup.write_text(json.dumps(rec_sup), encoding="utf-8")
    register_pipeline_recovery_path(world.config.coordination_root, p_sup, rec_sup)
    tc.assertIsNone(
        reconcile_authority_mismatch_receipt(world.config, p_sup, expected_receipt=rec_sup)
    )
    recover_pipeline_seats_tick(world.config)
    live_sup = PipelineSeatStore.read_locked(p_sup)
    assert live_sup is not None and live_sup["supervisorReconcilePending"] is True
    stale_snap = {**rec_sup, "agentId": str(uuid.uuid4()), "retireIntent": None}
    rec_sup.pop("retireIntent", None)
    p_sup.write_text(json.dumps(rec_sup), encoding="utf-8")
    tc.assertIsNone(
        reconcile_authority_mismatch_receipt(world.config, p_sup, expected_receipt=stale_snap)
    )
    _assert_r2_uncertain_proof_and_revalidation(tc, world)


def _assert_r2_uncertain_proof_and_revalidation(tc: unittest.TestCase, world: _Part1World) -> None:
    di = "agents_remember.cli.pipeline.delivery_intents"
    dh = "agents_remember.cli.pipeline.delivery_handoff"
    env_p = "agents_remember.cli.pipeline.process_control.pipeline_receipt_environment"
    for kind, res_attr, send_tgt in (
        (
            "handoff",
            "resolve_live_reviewer_recipient",
            "agents_remember.cli.paseo_role_tools.send_role_message",
        ),
        ("failure", "resolve_live_manager_recipient", f"{dh}.send_product_message"),
    ):
        p_u, rec_u = _make_starting_receipt(
            world.config, world.contract, world.root, world.base_sel
        )
        tid = str(uuid.uuid4())
        live_rcp = ResolvedRecipient("live", tid, world.root / "rcp.json", {"agentId": tid})
        if kind == "handoff":
            rec_u["status"] = "completed"
            attach_candidate_handoff_intent(
                rec_u, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
            )
        else:
            rec_u.update(status="failed", intakeMode="direct")
            attach_terminal_failure_intents(rec_u, FailureIntentSpec(stop_reason="gate_failed"))
        p_u.write_text(json.dumps(rec_u), encoding="utf-8")
        with (
            patch(
                f"{di}.{res_attr}",
                side_effect=[live_rcp, ResolvedRecipient("unreadable"), live_rcp],
            ),
            patch(
                send_tgt,
                side_effect=[OSError("lost reply"), {"status": "held", "heldMessageId": "h2"}],
            ) as send_u,
            patch(env_p, return_value={}),
            patch(
                f"{di}._check_uncertain_delivery_proof", return_value=("held", "h2", "proof")
            ) as proof_u,
        ):
            res = [drain_pipeline_delivery_intents(world.config, p_u) for _ in range(3)]
        assert all(r is not None for r in res)
        i1, i2, i3 = (r["pipelineDeliveries"][0] for r in res if r is not None)
        tc.assertEqual((i1["state"], i2["state"], i3["state"]), ("uncertain", "uncertain", "held"))
        tc.assertEqual(
            (i1["deliveryId"], i2["deliveryId"], i2["recipientAgentId"]),
            (i3["deliveryId"], i1["deliveryId"], tid),
        )
        tc.assertEqual((send_u.call_count, proof_u.call_count), (1, 1))
    p_c, rec_c = _make_starting_receipt(world.config, world.contract, world.root, world.base_sel)
    rec_c["status"] = "completed"
    attach_candidate_handoff_intent(
        rec_c, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    rid_c = str(uuid.uuid4())
    did_c = deterministic_delivery_id(
        DeliveryIdentity(
            rec_c["agentId"], rec_c["requestId"], 1, PURPOSE_CANDIDATE_HANDOFF, "reviewer", rid_c
        )
    )
    rec_c["pipelineDeliveries"][0].update(
        state="uncertain",
        deliveryId=did_c,
        recipientAgentId=rid_c,
        attemptStartedAt="2026-12-20T00:00:00Z",
        attemptPid=os.getpid(),
    )
    p_c.write_text(json.dumps(rec_c), encoding="utf-8")

    def _steal(*_a: Any, **_kw: Any) -> tuple[None, None, str]:
        live = json.loads(p_c.read_text(encoding="utf-8"))
        live["pipelineDeliveries"][0]["attemptStartedAt"] = "2026-12-20T01:00:00Z"
        p_c.write_text(json.dumps(live), encoding="utf-8")
        return None, None, ""

    with (
        patch(
            f"{di}.resolve_live_reviewer_recipient",
            return_value=ResolvedRecipient(
                "live", rid_c, world.root / "r.json", {"agentId": rid_c}
            ),
        ),
        patch(f"{di}._check_uncertain_delivery_proof", side_effect=_steal),
        patch.object(paseo_role_tools, "send_role_message") as stolen_send,
    ):
        drain_pipeline_delivery_intents(world.config, p_c)
    stolen_send.assert_not_called()


def _init_leaf_sel(root: Path) -> tuple[Any, Any, Any, Path, dict[str, str], dict[str, Any]]:
    config, task_ref, contract, task_dir = build_leaf_world(root)
    _declare_leaf_in_master(task_dir)
    master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
    base_sel = {
        "masterDocumentRef": master_ref,
        "taskDocumentRef": task_ref.model_dump(mode="json"),
    }
    return config, task_ref, contract, task_dir, master_ref, base_sel


@pytest.mark.integration
class CuratorPipelineR100IntegrationTests(unittest.TestCase):
    """End-to-end integration proofs for durable notifications, recovery, and step_up routing."""

    def test_part1_terminal_failure_notifications_and_delivery_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_ref, contract, task_dir, master_ref, base_sel = _init_leaf_sel(root)
            ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "round-1")
            verdict_json, verdict_sha = write_repair_verdict_fixture(
                root, ckpt_path, code_tree, mem_tree, task_dir
            )
            rec_path, _rep, base_rec, settings_stub = make_repair_receipt_fixture(
                root, (config, task_ref, contract), (verdict_json, verdict_sha), mem_tree
            )
            base_rec.update(
                selection={**base_sel, "role": "curator"}, parentAgentId="mgr-old-stale"
            )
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
                bad_auth = json.loads(json.dumps(base_rec))
                bad_auth["pipelineLaunchSpec"]["coordinationRoot"] = (root / "wrong").as_posix()
                for payload in (retired_rec, bad_auth):
                    rec_path.write_text(json.dumps(payload), encoding="utf-8")
                    with _patch_fake_host(fake_host):
                        self.assertEqual(
                            execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json), 1
                        )
                    self.assertEqual(fake_host.sent, [])

            with self.subTest(
                "standalone seat without master records deliveryState=not-applicable"
            ):
                standalone = json.loads(json.dumps(base_rec))
                standalone.update(
                    selection={
                        "role": "curator",
                        "taskDocumentRef": task_ref.model_dump(mode="json"),
                    },
                    intakeMode="standalone-dashboard",
                    repairRound=1,
                )
                attach_terminal_failure_intents(
                    standalone, FailureIntentSpec(stop_reason="gate_failed", detail="standalone")
                )
                self.assertEqual(standalone["pipelineOutcome"]["deliveryState"], "not-applicable")
                self.assertIsNone(standalone.get("pendingDelivery"))

    def test_part1_spawn_failures_dead_pid_lifespan_recovery_and_handoff_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, _task_ref, contract, _task_dir, master_ref, base_sel = _init_leaf_sel(root)
            mgr_id, rev_id = str(uuid.uuid4()), str(uuid.uuid4())
            mgr_path, _ = _make_hosted_receipt(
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
            for label, fn in (
                (
                    "pre-PID spawn_failed across direct, held-open, and repair paths",
                    _assert_spawn_failures,
                ),
                (
                    "dead-PID lifespan recovery, scaling, and unreadable Manager debt",
                    _assert_lifespan_and_manager_recovery,
                ),
                (
                    "candidate-handoff crash proof, held no-resend, late R1 suppression",
                    _assert_handoff_crash_and_no_resend,
                ),
                (
                    "single-writer collection, supervisor identity guard, and pinned uncertain proof",
                    _assert_r2_single_writer_and_supervisor,
                ),
            ):
                with self.subTest(label):
                    fn(self, world)

    def test_part2_row832_step_up_routing_across_all_four_seams_and_predecessor_binding(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, _task_ref, contract, task_dir, _master_ref, base_sel = _init_leaf_sel(root)
            sel_dict = {"role": "curator", **base_sel}
            step_up_cfg = dict(
                harness="antigravity-acp",
                model="gemini-4-neon-high",
                mode="auto",
                featureValues={"auto_accept": True},
                afterTries=2,
            )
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
